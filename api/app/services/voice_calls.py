"""The CRM ↔ Bolna call integration (Phase 2).

Phase 1 built the durable per-lead context. This module is the transport around
it: it takes an existing CRM lead, hands Bolna everything the agent needs to
carry on the previous conversation, and folds the result of that call back onto
the *same* lead when Bolna reports it finished.

    trigger()            lead ──▶ context ──▶ user_data ──▶ POST /call
                                                              │ execution_id
                                                              ▼
    handle_execution()   lead ◀── summary ◀── webhook ◀───────┘

Everything load-bearing here is a consequence of a rule that already existed:

**No second customer system.** The lead is resolved through `LeadService` and
`VoiceContextService` — the same two objects the rest of the product uses — and
a phone number that matches no lead is a 404. Nothing in this module creates a
lead, so a repeat call to the same number cannot produce a second record of the
same person. The `leads_identity_uq` index guarantees the rest.

**The projection chokepoint is upstream, not bypassed.** `user_data` is built
from `VoiceContextService.get_context`, whose `values` have already been through
`FieldProjectionService` (architecture rule 3). A field the caller's permission
template cannot View is absent from the payload Bolna receives — not redacted,
absent, exactly as contract §3 requires. This module never touches
`lead.values` directly.

**The webhook identifies the lead by execution id first.** `voice_call_executions`
is the authoritative mapping; then `crm_lead_id` resolved inside the
authenticated workspace; then, if enabled, an *unambiguous* match on the
workspace's phone field. Never by name, and an unmatched delivery never creates
a lead unless `BOLNA_CREATE_MISSING_LEADS` is explicitly on (see
`_lead_for_payload`).

**Post-call automation** (docs/13): the terminal delivery is normalised
(`voice_postcall.normalise_execution`), summarised by Bolna's own LLM summary
with a safe fallback, and written as exactly one `CALL_LOGGED` action marked
`source: AI_CALL` whose body is that summary.

**Metered workspaces pay per connected minute** (docs/14). `trigger` refuses
to dial when the wallet cannot cover a minute; every terminal delivery settles
what the call still owes. Both go through `WalletService`, which leaves a
workspace without a wallet unmetered.

**Write-back is idempotent at two levels.** `voice_call_executions.completed_at`
gates the whole operation, and `VoiceContextService.update_last_call_summary` is
independently idempotent on `external_id`. Either alone would be enough for the
common retry; together they also survive out-of-order delivery, which the single
`last_call_external_id` column could not.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import logging
import uuid
from collections.abc import Callable
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.errors import api_error, not_found
from app.fields.registry import FieldValueError, ValidationContext, normalise_phone
from app.fields.rendering import render_for_voice
from app.integrations.bolna import BolnaCallRequest, BolnaClient, BolnaSettings
from app.models.enums import (
    ChangesetSource,
    NotificationKind,
    StageKind,
    SystemActionKind,
    VoiceCallPurpose,
    VoiceCallStatus,
)
from app.models.field import FieldOption, LeadField
from app.models.lead import Action, Lead
from app.models.pipeline import CallDisposition, Stage
from app.models.voice import VoiceCallExecution, VoiceScheduledCall
from app.models.workspace import Workspace
from app.schemas.voice import VoiceExecutionWebhook
from app.services.actions import ActionWriter
from app.services.call_facts import CallFactService
from app.services.lead_context import LeadContextBuilder
from app.services.leads import LeadService
from app.services.notifications import NotificationWriter
from app.services.number_requests import NumberRequestService
from app.services.program_context import ProgramContextService
from app.services.scheduled_calls import ScheduledCallService
from app.services.system_filters import lead_matches, parse_rule
from app.services.voice_context import VoiceContext, VoiceContextService
from app.services.voice_extraction import ExtractionOutcome, VoiceExtractionService
from app.services.voice_followup import OPENING_KEY, PURPOSE_KEY, opening_line
from app.services.voice_hours import CallingHours, within_calling_hours
from app.services.voice_postcall import (
    CALLER_PHONE_PATHS,
    DIRECTION_PATHS,
    DURATION_PATHS,
    PHONE_PATHS,
    SUMMARY_SOURCE_AI,
    TERMINAL_FAILURE_STATUSES,
    TERMINAL_SUCCESS_STATUSES,
    CallSummarizer,
    NormalizedCallResult,
    VendorCallSummarizer,
    dig,
    extractions_from_payload,
    first_present,
    flatten_extractions,
    normalise_execution,
    summarize_call,
)
from app.services.voice_recordings import call_ending
from app.services.voice_review import ReviewService
from app.services.voice_settings import (
    VOICE_OUTCOME_STAGES,
    read_auto_callback,
    read_never_call,
    read_outcome_stages,
    read_retry_unanswered,
)
from app.services.wallet import WalletService
from app.services.workflows import WorkflowEngine
from app.tenancy.session import ScopedSession

logger = logging.getLogger(__name__)

__all__ = [
    "PHONE_PATHS",
    "RESERVED_PREFIX",
    "STATUS_DISPOSITION_LABELS",
    "TERMINAL_FAILURE_STATUSES",
    "TERMINAL_SUCCESS_STATUSES",
    "TriggerOutcome",
    "VoiceCallService",
    "WebhookOutcome",
]

#: Contract §4: the `crm_*` namespace is reserved so CRM-supplied context can
#: never collide with a customer's own field keys.
RESERVED_PREFIX = "crm_"

#: The payload readers and status vocabulary live in `voice_postcall`, where
#: the normaliser uses them; re-exported here because existing callers and
#: tests import them from this module.
__all__ += [
    "CALLER_PHONE_PATHS",
    "DIRECTION_PATHS",
    "DURATION_PATHS",
    "dig",
    "first_present",
]

#: `CallLogCreate.direction` — the CRM's own three values.
DIRECTION_OUTGOING = "OUTGOING"
DIRECTION_INCOMING = "INCOMING"

#: `CALL_LOGGED.payload.source` for a call the Bolna agent made. The timeline
#: renders these as "AI Call"; a human-logged call has no `source` key.
AI_CALL_SOURCE = "AI_CALL"

#: Bolna's terminal status -> the label of one of the **product's own** system
#: call dispositions (`app/services/provisioning.py::_SYSTEM_DISPOSITIONS`).
#:
#: These are not a customer's vocabulary — they are the seven entries this
#: product provisions into every workspace as `is_system`, which an admin may
#: archive but never rename. Referencing them by label is the same kind of
#: reference `voice_context.py` already makes to the built-in `name` and `email`
#: field keys. A workspace that has archived one simply falls through to its
#: configured default, so this can shape the outcome but never fail a call.
STATUS_DISPOSITION_LABELS: dict[str, str] = {
    "busy": "Number Busy",
    "no-answer": "No Answer",
    "no_answer": "No Answer",
    "call-disconnected": "No Answer",
    "failed": "No Answer",
    "error": "No Answer",
    "canceled": "No Answer",
    "cancelled": "No Answer",
    "stopped": "No Answer",
    "balance-low": "No Answer",
}


#: How many previous timeline entries ride along in the outbound payload. A
#: voice prompt that has to be *spoken* cannot absorb a full timeline, and
#: `last_call_summary` is already the digest — these are for colour.
OUTBOUND_INTERACTION_LIMIT = 3


@dataclasses.dataclass(slots=True)
class TriggerOutcome:
    """The result of asking Bolna to place a call."""

    execution: VoiceCallExecution
    context: VoiceContext
    user_data: dict[str, Any]
    error: str | None = None
    #: The HTTP status Bolna answered with, or None when it could not be
    #: reached at all. Carried because `error` alone cannot tell a refusal of
    #: *this number* from a problem with the whole account, and the queue
    #: runner has to know: the first means try the next lead, the second means
    #: stop and come back later.
    status_code: int | None = None


@dataclasses.dataclass(slots=True)
class CallPreview:
    """What a call to this lead would carry, without placing it (docs/15)."""

    lead_id: uuid.UUID
    #: The number a real call would dial; `None` when the lead has none.
    recipient_phone: str | None
    agent_id: str | None
    user_data: dict[str, Any]
    #: Variables that would reach the agent empty: what it will *not* know.
    blank_variables: list[str]
    previous_call_summary: str | None
    call_count: int


#: Shown in a preview where a real call carries a fresh idempotency key.
PREVIEW_IDEMPOTENCY = "(set when the call is placed)"


@dataclasses.dataclass(slots=True)
class WebhookOutcome:
    """The result of processing one Bolna delivery.

    `extraction` is an additive per-delivery report — a workspace with no
    voice-extraction mappings sees an all-empty `ExtractionOutcome`, so the
    response shape is unchanged for callers that have never configured one.
    """

    status: str
    execution_id: str | None
    lead_id: uuid.UUID | None
    written: bool
    call_count: int
    last_call_summary: str | None
    extraction: ExtractionOutcome = dataclasses.field(default_factory=ExtractionOutcome)
    #: Post-call automation: what this call's timeline entry says, where the
    #: text came from, and which rows it produced.
    call_summary: str | None = None
    summary_source: str | None = None
    call_log_id: uuid.UUID | None = None
    call_id: uuid.UUID | None = None


class VoiceCallService:
    """Built per request, like every other service in this codebase.

    Composes `VoiceContextService` rather than reaching past it: the Phase 1
    context system is the single source of a lead's voice state, and this class
    adds transport around it without owning any of it.
    """

    def __init__(
        self,
        session: ScopedSession,
        *,
        workspace: Workspace,
        leads: LeadService,
        context: VoiceContextService,
        client: BolnaClient | None,
        config: BolnaSettings | None,
        actor_id: uuid.UUID | None,
        match_by_phone: bool = True,
        create_missing_leads: bool = False,
        summarizer: CallSummarizer | None = None,
        program_context: ProgramContextService | None = None,
        calling_hours: CallingHours | None = None,
        clock: Callable[[], dt.datetime] | None = None,
    ) -> None:
        self._session = session
        self._workspace = workspace
        self._leads = leads
        self._context = context
        self._client = client
        self._config = config
        self._actor_id = actor_id
        # Phone matching defaults on (an inbound call has nothing else to go
        # on); creating a lead for an unmatched call defaults *off* — a webhook
        # that cannot be matched must never invent a customer record.
        self._match_by_phone = match_by_phone
        self._create_missing_leads = create_missing_leads
        # Bolna's own LLM summary unless a test (or a later CRM-side model)
        # supplies another. See `app.services.voice_postcall`.
        self._summarizer: CallSummarizer = summarizer or VendorCallSummarizer()
        # Inert when the deployment has no knowledge base configured.
        self._program_context = program_context or ProgramContextService(None)
        # No I/O and no configuration: it only reshapes what is already loaded.
        self._lead_context = LeadContextBuilder()
        # `None` means no restriction. The clock is injectable so the window
        # can be tested at a fixed moment instead of whenever the suite runs.
        self._calling_hours = calling_hours
        self._clock: Callable[[], dt.datetime] = clock or (lambda: dt.datetime.now(dt.UTC))

    # --- configuration ------------------------------------------------------

    def _require_configured(self) -> tuple[BolnaClient, BolnaSettings]:
        """A deployment with no Bolna credentials fails loudly and usefully.

        422, not 500: "you have not configured this yet" is the caller's
        problem to fix, and a stack trace would suggest it is ours.
        """
        if self._client is None or self._config is None:
            raise api_error(
                422,
                "voice_not_configured",
                "This deployment has no Bolna credentials configured",
            )
        return self._client, self._config

    def _ensure_calling_hours(self) -> None:
        """Refuse a call outside the permitted window, in the workspace's time."""
        if self._calling_hours is None:
            return
        timezone = self._workspace.timezone
        now = self._clock()
        if within_calling_hours(self._calling_hours, timezone=timezone, now=now):
            return
        start, end = self._calling_hours
        local = now.astimezone(ZoneInfo(timezone))
        raise api_error(
            422,
            "outside_calling_hours",
            f"AI calls can only be placed between {start:%H:%M} and {end:%H:%M} "
            f"({timezone}). It is {local:%H:%M} there now.",
            start=f"{start:%H:%M}",
            end=f"{end:%H:%M}",
            timezone=timezone,
        )

    def _wallet(self) -> WalletService:
        return WalletService(self._session, workspace=self._workspace)

    # --- outbound -----------------------------------------------------------

    async def _fields_and_options(
        self,
    ) -> tuple[list[LeadField], dict[uuid.UUID, list[FieldOption]]]:
        """Field definitions and their options, for rendering (contract §4)."""
        rows = await self._session.execute(
            self._session.select(LeadField).order_by(LeadField.sort_order)
        )
        fields: list[LeadField] = list(rows.scalars().all())

        option_rows = await self._session.execute(self._session.select(FieldOption))
        options: dict[uuid.UUID, list[FieldOption]] = {}
        for option in option_rows.scalars().all():
            options.setdefault(option.field_id, []).append(option)
        return fields, options

    async def build_user_data(
        self,
        context: VoiceContext,
        *,
        idempotency_key: uuid.UUID,
        purpose: VoiceCallPurpose | None = None,
    ) -> dict[str, Any]:
        """Assemble the `user_data` Bolna substitutes into the agent's prompt.

        Two namespaces, deliberately separated:

        - **Bare keys** are the workspace's own lead-field keys, rendered for
          speech. Contract §4: "Every key here is a workspace lead-field key.
          There is no fixed list." Only keys the caller's template grants View
          are present, because that is what `get_context` already returned.
        - **`crm_*` keys** are the reserved namespace. The three the contract
          freezes (`crm_lead_id`, `crm_workspace_id`, `crm_idempotency`) plus the
          continuity block this milestone exists for: the previous call's
          summary, when it happened, how many calls there have been, and a few
          recent timeline entries.

        The continuity block has to live in the reserved namespace rather than
        as lead fields, because `voice_call_contexts` is a dedicated table (see
        `app.models.voice`) — it is product structure, not a customer's
        taxonomy, and inventing lead fields for it would put product concepts
        into the customer's own vocabulary.

        Nothing secret can reach this dict: every bare key comes from projected
        `values`, and every reserved key is an id, a timestamp, a count, or text
        a caller previously wrote as a call summary.
        """
        fields, options = await self._fields_and_options()
        rendered = render_for_voice(
            context.values,
            fields,
            timezone_name=self._workspace.timezone,
            currency=self._workspace.currency,
            options_by_field=options,
        )

        user_data: dict[str, Any] = dict(rendered)
        # Every field this caller may see is sent, filled or not (docs/15). An
        # absent key is left in the agent's prompt as the literal `{age}`, which
        # a model can read as something to fill in; an empty one reads as "not
        # known", which the agent is told never to guess past. Fields the
        # caller may not view stay absent — the projection decides, as always.
        for key in self._leads.projection.visible_field_keys([field.key for field in fields]):
            user_data.setdefault(key, "")
        user_data.update(
            {
                # Frozen by contract §4.
                "crm_lead_id": str(context.lead_id),
                "crm_workspace_id": str(self._workspace.id),
                "crm_idempotency": str(idempotency_key),
                # The continuity block — the whole point of the milestone.
                "crm_call_count": str(context.call_count),
                "crm_is_repeat_caller": "yes" if context.call_count else "no",
                # Who dialled whom (docs/16). The caller lookup overrides this
                # to "inbound" when a lead rings one of the workspace's numbers.
                "crm_call_direction": "outbound",
            }
        )
        # Which conversation this is. Omitted entirely on a first call rather
        # than sent as an empty string: the agent's greeting node hands over on
        # `crm_call_purpose contains "followup"`, and an absent key and a blank
        # one are not reliably the same thing to a template substitution. The
        # absence *is* the first-call signal.
        if purpose is not None:
            user_data[PURPOSE_KEY] = purpose.value
        # The agent's welcome message is a single variable, so this line is
        # literally the first thing the caller hears. `rendered` is the
        # projected, speech-rendered lead record, so a caller whose template
        # does not grant View on the name field gets the nameless opening
        # rather than a name it may not see — the projection chokepoint
        # applies here like everywhere else.
        user_data[OPENING_KEY] = opening_line(
            str(rendered.get("name") or "") or None, purpose=purpose
        )
        if context.last_call_summary:
            user_data["crm_last_call_summary"] = context.last_call_summary
        if context.last_call_at is not None:
            user_data["crm_last_call_at"] = context.last_call_at.isoformat()
        if context.stage_name:
            user_data["crm_stage"] = context.stage_name
        if context.assignee_name:
            user_data["crm_owner"] = context.assignee_name
        recent = [
            entry.get("body")
            for entry in context.recent_interactions[:OUTBOUND_INTERACTION_LIMIT]
            if entry.get("body")
        ]
        if recent:
            user_data["crm_recent_notes"] = " | ".join(str(item) for item in recent)

        # What this caller's own record says, labelled with the workspace's own
        # field labels rather than JSONB keys, so the agent can answer "what did
        # I tell you I was looking for?" — and, because the context lists only
        # what is recorded, can say plainly that an enrolment or payment date is
        # not. Built from `rendered`, so the projection and rendering
        # chokepoints are the same ones every other read uses. Omitted entirely
        # when the record has nothing worth saying.
        # Call facts (docs/17): the workspace's reference details for this lead
        # — batch dates, mentors — from the first fact set whose rule it meets.
        # Every key any active set uses is sent, blank when this lead's set does
        # not have it, for the same reason empty fields are (docs/15).
        facts_service = CallFactService(self._session, workspace=self._workspace)
        for key in await facts_service.all_keys():
            user_data.setdefault(key, "")
        matched = await facts_service.match(context.lead_id)
        if matched is not None:
            user_data.update(matched.values)

        lead_context = self._lead_context.build(
            rendered,
            fields,
            stage_name=context.stage_name,
            timezone_name=self._workspace.timezone,
            created_at=context.created_at,
            facts=matched.lines if matched is not None else (),
        )
        if lead_context:
            user_data["crm_lead_context"] = lead_context

        # The programme the lead enquired about, summarised from the knowledge
        # base so common questions are answered without a retrieval hop. The
        # programme is identified by *value*: whichever submitted value matches
        # a published course title or slug exactly. No lead field is named here
        # — a workspace may call it Course, Programme or anything else, and the
        # H2 headline slot defaults to Phone, so neither can be assumed. Adds
        # `crm_program_name` and `crm_program_context`, or nothing at all when
        # no programme matches, several do, or the KB is unreachable. No
        # programme fact is stored by the CRM (docs/13).
        user_data.update(await self._program_context.for_values(context.values))
        return user_data

    async def trigger(
        self,
        lead: Lead,
        *,
        agent_id: str | None = None,
        purpose: VoiceCallPurpose | None = None,
        test_phone: str | None = None,
    ) -> TriggerOutcome:
        """Place a Bolna call for an existing lead.

        The shape is `app/events/dispatcher.py`'s, deliberately: **claim, send,
        record**. The `voice_call_executions` row is written and committed
        *before* the HTTP call, so a process that dies mid-request leaves a
        visible QUEUED row the retry worker can pick up, rather than a call that
        may or may not have been placed and no trace either way.

        This does make the outbound request inside a request handler, which is
        the one place this milestone departs from architecture rule 8. Rule 8
        governs the *event* bus — fan-out to endpoints a workspace registered,
        where nobody is waiting on the answer. A call trigger is a command whose
        `execution_id` the caller needs synchronously to correlate the webhook,
        and returning it is an explicit requirement of this milestone. The
        durability rule 8 exists to protect is kept by the committed QUEUED row
        and the retry worker; only the latency is different.
        """
        client, config = self._require_configured()
        resolved_agent = agent_id or config.agent_id
        if not resolved_agent:
            raise api_error(
                422,
                "voice_agent_not_configured",
                "No Bolna agent id configured for this deployment",
            )
        # Before anything is written or sent: a refused call leaves no QUEUED
        # row behind and costs Bolna nothing.
        if test_phone is None:
            await self._ensure_not_excluded(lead)
        self._ensure_calling_hours()
        await self._wallet().ensure_can_call()

        context = await self._context.get_context(lead)
        # Only the phone field, with no fallback to `identity_value`. That
        # fallback used to exist and was actively harmful: a workspace whose
        # identity is Name would hand Bolna a person's name to dial. Refusing
        # is the honest answer — "this lead has no number" is actionable,
        # where a call placed to "Perumal" is a vendor error message nobody
        # can trace back to a CRM configuration choice.
        recipient = context.phone
        # A test call (docs/15) carries this lead's context to the tester's own
        # phone instead. Everything else — memory, wallet, calling hours — is
        # exactly a real call's, which is the point of testing it.
        if test_phone is not None:
            recipient = self._test_recipient(test_phone)
        if not recipient:
            raise api_error(422, "lead_has_no_phone", "That lead has no phone number")

        idempotency_key = uuid.uuid4()
        user_data = await self.build_user_data(
            context, idempotency_key=idempotency_key, purpose=purpose
        )

        # Rent that has fallen due is charged before a number is chosen, so a
        # number the wallet stopped paying for is out of the rotation (docs/16).
        await NumberRequestService(self._session, workspace=self._workspace).settle_due()
        caller_phone = await self._next_calling_number()
        row = VoiceCallExecution(
            lead_id=lead.id,
            recipient_phone=recipient,
            caller_phone=caller_phone,
            agent_id=resolved_agent,
            idempotency_key=idempotency_key,
            status=VoiceCallStatus.QUEUED,
            context_sent=user_data,
            is_test=test_phone is not None,
        )
        self._session.add(row)
        await self._session.flush()
        # Committed before the call: see the docstring. A crash after this point
        # leaves a row somebody can act on.
        await self._session.commit()

        result = await client.place_call(
            BolnaCallRequest(
                agent_id=resolved_agent,
                recipient_phone_number=recipient,
                user_data=user_data,
                from_phone_number=caller_phone,
            )
        )

        row.attempts = (row.attempts or 0) + 1
        if result.ok:
            row.external_id = result.execution_id
            row.bolna_status = result.status
            row.status = VoiceCallStatus.DISPATCHED
            row.dispatched_at = dt.datetime.now(dt.UTC)
            row.last_error = None
        else:
            row.status = VoiceCallStatus.FAILED
            row.last_error = result.error
        await self._session.commit()

        return TriggerOutcome(
            execution=row,
            context=context,
            user_data=user_data,
            error=result.error,
            status_code=result.status_code,
        )

    async def _after_call(
        self,
        lead: Lead,
        row: VoiceCallExecution,
        *,
        succeeded: bool,
        now: dt.datetime,
        callback_key: str | None,
        callback_before: Any,
        failed: bool = False,
    ) -> None:
        """What a finished call sets in motion (docs/22): the callback the
        lead asked for, the retry of a call that never connected (docs/30),
        and every workflow that starts on "AI call finished"."""
        if callback_key is not None and succeeded:
            said = (lead.values or {}).get(callback_key)
            if said not in (None, "") and said != callback_before:
                await ScheduledCallService(
                    self._session,
                    workspace=self._workspace,
                    actor_id=self._actor_id,
                    hours=self._calling_hours,
                ).from_callback_request(lead, said=str(said), call_ended_at=now)

        if failed:
            await self._retry_unanswered(lead, now=now)

        ending = call_ending(row)
        data: dict[str, Any] = {
            "answered": "yes" if succeeded else "no",
            "status": row.bolna_status or "",
            "duration_seconds": row.duration_seconds or 0,
            "summary": row.summary or "",
            "hangup_by": ending.hangup_by or "",
            "hangup_reason": ending.hangup_reason or "",
        }
        await WorkflowEngine(self._session, workspace=self._workspace).run_trigger(
            "voice.call_finished", lead, data
        )

    async def _retry_unanswered(self, lead: Lead, *, now: dt.datetime) -> None:
        """Ring once more, later, a lead the AI could not reach (docs/30).

        Only a **failed** call gets here — busy, no answer, switched off. A
        call that connected and went nowhere was answered, and dialling that
        person again a quarter of an hour later is harassment, not follow-up.
        The caller decides that; this method trusts it.

        `max_attempts` counts the retries already booked for this lead **in
        the last day**, not for all time: a number nobody picks up is dropped
        after a couple of tries today, and is a fresh lead again tomorrow if
        someone queues it. Cancelled rows count too — the attempt was made.

        A lead someone has since scheduled by hand keeps that call:
        `ScheduledCallService.schedule` replaces the pending row, so the guard
        is here rather than there. Outside calling hours the retry lands when
        hours open, which `schedule` does for every source alike.
        """
        enabled, minutes, limit = read_retry_unanswered(self._workspace.settings)
        if not enabled:
            return
        since = now - dt.timedelta(days=1)
        rows = await self._session.execute(
            select(func.count())
            .select_from(VoiceScheduledCall)
            .where(
                VoiceScheduledCall.workspace_id == self._session.workspace_id,
                VoiceScheduledCall.lead_id == lead.id,
                VoiceScheduledCall.source == "RETRY",
                VoiceScheduledCall.created_at >= since,
            )
        )
        booked = int(rows.scalar() or 0)
        if booked >= limit:
            logger.info(
                "voice.retry lead %s already had %s retries today; not booking another",
                lead.id,
                booked,
            )
            return
        waiting = await ScheduledCallService(
            self._session,
            workspace=self._workspace,
            actor_id=self._actor_id,
            hours=self._calling_hours,
        ).pending_for(lead.id)
        if waiting is not None:
            return
        await ScheduledCallService(
            self._session,
            workspace=self._workspace,
            actor_id=self._actor_id,
            hours=self._calling_hours,
        ).schedule(
            lead,
            due_at=now + dt.timedelta(minutes=minutes),
            source="RETRY",
            reason=f"The AI call was not answered; trying again in {minutes} minutes",
        )

    async def _ensure_not_excluded(self, lead: Lead) -> None:
        """Refuse a lead the workspace's never-AI-call rule covers (docs/18).

        Checked here, the one place every call passes — the lead panel, a
        batch, anything later — so no caller can forget it. A test call rings
        the tester, not the lead, and is not refused.
        """
        rule = parse_rule(read_never_call(self._workspace.settings))
        if rule is None:
            return
        if await lead_matches(self._session, self._workspace, rule, lead.id):
            raise api_error(
                409,
                "lead_excluded_from_ai_calls",
                "This lead matches your “Never AI-call” rule, so the AI will not call them. "
                "Change the rule in Settings → AI calling rules if this is wrong.",
            )

    async def _next_calling_number(self) -> str | None:
        """The workspace's next calling number, in turn (docs/16).

        Rotating by how many calls the workspace has placed spreads them evenly,
        so no one number makes every call — the pattern carriers flag as spam.
        None when no numbers are set, and Bolna uses its default number.
        """
        numbers = list(self._workspace.voice_calling_numbers or [])
        if not numbers:
            return None
        placed = await self._session.execute(
            select(func.count())
            .select_from(VoiceCallExecution)
            .where(VoiceCallExecution.workspace_id == self._session.workspace_id)
        )
        return str(numbers[int(placed.scalar() or 0) % len(numbers)])

    def _test_recipient(self, phone: str) -> str:
        """The tester's number, normalised with the workspace's country code."""
        context = ValidationContext(
            default_country_code=self._workspace.default_country_code,
            currency=self._workspace.currency,
            timezone=self._workspace.timezone,
        )
        try:
            normalised = normalise_phone(phone, context)
        except FieldValueError as exc:
            raise api_error(422, "invalid_test_phone", exc.message) from exc
        if not normalised:
            raise api_error(422, "invalid_test_phone", "Enter the phone number to call")
        return normalised

    async def preview(self, lead: Lead, *, purpose: VoiceCallPurpose | None = None) -> CallPreview:
        """Exactly what a call to this lead would send, with nothing sent.

        Builds `user_data` through the same `build_user_data` a real trigger
        uses, so what an operator checks here is what the agent will get. No
        row is written, Bolna is not contacted, and no wallet, calling-hours
        or configuration check applies — looking costs nothing.
        """
        context = await self._context.get_context(lead)
        user_data = await self.build_user_data(
            context, idempotency_key=uuid.UUID(int=0), purpose=purpose
        )
        user_data["crm_idempotency"] = PREVIEW_IDEMPOTENCY
        return CallPreview(
            lead_id=lead.id,
            recipient_phone=context.phone,
            agent_id=self._config.agent_id if self._config else None,
            user_data=user_data,
            blank_variables=sorted(key for key, value in user_data.items() if value in ("", None)),
            previous_call_summary=context.last_call_summary,
            call_count=context.call_count,
        )

    # --- inbound ------------------------------------------------------------

    async def _execution_by_external_id(
        self, external_id: str, *, lock: bool = False
    ) -> VoiceCallExecution | None:
        """The execution row for a Bolna id, optionally row-locked.

        The webhook locks it (`SELECT … FOR UPDATE`). Bolna retries, and two
        deliveries of the same terminal status can arrive together; without the
        lock both would read `completed_at IS NULL` and both would write a call
        log. With it, the second waits, then sees the first one's
        `completed_at` and becomes a duplicate.
        """
        statement = (
            self._session.select(VoiceCallExecution)
            .where(VoiceCallExecution.external_id == external_id)
            .limit(1)
        )
        if lock:
            statement = statement.with_for_update()
        rows = await self._session.execute(statement)
        found: VoiceCallExecution | None = rows.scalar_one_or_none()
        return found

    async def _note(self, lead: Lead, *, body: str) -> None:
        """One AUTOMATION changeset, one timeline entry (rules 5 and 5a)."""
        writer = ActionWriter(self._session, actor_id=self._actor_id)
        await writer.open_changeset(
            source=ChangesetSource.AUTOMATION,
            summary=f"Voice call outcome recorded for {lead.identity_value}",
        )
        writer.record_note(lead, body=body)

    async def _lead_by_phone(self, call: NormalizedCallResult) -> tuple[Lead | None, str | None]:
        """Find the lead this call was with, by its phone number.

        Matches on the workspace's **phone field**, not its identity field. A
        workspace may identify leads by Name, and comparing a phone number
        against names never matches — which, with auto-create on, used to
        create a lead *named* "+91…".

        The number is normalised by the same validator the write path uses, so
        `9876543210` typed by a person and `+919876543210` from Bolna are one
        number under the workspace's own country code (rule 12).

        **Exactly one match or nothing.** Two leads sharing a number is a real
        state for a non-identity field, and picking one would be attaching a
        call to a person by guesswork. Ambiguity is reported as unmatched.

        Both numbers are tried, the likelier one first: the called number on
        an outbound call, the calling number on an inbound one. The other is
        the agent's own line, which matches no lead.

        Returns `(lead, normalised_number)`; either may be `None`.
        """
        phone_key = await self._context.phone_field_key()
        if phone_key is None:
            return None, None

        candidates = [call.recipient_phone, call.caller_phone]
        if call.direction == DIRECTION_INCOMING:
            candidates.reverse()

        first_normalised: str | None = None
        for raw in candidates:
            if not raw:
                continue
            normalised = await self._leads.normalise_field_value(phone_key, raw)
            if normalised is None:
                continue
            first_normalised = first_normalised or normalised
            rows = await self._session.execute(
                self._session.select(Lead)
                .where(Lead.values[phone_key].astext == normalised, Lead.deleted_at.is_(None))
                .limit(2)
            )
            matches: list[Lead] = list(rows.scalars().all())
            if len(matches) == 1:
                return matches[0], normalised
            if len(matches) > 1:
                # Ambiguous: refuse rather than guess, and do not try the
                # other number — that would be picking by elimination.
                return None, None
        return None, first_normalised

    async def _create_lead_for_call(self, phone: str, call: NormalizedCallResult) -> Lead | None:
        """Create the customer this call was with — only when explicitly enabled.

        Off by default (`BOLNA_CREATE_MISSING_LEADS=false`): an unmatched
        webhook must not invent a customer record. When a deployment does turn
        it on, it goes through `LeadService.create_lead`, the one create path.

        Only possible when the phone field *is* the identity. A workspace that
        identifies leads by name cannot have one created from a number alone,
        and writing the number into the name is the bug this replaces.
        """
        phone_key = await self._context.phone_field_key()
        identity_key = await self._leads.identity_key()
        if phone_key is None or phone_key != identity_key:
            return None

        values: dict[str, Any] = {identity_key: phone}
        # A name only if Bolna actually supplied one. Never invented.
        candidate = call.user_data.get("customer_name")
        if candidate:
            values["name"] = str(candidate)[:200]

        lead, _ = await self._leads.create_lead(values=values)
        await self._session.flush()
        return lead

    def _unmatched(self, call: NormalizedCallResult, *, external_id: str) -> Exception:
        """Refuse a delivery that belongs to no lead — loudly, with a reference.

        Never attached to a best guess. The log line carries a reference the
        operator can quote, the execution id, the status and the last four
        digits of the number: enough to find it in Bolna's dashboard, and
        nothing that makes the log itself sensitive.
        """
        reference = uuid.uuid4().hex[:12]
        number = call.recipient_phone or call.caller_phone or ""
        logger.warning(
            "voice.webhook unmatched reference=%s workspace=%s execution=%s status=%s phone=%s",
            reference,
            self._workspace.id,
            external_id,
            call.status or "-",
            f"…{number[-4:]}" if number else "-",
        )
        return api_error(
            422,
            "unknown_execution",
            "No CRM record of that execution, and the payload carries neither a "
            f"crm_lead_id nor a phone number matching exactly one lead (reference {reference})",
            reference=reference,
        )

    async def _lead_for_payload(
        self, call: NormalizedCallResult, *, external_id: str
    ) -> tuple[Lead, VoiceCallExecution]:
        """Resolve the lead this delivery belongs to, and its execution row.

        In descending order of certainty:

        1. **The execution row this CRM created** when it triggered the call —
           the CRM itself recorded which lead this execution is for.
        2. **`crm_lead_id`**, from `user_data` or from Bolna's echo of it in
           `context_details.recipient_data`. Resolved through `LeadService`, so
           only inside the authenticated workspace (contract §5). Covers §7's
           "webhook arrives before the trigger commits".
        3. **The phone field**, when `BOLNA_MATCH_BY_PHONE` is on, and only on
           an unambiguous match. Safe because every request here has already
           presented a valid, revocable workspace API key — a holder of that
           key can already update leads by phone through `/intake/leads`.
        4. **A new lead**, only when `BOLNA_CREATE_MISSING_LEADS` is on.

        Anything else is refused with a logged reference. Never matched by name.
        """
        existing = await self._execution_by_external_id(external_id, lock=True)
        if existing is not None:
            lead = await self._leads.get_lead(existing.lead_id)
            return lead, existing

        lead_from_payload: Lead | None = None
        raw_lead_id = call.crm_lead_id
        if raw_lead_id:
            try:
                lead_id = uuid.UUID(raw_lead_id)
            except ValueError:
                raise api_error(422, "invalid_lead_id", "crm_lead_id is not a valid id") from None
            # `get_lead` is workspace-scoped and 404s for anything outside it,
            # which is what makes a cross-workspace crm_lead_id unusable here.
            lead_from_payload = await self._leads.get_lead(lead_id)

        phone: str | None = None
        if lead_from_payload is None and self._match_by_phone:
            lead_from_payload, phone = await self._lead_by_phone(call)

        if lead_from_payload is None and phone is not None and self._create_missing_leads:
            lead_from_payload = await self._create_lead_for_call(phone, call)

        if lead_from_payload is None:
            raise self._unmatched(call, external_id=external_id)

        row = VoiceCallExecution(
            lead_id=lead_from_payload.id,
            recipient_phone=phone or call.recipient_phone or lead_from_payload.identity_value,
            agent_id=call.agent_id,
            external_id=external_id,
            status=VoiceCallStatus.DISPATCHED,
            context_sent={},
        )
        self._session.add(row)
        await self._session.flush()
        return lead_from_payload, row

    # --- turning an execution into a call log -------------------------------

    async def _disposition_for(
        self, *, status: str, duration: int, succeeded: bool
    ) -> CallDisposition | None:
        """Pick one of the *workspace's own* call dispositions for this call.

        Mirrors the rule the manual log-call form already follows
        (`app/models/pipeline.py`): the workspace's default disposition is the
        connected one, and `connected_call_min_seconds` is what "connected"
        means here. So a Bolna call that reached the customer and lasted long
        enough is dispositioned exactly as a human logging the same call would.

        Anything else looks for the matching system label, and falls through to
        the default if the workspace has archived it. Returning `None` — no live
        disposition at all — is possible and handled by the caller; it must not
        cost us the call record.
        """
        rows = await self._session.execute(
            self._session.select(CallDisposition)
            .where(CallDisposition.is_archived.is_(False))
            .order_by(CallDisposition.sort_order)
        )
        live: list[CallDisposition] = list(rows.scalars().all())
        if not live:
            return None

        default = next((d for d in live if d.is_default), live[0])
        threshold = self._workspace.connected_call_min_seconds
        if succeeded and duration >= threshold:
            return default

        label = STATUS_DISPOSITION_LABELS.get(status)
        if label:
            match = next((d for d in live if d.label == label), None)
            if match is not None:
                return match
        return default

    async def _outcome(
        self, status: str, lead: Lead, row: VoiceCallExecution, external_id: str
    ) -> WebhookOutcome:
        context = await self._context.get_context(lead)
        return WebhookOutcome(
            status=status,
            execution_id=external_id,
            lead_id=lead.id,
            written=False,
            call_count=context.call_count,
            last_call_summary=context.last_call_summary,
            call_summary=row.summary,
            summary_source=row.summary_source,
            call_log_id=row.call_action_id,
            call_id=row.id,
        )

    # --- upgrading an already-completed call ----------------------------------

    def _upgrade_reasons(self, row: VoiceCallExecution, call: NormalizedCallResult) -> list[str]:
        """What this delivery adds to a call that has already been recorded.

        Bolna reports a call more than once. At hangup it sends
        `call-disconnected` carrying the transcript; a few seconds later, once
        it has summarised and extracted, it sends `completed` carrying both.
        Production, 2026-09-20: the first was stored and the second — the one
        with the summary and the extraction — was discarded as a duplicate.

        So a later delivery is weighed rather than refused. It upgrades the row
        only for something the stored result genuinely lacks, and every reason
        is *additive*: nothing here can replace an AI summary with a fallback,
        a completed status with a failed one, or data with emptiness. An empty
        list means a true duplicate.
        """
        if not call.terminal:
            return []

        reasons: list[str] = []
        if call.vendor_summary and row.summary_source != SUMMARY_SOURCE_AI:
            reasons.append("summary")
        _, stored_extractions = extractions_from_payload(row.raw_payload)
        if flatten_extractions(call.extracted_data) and not stored_extractions:
            reasons.append("extraction")
        if call.succeeded and row.status != VoiceCallStatus.COMPLETED:
            reasons.append("status")
        if call.transcript and not row.transcript:
            reasons.append("transcript")
        return reasons

    async def _is_latest_call(self, lead: Lead, row: VoiceCallExecution) -> bool:
        """True when no newer call to this lead has already completed.

        An upgrade must never roll the lead's continuity summary back: if call
        B finished after call A, a late upgrade to A is recorded on A's own row
        and call log, but `last_call_summary` stays B's.
        """
        rows = await self._session.execute(
            self._session.select(VoiceCallExecution)
            .where(
                VoiceCallExecution.lead_id == lead.id,
                VoiceCallExecution.id != row.id,
                VoiceCallExecution.created_at > row.created_at,
                VoiceCallExecution.completed_at.is_not(None),
            )
            .limit(1)
        )
        return rows.scalar_one_or_none() is None

    # --- the stage a finished call implies ----------------------------------

    def _outcome_stage_ids(self) -> tuple[uuid.UUID | None, uuid.UUID | None]:
        """`(answered, unanswered)` for this workspace, or `(None, None)`.

        The namespace and its tolerance live in `app.services.voice_settings`,
        shared with the endpoint that writes it.
        """
        return read_outcome_stages(self._workspace.settings)

    def _outcome_target(
        self, call: NormalizedCallResult, answered: uuid.UUID | None, unanswered: uuid.UUID | None
    ) -> uuid.UUID | None:
        """Which configured stage this result justifies, or `None` for neither.

        Both arms demand positive evidence, and a result that supplies neither
        moves nothing:

        - **answered** needs `succeeded` *and* `had_conversation`. A vendor
          `completed` with no transcript and no talk time is an accepted API
          response, not proof that anybody spoke.
        - **unanswered** needs `failed` — a status Bolna lists as a real
          failure: busy, no-answer, a disconnect with nothing said, an
          unreachable or switched-off number. Not merely "did not succeed".

        The gap between them is deliberate. `terminal` is also true when a
        payload simply carries a summary under a status this release has never
        seen, and a processing problem on our side is not evidence that the
        caller could not be reached. Those move nothing and say why.
        """
        if call.succeeded and call.had_conversation:
            return answered
        if call.failed:
            return unanswered
        logger.info(
            "voice.stage no stage change: status=%s succeeded=%s conversation=%s failed=%s",
            call.status or "-",
            call.succeeded,
            call.had_conversation,
            call.failed,
        )
        return None

    async def _last_stage_change(self, lead: Lead) -> Action | None:
        rows = await self._session.execute(
            self._session.select(Action)
            .where(Action.lead_id == lead.id, Action.kind == SystemActionKind.STAGE_CHANGE)
            .order_by(Action.created_at.desc(), Action.id.desc())
            .limit(1)
        )
        action: Action | None = rows.scalar_one_or_none()
        return action

    def _review_service(self) -> ReviewService:
        """The extraction review queue, scoped like everything else.

        Takes the caller's projection from the `LeadService` it already holds,
        so a queued row is filtered by the same grants that govern every other
        lead read (rule 3).
        """
        return ReviewService(
            self._session,
            workspace=self._workspace,
            leads=self._leads,
            projection=self._leads.projection,
            actor_id=self._actor_id,
        )

    async def _move_stage_for_outcome(
        self, lead: Lead, call: NormalizedCallResult, *, correcting: bool = False
    ) -> uuid.UUID | None:
        """Move the lead to the stage this call's outcome implies, or do nothing.

        Two cases move a lead, and nothing else does:

        **The lead is still in the workspace's initial stage.** A finished call
        is the first real contact, so it belongs in the configured answered or
        unanswered stage. Keyed on `StageKind.INITIAL` rather than a label,
        because the label is the customer's.

        **A delayed delivery overturns this automation's own earlier verdict.**
        Bolna sends the hangup first and the completed result seconds later;
        the first can look unanswered while the second proves a conversation
        happened. The correction is allowed only when the lead's *most recent*
        stage change is this automation's own move into the unanswered stage —
        webhook writes carry no actor, a person's edit does. So a lead someone
        has since touched by hand, in either direction, is left alone.

        A lead in any other stage — the answered stage, won, lost, or any other
        active stage the workspace has — is never touched.

        Reuses `LeadService._apply_update`, so the stage change is validated,
        archived stages are refused, and a `STAGE_CHANGE` action carrying the
        old and new ids is written (architecture rules 5, 5a and 5b) exactly as
        a human edit would.
        """
        answered, unanswered = self._outcome_stage_ids()
        if answered is not None and answered == unanswered:
            logger.warning(
                "voice.stage %s maps answered and unanswered to the same stage %s; "
                "ambiguous, lead %s not moved",
                VOICE_OUTCOME_STAGES,
                answered,
                lead.id,
            )
            return None

        target = self._outcome_target(call, answered, unanswered)
        if target is None or target == lead.stage_id:
            return None

        current = await self._session.get(Stage, lead.stage_id) if lead.stage_id else None
        from_initial = current is not None and current.kind == StageKind.INITIAL
        correction = False
        if correcting and not from_initial and unanswered is not None:
            last = await self._last_stage_change(lead)
            correction = (
                lead.stage_id == unanswered
                and last is not None
                and last.actor_id is None
                and (last.payload or {}).get("new_stage_id") == str(unanswered)
            )
        if not (from_initial or correction):
            return None

        # `ScopedSession.get` is workspace-scoped, so another workspace's id
        # reads as absent. An archived target is refused by `_apply_update`,
        # but it is caught here too so the webhook logs why nothing moved.
        destination = await self._session.get(Stage, target)
        if destination is None or destination.is_archived:
            logger.warning(
                "voice.stage configured stage %s is missing or archived; lead %s not moved",
                target,
                lead.id,
            )
            return None
        if destination.kind != StageKind.ACTIVE:
            # The three singleton kinds are the pipeline's own ends. Moving a
            # lead into won, lost or back to the initial stage is a decision
            # about the deal, not a record of a phone call.
            logger.warning(
                "voice.stage configured stage %s is %s, not ACTIVE; lead %s not moved",
                target,
                destination.kind,
                lead.id,
            )
            return None

        writer = ActionWriter(self._session, actor_id=self._actor_id)
        await writer.open_changeset(
            source=ChangesetSource.AUTOMATION,
            summary=f"AI call outcome moved {lead.identity_value} to {destination.label}",
            lead_count=1,
        )
        await self._leads._apply_update(lead, writer, stage_id=target)
        await self._session.flush()
        logger.info(
            "voice.stage lead=%s -> stage=%s (%s)",
            lead.id,
            target,
            "corrected" if correction else "first outcome",
        )
        return target

    async def _upgrade(
        self,
        payload: VoiceExecutionWebhook,
        call: NormalizedCallResult,
        lead: Lead,
        row: VoiceCallExecution,
        external_id: str,
        reasons: list[str],
        now: dt.datetime,
    ) -> WebhookOutcome:
        """Fold a richer terminal delivery into the call already recorded.

        Updates the *same* row and the *same* `CALL_LOGGED` action — there is
        still exactly one call and one timeline entry. The call log is edited
        in place rather than appended to because it describes one call whose
        result arrived in two parts; a second entry would read as a second call.

        Only ever adds: a transcript or duration the new body lacks is kept from
        the old one, and an AI summary already stored is never replaced.
        """
        row.bolna_status = payload.status
        row.webhook_received_at = now
        row.raw_payload = payload.model_dump(mode="json")
        if call.transcript:
            row.transcript = call.transcript
        if call.duration_seconds:
            row.duration_seconds = call.duration_seconds
        duration = row.duration_seconds or 0

        # The summary: re-run against the richer body, and keep the result only
        # if it is better than what is stored.
        written = False
        if row.summary_source != SUMMARY_SOURCE_AI:
            summary = await summarize_call(call, self._summarizer)
            if summary.source == SUMMARY_SOURCE_AI or row.summary is None:
                row.summary = summary.text
                row.summary_source = summary.source
                row.summary_error = summary.error
            if summary.source == SUMMARY_SOURCE_AI and await self._is_latest_call(lead, row):
                _, written = await self._context.update_last_call_summary(
                    lead, summary=summary.text, external_id=external_id, record_note=False
                )

        if call.succeeded:
            row.status = VoiceCallStatus.COMPLETED

        # The one call log, brought up to date.
        if row.call_action_id is not None:
            action = await self._session.get(Action, row.call_action_id)
            if action is not None:
                updated = dict(action.payload or {})
                disposition = await self._disposition_for(
                    status=call.status, duration=duration, succeeded=call.succeeded
                )
                if disposition is not None:
                    updated["disposition_id"] = str(disposition.id)
                updated.update(
                    {
                        "notes": row.summary,
                        "duration_seconds": duration,
                        "call_status": call.status or None,
                        "summary_source": row.summary_source,
                        "has_transcript": bool(row.transcript),
                    }
                )
                # A new dict, so the JSONB change is actually detected.
                action.payload = updated
                action.body = row.summary

        # Read before the extraction writes, so a time the lead asked for on
        # *this* call can be told from one that was already on the lead.
        auto_callback, callback_key = read_auto_callback(self._workspace.settings)
        callback_before = (lead.values or {}).get(callback_key) if callback_key else None

        # Extraction, only when this delivery is the first to bring any. A
        # delivery repeating extractions already applied must not apply them
        # twice (a second low-confidence note is still a duplicate entry).
        extraction = ExtractionOutcome()
        if "extraction" in reasons and call.succeeded:
            extraction_writer = ActionWriter(self._session, actor_id=self._actor_id)
            await extraction_writer.open_changeset(
                source=ChangesetSource.AUTOMATION,
                summary=f"Voice extraction applied on {lead.identity_value}",
            )
            extractor = VoiceExtractionService(
                self._session,
                workspace=self._workspace,
                leads=self._leads,
                actor_id=self._actor_id,
                summary_disposition=(self._config.summary_disposition if self._config else None),
                # Always supplied, in both modes. The service decides whether
                # to use it by reading the workspace's mode, which keeps that
                # decision in one place rather than at each call site.
                reviews=self._review_service(),
                call_id=row.id,
            )
            extraction = await extractor.apply(payload, lead, extraction_writer)

        # The richer delivery can overturn the first verdict: a hangup with no
        # transcript reads as unanswered, and the completed result seconds
        # later proves there was a conversation. `correcting=True` lets that
        # one case move the lead out of the unanswered stage.
        # A test call never moves a stage: it says nothing about the lead.
        if not row.is_test:
            await self._move_stage_for_outcome(lead, call, correcting=True)

        # And what the call set in motion runs again, for the same reason the
        # stage move does.
        #
        # Bolna sends the hangup first and the extracted data seconds later.
        # The first delivery already ran every "AI call finished" workflow —
        # against a lead whose extracted fields were still empty, so a workflow
        # that asks "did they agree a consultation?" judged a blank and did
        # nothing. Production, 2027-01-02: the summary landed at 06:29:44 and
        # `consultation_outcome` at 06:30:01, seventeen seconds apart, and the
        # lead stayed in the answered stage when the extraction said the
        # customer would call back.
        #
        # Gated on the extraction having *written* something, so this is at
        # most one further run per call and only when the first one was
        # deciding blind. `"extraction" in reasons` already means this is the
        # first delivery to carry any, so a repeat delivery cannot reach here.
        # The callback the lead named is booked from here too — the field it
        # reads was written moments ago, by the extraction above.
        if extraction.written and not row.is_test:
            await self._after_call(
                lead,
                row,
                succeeded=call.succeeded,
                now=now,
                callback_key=callback_key if auto_callback else None,
                callback_before=callback_before,
                failed=call.failed,
            )

        # A duration that only arrived now is billed now; one already billed is
        # not billed again (`settle_call` charges only what is still owed).
        await self._wallet().settle_call(row)

        # When the authoritative result arrived.
        row.completed_at = now
        await self._session.commit()

        logger.info(
            "voice.webhook upgraded execution=%s lead=%s status=%s summary=%s reasons=%s",
            external_id,
            lead.id,
            call.status or "-",
            row.summary_source,
            ",".join(reasons),
        )
        outcome = await self._outcome("upgraded", lead, row, external_id)
        outcome.written = written
        outcome.extraction = extraction
        return outcome

    async def handle_execution(self, payload: VoiceExecutionWebhook) -> WebhookOutcome:
        """Process one Bolna delivery. Safe to call any number of times.

        Three outcomes, and only one of them writes:

        - **`duplicate`** — this execution already completed. Nothing is
          touched; a 200, because a non-2xx would make Bolna retry a delivery
          that has already been fully processed.
        - **`pending`** — a non-terminal status (`queued`, `ringing`,
          `in-progress`). The status and body are recorded; nothing else.
        - **`accepted`** — the first terminal delivery. In one transaction:

          1. the call's transcript, duration and summary are stored on its
             execution row;
          2. an AI summary is produced (Bolna's own, via `CallSummarizer`), or
             the safe fallback if there is none or summarising failed — never
             failing the webhook;
          3. **one** `CALL_LOGGED` action is written, marked `source: AI_CALL`,
             with the summary as its body — the timeline's "AI Call" entry;
          4. the lead's continuity summary (`last_call_summary`) is updated,
             only with a real AI summary — a placeholder would pollute the next
             call's prompt;
          5. extraction write-back runs on a successful call (docs/12), which
             only writes meaningful, changed values.

        The execution row is locked for the duration, so concurrent retries
        serialise and exactly one of them writes.
        """
        call = normalise_execution(
            payload.model_dump(mode="json"),
            summary_disposition=self._config.summary_disposition if self._config else None,
        )
        external_id = call.execution_id
        if not external_id:
            raise api_error(422, "missing_execution_id", "The payload carries no execution_id")

        lead, row = await self._lead_for_payload(call, external_id=external_id)
        now = dt.datetime.now(dt.UTC)

        # The idempotency gate — with one deliberate exception. A terminal
        # delivery that carries something the stored result lacks (Bolna's
        # summary, its extractions, or a completed status) *upgrades* the row
        # instead of being dropped. Everything else after the first terminal
        # delivery is a no-op, however many times Bolna retries.
        if row.completed_at is not None:
            reasons = self._upgrade_reasons(row, call)
            if not reasons:
                logger.info("voice.webhook duplicate execution=%s lead=%s", external_id, lead.id)
                return await self._outcome("duplicate", lead, row, external_id)
            return await self._upgrade(payload, call, lead, row, external_id, reasons, now)

        row.bolna_status = payload.status
        row.webhook_received_at = now
        if call.agent_id and not row.agent_id:
            row.agent_id = call.agent_id
        # Verbatim, on every delivery. The evidence that settles which keys
        # Bolna really sends; never logged, only stored.
        row.raw_payload = payload.model_dump(mode="json")

        if not call.terminal:
            await self._session.commit()
            logger.info(
                "voice.webhook pending execution=%s lead=%s status=%s",
                external_id,
                lead.id,
                call.status or "-",
            )
            return await self._outcome("pending", lead, row, external_id)

        duration = call.duration_seconds or 0
        summary = await summarize_call(call, self._summarizer)
        row.transcript = call.transcript
        row.duration_seconds = duration
        row.summary = summary.text
        row.summary_source = summary.source
        row.summary_error = summary.error

        written = False
        if summary.source == SUMMARY_SOURCE_AI:
            # `external_id` makes this independently idempotent. No NOTE: the
            # call log below carries the summary, and one call is one entry.
            _, written = await self._context.update_last_call_summary(
                lead, summary=summary.text, external_id=external_id, record_note=False
            )

        # The call itself, through `ActionWriter.record_call` — the method the
        # manual log-call form uses — so every report that counts calls counts
        # these too. `extra` marks it as an AI call and links it back.
        disposition = await self._disposition_for(
            status=call.status, duration=duration, succeeded=call.succeeded
        )
        call_action_id: uuid.UUID | None = None
        if disposition is not None:
            writer = ActionWriter(self._session, actor_id=self._actor_id)
            await writer.open_changeset(
                source=ChangesetSource.AUTOMATION,
                summary=f"AI call logged on {lead.identity_value}",
            )
            action = writer.record_call(
                lead,
                direction=call.direction,
                disposition_id=disposition.id,
                duration_seconds=duration,
                notes=summary.text,
                extra={
                    "source": AI_CALL_SOURCE,
                    "execution_id": external_id,
                    "call_id": str(row.id),
                    "call_status": call.status or None,
                    "summary_source": summary.source,
                    "has_transcript": call.transcript is not None,
                    **({"test": True} if row.is_test else {}),
                },
            )
            await self._session.flush()
            call_action_id = action.id
        else:
            # Every disposition archived. Do not lose the call: record it as a
            # note instead of failing the webhook.
            await self._note(
                lead,
                body=(
                    f"AI call ended (status: {call.status or 'unknown'}, {duration}s). "
                    f"{summary.text}"
                ),
            )
        row.call_action_id = call_action_id

        # What the callback field held before this call, so a time the lead
        # asked for on *this* call can be told from one asked for before.
        auto_callback, callback_key = read_auto_callback(self._workspace.settings)
        callback_before = (lead.values or {}).get(callback_key) if callback_key else None

        # Additive extraction write-back (docs/12), only on a terminal success:
        # a failed call may carry stale extracted data. Its own AUTOMATION
        # changeset, so an operator can undo it separately.
        extraction = ExtractionOutcome()
        if call.succeeded:
            extraction_writer = ActionWriter(self._session, actor_id=self._actor_id)
            await extraction_writer.open_changeset(
                source=ChangesetSource.AUTOMATION,
                summary=f"Voice extraction applied on {lead.identity_value}",
            )
            extractor = VoiceExtractionService(
                self._session,
                workspace=self._workspace,
                leads=self._leads,
                actor_id=self._actor_id,
                summary_disposition=(self._config.summary_disposition if self._config else None),
                # Always supplied, in both modes. The service decides whether
                # to use it by reading the workspace's mode, which keeps that
                # decision in one place rather than at each call site.
                reviews=self._review_service(),
                call_id=row.id,
            )
            extraction = await extractor.apply(payload, lead, extraction_writer)

        # The stage the outcome implies, in its own AUTOMATION changeset so an
        # operator can undo the move without undoing the call log. Never for a
        # test call: it was a tester on the phone, not the lead.
        moved_to: uuid.UUID | None = None
        if not row.is_test:
            moved_to = await self._move_stage_for_outcome(lead, call)
            await self._after_call(
                lead,
                row,
                succeeded=call.succeeded,
                now=now,
                callback_key=callback_key if auto_callback else None,
                callback_before=callback_before,
                failed=call.failed,
            )

        # Tell the people who watch this lead, in the same transaction as the
        # call record itself — a committed call that nobody was told about, or
        # a notification about a call that rolled back, are both worse than
        # either succeeding or failing together.
        #
        # `_actor_id` is None on the webhook path (Bolna is not a member), so
        # nobody is excluded as "the actor" here: the member who pressed the
        # button is told the outcome, which is the whole point.
        notifier = NotificationWriter(self._session, actor_id=self._actor_id)
        await notifier.prepare()
        if call.failed:
            notifier.add(
                kind=NotificationKind.AI_CALL_FAILED,
                lead=lead,
                call_id=row.id,
                # The provider's own status, not a parsed reason: this is the
                # word the operator will see in Bolna's dashboard too.
                context={"reason": f"Provider status: {call.status}." if call.status else ""},
            )
        else:
            notifier.add(
                kind=NotificationKind.AI_CALL_COMPLETED,
                lead=lead,
                call_id=row.id,
                # What the call actually changed, so the reader does not have
                # to open the lead to find out whether anything did.
                #
                # An id and a count, never a label or a value: the stage's
                # label is the workspace's word and is resolved when the
                # notification is read (docs/27 §2), and naming the written
                # fields would carry this writer's View grants to every later
                # reader — the same reason EXTRACTION_MISMATCH reports a count.
                context={
                    "stage_id": str(moved_to) if moved_to is not None else None,
                    "written": len(extraction.written),
                },
            )
            # A second, separate notification rather than a longer first one:
            # "the call is done" and "the CRM would not accept what the AI
            # heard" are different jobs for different people, and only one of
            # them needs doing today.
            if extraction.noted or extraction.queued:
                notifier.add(
                    kind=NotificationKind.EXTRACTION_MISMATCH,
                    lead=lead,
                    call_id=row.id,
                    context={
                        "unapplied": len(extraction.noted),
                        # The review-mode half: these are waiting for a
                        # person, which is a different job from a value the
                        # CRM simply declined.
                        "pending": len(extraction.queued),
                    },
                )

        row.completed_at = now
        row.status = VoiceCallStatus.FAILED if call.failed else VoiceCallStatus.COMPLETED
        # In the same transaction as the write-back, so a call is never logged
        # without being billed or billed without being logged.
        await self._wallet().settle_call(row)
        await self._session.commit()

        logger.info(
            "voice.webhook accepted execution=%s lead=%s status=%s summary=%s%s",
            external_id,
            lead.id,
            call.status or "-",
            summary.source,
            f" summary_error={summary.error}" if summary.error else "",
        )
        outcome = await self._outcome("accepted", lead, row, external_id)
        outcome.written = written
        outcome.extraction = extraction
        return outcome

    # --- lookups shared with the router -------------------------------------

    async def resolve_lead(self, *, lead_id: uuid.UUID | None, phone: str | None) -> Lead:
        """One lead, by CRM id or by phone. Never creates one.

        Both paths go through services that already exist — `LeadService` for
        the id, `VoiceContextService` for the number — so identity, phone
        normalisation (rule 12) and visibility behave exactly as they do
        everywhere else in the product.
        """
        if lead_id is not None:
            return await self._leads.get_lead(lead_id)
        if phone is not None:
            return await self._context.find_lead_by_phone(phone)
        raise not_found("Lead")  # pragma: no cover - schema enforces one of them
