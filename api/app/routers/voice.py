"""Voice-agent endpoints — the CRM side of the Bolna integration.

`docs/06-voice-integration-contract.md`,
`docs/09-context-continuity-and-bolna-integration.md`.

Two routers, because they have two different callers and therefore two
different authentication models:

- **`router`** is the workspace-scoped, member-authenticated surface: read a
  lead's voice context, record a summary against it, and place a call. It hangs
  off `require_workspace` like every other tenant endpoint and gates on the
  *existing* `calling` capability group (`view_call_history`, `log_calls`)
  rather than inventing a new one — those two flags already exist for exactly
  this kind of access, and both the Caller and Manager default templates grant
  them.

- **`executions_router`** is the machine surface: the completion webhook Bolna
  posts to. It authenticates with an API key, not a session, because the caller
  is a service and has no member. That key carries a permission template, so the
  write-back it drives is filtered through the same field matrix a person's
  would be (contract §3) — the machine path is not a hole in the permission
  model.

The path for both is the one contract §5 froze:
`/api/v1/workspaces/{workspace_id}/voice/...`.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.api_keys import ApiKeyScope, require_api_key, resolve_api_key
from app.auth.deps import CurrentUser, get_current_user
from app.auth.operator import is_platform_operator, require_platform_operator
from app.config import Settings
from app.dependencies import get_session
from app.errors import api_error
from app.fields.registry import FieldValueError, ValidationContext, normalise_phone
from app.integrations.bolna import (
    BolnaClient,
    BolnaSettings,
    HttpxBolnaClient,
    bolna_settings_from,
)
from app.models.billing import VoiceNumberRequest
from app.models.field import LeadField
from app.models.lead import Lead
from app.models.pipeline import Stage
from app.models.user import User
from app.models.voice import VoiceScheduledCall
from app.permissions import FieldProjectionService, FieldWriteFilter, load_grants
from app.schemas.common import Page, PageParams, page_params
from app.schemas.voice import (
    AutoCallbackSetting,
    AutoCallSetting,
    BulkCallCreate,
    BulkCallResult,
    BulkCallStatus,
    BulkCallStop,
    BulkCallStopped,
    ConfirmSweepSetting,
    ExtractionRead,
    NumberRequestCreate,
    NumberRequestFulfil,
    NumberRequestRead,
    NumberRequestsRead,
    ScheduledCallCreate,
    ScheduledCallRead,
    VoiceApprovalRead,
    VoiceApprovalWrite,
    VoiceCallDetailRead,
    VoiceCallingNumbersRead,
    VoiceCallingNumbersWrite,
    VoiceCallLeadRef,
    VoiceCallPreviewRead,
    VoiceCallPreviewRequest,
    VoiceCallSummaryRead,
    VoiceCallTrigger,
    VoiceCallTriggerResult,
    VoiceContextRead,
    VoiceExecutionResult,
    VoiceExecutionWebhook,
    VoiceInteraction,
    VoiceSummaryUpdate,
    VoiceSummaryUpdateResult,
    VoiceVariableRead,
)
from app.services.call_facts import CallFactService
from app.services.email import Outgoing, build_sender
from app.services.leads import MAX_BULK_LEADS, LeadService, lead_visibility_clause
from app.services.number_requests import NumberRequestService
from app.services.program_context import ProgramContextService
from app.services.scheduled_call_runner import calls_in_progress
from app.services.scheduled_calls import ScheduledCallService
from app.services.voice_approval import VoiceApprovalService
from app.services.voice_calls import VoiceCallService
from app.services.voice_context import VoiceContext, VoiceContextService
from app.services.voice_eligibility import EligibilityService
from app.services.voice_followup import VoiceFollowupService
from app.services.voice_history import CallWithLead, VoiceCallHistoryService
from app.services.voice_hours import CallingHours, parse_calling_hours
from app.services.voice_postcall import CallSummarizer, extractions_from_payload
from app.services.voice_recordings import call_ending, open_recording, recording_url
from app.services.voice_settings import (
    read_auto_call,
    read_auto_callback,
    read_confirm_sweep,
    read_retry_unanswered,
    write_auto_call,
    write_auto_callback,
    write_confirm_sweep,
    write_retry_unanswered,
)
from app.services.voice_variables import variable_catalogue
from app.tenancy.scoping import WorkspaceScope, require_workspace, require_workspace_admin

logger = logging.getLogger(__name__)

router = APIRouter(tags=["voice"])

#: Mounted separately in `app.main` under the same tenant prefix. A second
#: router object in one module is the shape `routers/pipeline.py` already uses
#: for its custom-actions surface.
executions_router = APIRouter(tags=["voice"])

#: The route Bolna itself posts to. Unscoped by path — the workspace comes from
#: the key, exactly as `/api/v1/intake/*` already works — because a webhook URL
#: pasted into a vendor dashboard should carry one secret, not a secret plus a
#: workspace id somebody could edit.
bolna_router = APIRouter(tags=["voice"])


def _require(scope: WorkspaceScope, capability: str) -> None:
    if not scope.capability("calling", capability):
        raise api_error(
            403,
            "insufficient_permissions",
            f"This permission template does not allow: {capability.replace('_', ' ')}",
        )


async def _lead_service(
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
) -> LeadService:
    """Same construction `routers/leads.py` uses — the caller's projection
    and write filter are already bound before the service exists."""
    return LeadService(
        scope.session,
        workspace=scope.workspace,
        projection=await scope.projection(),
        write_filter=await scope.write_filter(),
        actor_id=scope.membership_id,
        visible_membership_ids=scope.visible_membership_ids,
        sees_all=scope.sees_all_members,
    )


async def _voice_service(
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    leads: Annotated[LeadService, Depends(_lead_service)],
) -> VoiceContextService:
    return VoiceContextService(
        scope.session,
        workspace=scope.workspace,
        leads=leads,
        visible_membership_ids=scope.visible_membership_ids,
        sees_all=scope.sees_all_members,
        actor_id=scope.membership_id,
    )


# --- the Bolna seam --------------------------------------------------------

#: Distinguishes "no override installed" from "overridden to unconfigured".
#: `None` cannot carry both meanings: a test that sets the attribute to `None`
#: is saying this deployment has no Bolna credentials, and falling back to the
#: process environment there would make the result depend on whether the
#: machine running the suite happens to export `BOLNA_API_KEY`.
_NO_OVERRIDE: Any = object()


def bolna_config(request: Request) -> BolnaSettings | None:
    """Resolved Bolna configuration, or `None` when this deployment has none.

    `app.state.bolna_settings` wins whenever the attribute exists, which is how
    the test suite supplies a configuration without an environment — the same
    override shape `app.state.email_sender` already uses for SMTP. Setting it
    to `None` is an override too, meaning unconfigured.
    """
    override = getattr(request.app.state, "bolna_settings", _NO_OVERRIDE)
    if override is not _NO_OVERRIDE:
        return override if isinstance(override, BolnaSettings) else None
    return bolna_settings_from(request.app.state.settings)


def bolna_client(request: Request) -> BolnaClient | None:
    """The client, or `None` when unconfigured.

    `app.state.bolna_client` wins whenever the attribute exists, `None`
    included. That is the seam the whole test suite runs through:
    `RecordingBolnaClient` captures the exact `user_data`
    that would have gone to Bolna, so the integration is verified end to end
    without a network call or a paid minute.
    """
    override = getattr(request.app.state, "bolna_client", _NO_OVERRIDE)
    if override is not _NO_OVERRIDE:
        client: BolnaClient | None = override
        return client
    config = bolna_config(request)
    if config is None:
        return None
    return HttpxBolnaClient(config)


def call_summarizer(request: Request) -> CallSummarizer | None:
    """`app.state.call_summarizer` when a test installs one; else the default.

    `None` means `VoiceCallService` uses `VendorCallSummarizer` — Bolna's own
    LLM summary. Same override seam as `bolna_client`.
    """
    override = getattr(request.app.state, "call_summarizer", None)
    if override is not None:
        summarizer: CallSummarizer = override
        return summarizer
    return None


def _calling_hours_for(settings: Settings, user: CurrentUser) -> CallingHours | None:
    """The permitted window, or `None` for the platform operator.

    India's telemarketing rules allow commercial calls between 09:00 and 21:00,
    and the CRM holds every member of every workspace to that. The operator is
    whoever runs the deployment and tests it, so they are let through, using
    the `None` that already means "no restriction" — a choice of window rather
    than a second code path around the check.

    Deliberately neither a workspace setting nor a permission: a client's own
    admin must not be able to grant this to themselves, and nothing inside the
    app can make anybody the operator (`app.auth.operator`).

    Only the interactive trigger consults this. A *scheduled* call is placed by
    the worker with no user at all, so it stays inside the window whoever
    created it.
    """
    if is_platform_operator(settings, user):
        return None
    return parse_calling_hours(settings.voice_calling_hours)


async def _voice_call_service(
    request: Request,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    leads: Annotated[LeadService, Depends(_lead_service)],
    voice: Annotated[VoiceContextService, Depends(_voice_service)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> VoiceCallService:
    return VoiceCallService(
        scope.session,
        workspace=scope.workspace,
        leads=leads,
        context=voice,
        client=bolna_client(request),
        config=bolna_config(request),
        actor_id=scope.membership_id,
        match_by_phone=request.app.state.settings.bolna_match_by_phone,
        create_missing_leads=request.app.state.settings.bolna_create_missing_leads,
        program_context=ProgramContextService(request.app.state.settings.kb_base_url),
        calling_hours=_calling_hours_for(request.app.state.settings, current_user),
        # `app.state.clock` is the test seam, like `bolna_client`.
        clock=getattr(request.app.state, "clock", None),
    )


def _to_read(context: VoiceContext) -> VoiceContextRead:
    return VoiceContextRead(
        lead_id=context.lead_id,
        identity_value=context.identity_value,
        name=context.name,
        phone=context.phone,
        email=context.email,
        stage_id=context.stage_id,
        stage_name=context.stage_name,
        assignee_id=context.assignee_id,
        assignee_name=context.assignee_name,
        values=context.values,
        last_call_summary=context.last_call_summary,
        last_call_at=context.last_call_at,
        call_count=context.call_count,
        recent_interactions=[
            VoiceInteraction(
                kind=item["kind"], body=item.get("body"), performed_at=item["performed_at"]
            )
            for item in context.recent_interactions
        ],
        created_at=context.created_at,
        last_action_at=context.last_action_at,
    )


# --- context (Phase 1) -----------------------------------------------------


@router.get(
    "/voice/context/{lead_id}",
    response_model=VoiceContextRead,
    summary="Full voice-agent context for one lead, by CRM lead id",
)
async def get_voice_context_by_id(
    lead_id: uuid.UUID,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    leads: Annotated[LeadService, Depends(_lead_service)],
    voice: Annotated[VoiceContextService, Depends(_voice_service)],
) -> VoiceContextRead:
    _require(scope, "view_call_history")
    lead = await leads.get_lead(lead_id)
    return _to_read(await voice.get_context(lead))


@router.get(
    "/voice/context",
    response_model=VoiceContextRead,
    summary="Full voice-agent context for one lead, by phone number",
)
async def get_voice_context_by_phone(
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    voice: Annotated[VoiceContextService, Depends(_voice_service)],
    phone: Annotated[str, Query(min_length=1, max_length=32)],
) -> VoiceContextRead:
    """The lookup a Bolna trigger actually has on hand — an inbound caller's
    number — before it knows any CRM id."""
    _require(scope, "view_call_history")
    lead = await voice.find_lead_by_phone(phone)
    return _to_read(await voice.get_context(lead))


@router.put(
    "/voice/context/{lead_id}/summary",
    response_model=VoiceSummaryUpdateResult,
    summary="Record the summary of the latest call (idempotent on external_id)",
)
async def update_voice_summary(
    lead_id: uuid.UUID,
    payload: VoiceSummaryUpdate,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    leads: Annotated[LeadService, Depends(_lead_service)],
    voice: Annotated[VoiceContextService, Depends(_voice_service)],
) -> VoiceSummaryUpdateResult:
    _require(scope, "log_calls")
    lead = await leads.get_lead(lead_id)
    _, written = await voice.update_last_call_summary(
        lead, summary=payload.summary, external_id=payload.external_id
    )
    await scope.session.commit()
    # Re-read after commit so the response reflects exactly what is now
    # durable, not just what this request thinks it wrote.
    context = await voice.get_context(lead)
    return VoiceSummaryUpdateResult(context=_to_read(context), written=written)


# --- calling numbers (docs/16) ----------------------------------------------


@router.get(
    "/voice/calling-numbers",
    response_model=VoiceCallingNumbersRead,
    summary="The numbers this workspace's AI calls go out from",
)
async def get_calling_numbers(
    request: Request,
    scope: Annotated[WorkspaceScope, Depends(require_workspace_admin)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> VoiceCallingNumbersRead:
    return VoiceCallingNumbersRead(
        numbers=list(scope.workspace.voice_calling_numbers or []),
        editable=is_platform_operator(request.app.state.settings, current_user),
    )


@router.put(
    "/voice/calling-numbers",
    response_model=VoiceCallingNumbersRead,
    summary="Set the calling numbers, in rotation order (operator only)",
)
async def set_calling_numbers(
    payload: VoiceCallingNumbersWrite,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    _operator: Annotated[CurrentUser, Depends(require_platform_operator)],
) -> VoiceCallingNumbersRead:
    """The numbers are bought in the operator's Bolna account, so they are the
    operator's to assign. Swapping a number flagged as spam is one save: the
    next call goes out from the new list, no deploy and no agent change.
    """
    context = ValidationContext(
        default_country_code=scope.workspace.default_country_code,
        currency=scope.workspace.currency,
        timezone=scope.workspace.timezone,
    )
    numbers: list[str] = []
    for raw in payload.numbers:
        if not raw.strip():
            continue
        try:
            normalised = normalise_phone(raw, context)
        except FieldValueError as exc:
            raise api_error(422, "invalid_calling_number", f"{raw!r}: {exc.message}") from exc
        if normalised and normalised not in numbers:
            numbers.append(normalised)
    scope.workspace.voice_calling_numbers = numbers
    await scope.session.commit()
    return VoiceCallingNumbersRead(numbers=numbers, editable=True)


# --- number requests (docs/16) ----------------------------------------------


def _request_read(row: VoiceNumberRequest) -> NumberRequestRead:
    return NumberRequestRead(
        id=row.id,
        status=row.status,
        region=row.region,
        note=row.note,
        monthly_price=f"{row.monthly_price:.2f}",
        currency=row.currency,
        phone_number=row.phone_number,
        paid_until=row.paid_until,
        created_at=row.created_at,
        fulfilled_at=row.fulfilled_at,
        cancelled_at=row.cancelled_at,
    )


@router.get(
    "/voice/number-requests",
    response_model=NumberRequestsRead,
    summary="This workspace's calling-number requests and rentals",
)
async def list_number_requests(
    request: Request,
    scope: Annotated[WorkspaceScope, Depends(require_workspace_admin)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> NumberRequestsRead:
    """Charges any rent that has fallen due first, so the list is current."""
    service = NumberRequestService(scope.session, workspace=scope.workspace)
    await service.settle_due()
    await scope.session.commit()
    settings = request.app.state.settings
    return NumberRequestsRead(
        items=[_request_read(row) for row in await service.list()],
        monthly_price=f"{settings.voice_number_monthly_price:.2f}",
        currency=scope.workspace.currency,
        is_operator=is_platform_operator(settings, current_user),
    )


@router.post(
    "/voice/number-requests",
    response_model=NumberRequestRead,
    status_code=201,
    summary="Request a calling number; the first 30 days come from the wallet",
)
async def create_number_request(
    payload: NumberRequestCreate,
    request: Request,
    scope: Annotated[WorkspaceScope, Depends(require_workspace_admin)],
) -> NumberRequestRead:
    """A client can only ask. The operator buys the number and fulfils it.

    402 when the wallet cannot cover the first 30 days; 404
    `wallet_not_configured` when the workspace has no wallet. Either way,
    nothing is recorded.
    """
    settings = request.app.state.settings
    service = NumberRequestService(scope.session, workspace=scope.workspace)
    row = await service.request(
        price=settings.voice_number_monthly_price,
        region=payload.region,
        note=payload.note,
        requested_by_id=scope.membership_id,
    )
    await scope.session.commit()
    await _tell_operator_about(request, scope.workspace.name, row)
    return _request_read(row)


@router.post(
    "/voice/number-requests/{request_id}/fulfil",
    response_model=NumberRequestRead,
    summary="Fulfil a request with the number bought in Bolna (operator only)",
)
async def fulfil_number_request(
    request_id: uuid.UUID,
    payload: NumberRequestFulfil,
    request: Request,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> NumberRequestRead:
    service = NumberRequestService(scope.session, workspace=scope.workspace)
    # Found first, then authorised: another workspace's request id is a 404
    # like every foreign id, never an "operator only" that confirms nothing.
    await service.get(request_id)
    _require_operator(request, current_user)
    row = await service.fulfil(request_id, payload.phone_number)
    await scope.session.commit()
    return _request_read(row)


@router.post(
    "/voice/number-requests/{request_id}/cancel",
    response_model=NumberRequestRead,
    summary="Cancel: refund a pending request, or release a rented number (operator only)",
)
async def cancel_number_request(
    request_id: uuid.UUID,
    request: Request,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> NumberRequestRead:
    service = NumberRequestService(scope.session, workspace=scope.workspace)
    # Found first, then authorised: another workspace's request id is a 404
    # like every foreign id, never an "operator only" that confirms nothing.
    await service.get(request_id)
    _require_operator(request, current_user)
    row = await service.cancel(request_id)
    await scope.session.commit()
    return _request_read(row)


def _require_operator(request: Request, user: CurrentUser) -> None:
    if not is_platform_operator(request.app.state.settings, user):
        raise api_error(
            403,
            "operator_only",
            "Only the platform operator can do this. Contact your account manager.",
        )


async def _tell_operator_about(
    request: Request, workspace_name: str, row: VoiceNumberRequest
) -> None:
    """Email the operator that a number is waiting to be bought. Best effort:
    a mail failure never undoes a request the client has already paid for."""
    settings = request.app.state.settings
    recipients = tuple(settings.platform_operator_emails)
    if not recipients:
        return
    sender = getattr(request.app.state, "email_sender", None) or build_sender(settings)
    wish = f" from {row.region}" if row.region else ""
    try:
        await sender.send(
            Outgoing(
                to=recipients,
                subject=f"{workspace_name} requested a calling number",
                body=(
                    f"{workspace_name} requested a calling number{wish} and paid "
                    f"{row.currency} {row.monthly_price:.2f} for the first 30 days.\n\n"
                    + (f"Their note: {row.note}\n\n" if row.note else "")
                    + "Buy a number in Bolna (Phone numbers), then fulfil the request in the CRM "
                    "under Settings > Calling numbers."
                ),
            )
        )
    except Exception:
        logger.exception("number_request_email.failed", extra={"request": str(row.id)})


# --- approval for AI calling (docs/15) -------------------------------------


@router.put(
    "/voice/approvals/{lead_id}",
    response_model=VoiceApprovalRead,
    summary="Approve a lead for AI calling, or remove the approval",
)
async def set_voice_approval(
    lead_id: uuid.UUID,
    payload: VoiceApprovalWrite,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    leads: Annotated[LeadService, Depends(_lead_service)],
) -> VoiceApprovalRead:
    """Gated on `calling.log_calls`, the same flag that lets a member place a
    call: approving a lead for calling is deciding that it will be called.

    `get_lead` applies the caller's lead visibility, so a lead they cannot see
    is a 404 here exactly as it is everywhere else.
    """
    _require(scope, "log_calls")
    lead = await leads.get_lead(lead_id)
    changed = await VoiceApprovalService(scope.session, actor_id=scope.membership_id).set_approved(
        lead, approved=payload.approved
    )
    await scope.session.commit()
    return VoiceApprovalRead(
        lead_id=lead.id,
        approved=lead.voice_approved_at is not None,
        approved_at=lead.voice_approved_at,
        approved_by_id=lead.voice_approved_by_id,
        changed=changed,
    )


# --- outbound trigger (Phase 2) --------------------------------------------


@router.post(
    "/voice/calls",
    response_model=VoiceCallTriggerResult,
    summary="Place a Bolna call to an existing lead, carrying its CRM context",
)
async def trigger_voice_call(
    payload: VoiceCallTrigger,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    calls: Annotated[VoiceCallService, Depends(_voice_call_service)],
) -> VoiceCallTriggerResult:
    """Resolve the lead, load its context, and hand Bolna the call.

    Gated on `calling.log_calls` — the existing flag that governs writing call
    activity against a lead, which is what this does — rather than a new
    capability. Adding one would mean editing the five default permission
    templates, and this milestone is not allowed to change the permission model
    for everybody in order to ship a feature for one integration.

    The lead is resolved, never created. An unknown number is a 404: a voice
    trigger that invented a customer record is how a CRM ends up holding two of
    the same person.
    """
    _require(scope, "log_calls")
    lead = await calls.resolve_lead(lead_id=payload.lead_id, phone=payload.phone)

    # Consent and the calling window, if this workspace configured either.
    # Here rather than in the UI because a hidden button is not a boundary —
    # anything holding a token can POST this route directly, and the thing on
    # the other side of it is a real phone ringing.
    decision = await EligibilityService(scope.session, scope.workspace).check(lead)
    if not decision.allowed:
        raise api_error(403, decision.code or "call_not_permitted", decision.message or "")

    # A follow-up is refused, not downgraded to a first call. Silently placing
    # the wrong conversation would have the agent open with "last time you were
    # asking about…" to somebody it has never spoken to, and the operator would
    # have no idea it had happened.
    purpose = None
    if payload.followup:
        readiness = await VoiceFollowupService(scope.session).readiness(lead.id)
        if not readiness.allowed:
            raise api_error(422, "followup_not_available", readiness.reason or "")
        purpose = readiness.purpose

    outcome = await calls.trigger(
        lead, agent_id=payload.agent_id, purpose=purpose, test_phone=payload.test_phone
    )
    row = outcome.execution
    return VoiceCallTriggerResult(
        call_id=row.id,
        lead_id=row.lead_id,
        execution_id=row.external_id,
        status=row.status.value,
        bolna_status=row.bolna_status,
        agent_id=row.agent_id,
        recipient_phone=row.recipient_phone,
        user_data=outcome.user_data,
        # What this call was told about the previous one. The single most
        # useful line in the response for anybody verifying continuity.
        previous_call_summary=outcome.context.last_call_summary,
        call_count=outcome.context.call_count,
        error=outcome.error,
        is_test=row.is_test,
    )


@router.post(
    "/voice/calls/preview",
    response_model=VoiceCallPreviewRead,
    summary="What a call to this lead would send the agent — nothing is called",
)
async def preview_voice_call(
    payload: VoiceCallPreviewRequest,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    calls: Annotated[VoiceCallService, Depends(_voice_call_service)],
) -> VoiceCallPreviewRead:
    """Every variable and its value, exactly as a real call would build them.

    Same gate as placing a call (`calling.log_calls`), because it shows the
    same data. Writes nothing and contacts nobody, so it is safe to use as
    often as needed — before a pilot, after editing a lead, while tuning the
    agent's script.
    """
    _require(scope, "log_calls")
    lead = await calls.resolve_lead(lead_id=payload.lead_id, phone=payload.phone)
    purpose = None
    if payload.followup:
        readiness = await VoiceFollowupService(scope.session).readiness(lead.id)
        if not readiness.allowed:
            raise api_error(422, "followup_not_available", readiness.reason or "")
        purpose = readiness.purpose
    preview = await calls.preview(lead, purpose=purpose)
    return VoiceCallPreviewRead(
        lead_id=preview.lead_id,
        recipient_phone=preview.recipient_phone,
        agent_id=preview.agent_id,
        user_data=preview.user_data,
        blank_variables=preview.blank_variables,
        previous_call_summary=preview.previous_call_summary,
        call_count=preview.call_count,
    )


@router.get(
    "/voice/variables",
    response_model=list[VoiceVariableRead],
    summary="Every variable an agent's prompt can use, and what it holds",
)
async def list_voice_variables(
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
) -> list[VoiceVariableRead]:
    """The workspace's own fields the caller may see, then the reserved ones.

    Written `{name}` in the agent's prompt. Gated on `calling.view_call_history`.
    """
    _require(scope, "view_call_history")
    rows = await scope.session.execute(
        scope.session.select(LeadField).order_by(LeadField.sort_order)
    )
    fields = list(rows.scalars().all())
    projection = await scope.projection()
    visible = projection.visible_field_keys([field.key for field in fields])
    return [
        VoiceVariableRead(
            name=item.name,
            kind=item.kind,
            label=item.label,
            description=item.description,
            always_sent=item.always_sent,
            field_type=item.field_type,
        )
        for item in variable_catalogue(
            fields,
            visible,
            await CallFactService(scope.session, workspace=scope.workspace).catalogue(),
        )
    ]


# --- reading past calls (docs/13 §6) ---------------------------------------


async def _history_service(
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    leads: Annotated[LeadService, Depends(_lead_service)],
) -> VoiceCallHistoryService:
    return VoiceCallHistoryService(
        scope.session,
        workspace=scope.workspace,
        leads=leads,
        visible_membership_ids=scope.visible_membership_ids,
        sees_all=scope.sees_all_members,
    )


def _lead_ref(entry: CallWithLead) -> VoiceCallLeadRef:
    return VoiceCallLeadRef(
        lead_id=entry.lead.id,
        identity_value=entry.lead.identity_value,
        primary_h1=entry.primary_h1,
        primary_h2=entry.primary_h2,
        primary_h1_label=entry.primary_h1_label,
        primary_h2_label=entry.primary_h2_label,
    )


def _call_summary(entry: CallWithLead) -> VoiceCallSummaryRead:
    call = entry.call
    ending = call_ending(call)
    return VoiceCallSummaryRead(
        id=call.id,
        lead=_lead_ref(entry),
        execution_id=call.external_id,
        status=call.status.value,
        bolna_status=call.bolna_status,
        duration_seconds=call.duration_seconds,
        summary=call.summary,
        summary_source=call.summary_source,
        agent_id=call.agent_id,
        created_at=call.created_at,
        dispatched_at=call.dispatched_at,
        completed_at=call.completed_at,
        is_test=call.is_test,
        has_recording=recording_url(call) is not None,
        hangup_by=ending.hangup_by,
        hangup_reason=ending.hangup_reason,
        ring_seconds=ending.ring_seconds,
    )


@router.get(
    "/voice/calls",
    response_model=Page[VoiceCallSummaryRead],
    summary="AI calls, newest first — the whole workspace's or one lead's",
)
async def list_voice_calls(
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    history: Annotated[VoiceCallHistoryService, Depends(_history_service)],
    params: Annotated[PageParams, Depends(page_params)],
    lead_id: Annotated[uuid.UUID | None, Query()] = None,
    completed_only: Annotated[bool, Query()] = False,
) -> Page[VoiceCallSummaryRead]:
    """The call list, and the lead panel's "most recent completed call".

    Gated on the existing `calling.view_call_history` — the flag that already
    governs seeing a lead's call activity, which is exactly what this is.
    `lead_id` plus `completed_only=true&limit=1` is how the lead card asks for
    its one call; no separate endpoint exists for it, because this is the same
    question with a narrower filter.
    """
    _require(scope, "view_call_history")
    entries, total = await history.list_calls(
        lead_id=lead_id,
        completed_only=completed_only,
        limit=params.limit,
        offset=params.offset,
    )
    return Page(
        items=[_call_summary(entry) for entry in entries],
        total=total,
        limit=params.limit,
        offset=params.offset,
    )


@router.get(
    "/voice/calls/{call_id}",
    response_model=VoiceCallDetailRead,
    summary="One AI call in full: transcript, extracted data, sanitised payload",
)
async def get_voice_call(
    call_id: uuid.UUID,
    request: Request,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    history: Annotated[VoiceCallHistoryService, Depends(_history_service)],
) -> VoiceCallDetailRead:
    """Everything stored about one call.

    The raw provider payload is sanitised on the way out — redacted by key
    name, plus an exact-match pass for the deployment's own Bolna credential in
    case an upstream ever echoed it back. The stored row is untouched: this is
    a read, and nothing in the API writes `raw_payload`.
    """
    _require(scope, "view_call_history")
    entry = await history.get_call(call_id)
    call = entry.call
    config = bolna_config(request)
    base = _call_summary(entry)
    # Sanitise once, then read the extractions out of the *sanitised* body —
    # so anything redacted there is redacted here too, and the two sections
    # can never disagree about what this call produced.
    payload = history.sanitised_payload(call, secret=config.api_key if config else None)
    extracted, entries = extractions_from_payload(payload)
    return VoiceCallDetailRead(
        **base.model_dump(),
        recipient_phone=call.recipient_phone,
        caller_phone=call.caller_phone,
        transcript=call.transcript,
        extracted_data=extracted,
        extractions=[
            ExtractionRead(
                group=item.group,
                name=item.name,
                path=item.path,
                value=item.value,
                confidence=item.confidence,
            )
            for item in entries
        ],
        raw_payload=payload,
        webhook_received_at=call.webhook_received_at,
        call_log_id=call.call_action_id,
        summary_error=call.summary_error,
        last_error=call.last_error,
    )


# --- inbound completion webhook (Phase 2) ----------------------------------


async def _api_key_lead_service(scope: ApiKeyScope) -> LeadService:
    """A `LeadService` whose chokepoints are the *key's* permission template.

    Lifted from `app.events.intake.IntakeService._lead_service` on purpose: the
    machine path must build its services exactly the way the other machine path
    does, or the two would drift and one of them would end up as an admin
    bypass. A key that cannot Edit a field is refused that field by name, just
    as a person would be.
    """
    rows = await scope.session.execute(
        scope.session.select(LeadField).order_by(LeadField.sort_order)
    )
    fields = list(rows.scalars().all())
    grants = await load_grants(
        scope.session,
        template_id=scope.template.id,
        is_admin=scope.is_admin,
        all_field_keys={f.id: f.key for f in fields},
    )
    return LeadService(
        scope.session,
        workspace=scope.workspace,
        projection=FieldProjectionService(grants),
        write_filter=FieldWriteFilter(grants),
        # No membership, so no actor: the timeline records the change without
        # attributing it to a person who did not make it.
        actor_id=None,
        visible_membership_ids=frozenset(),
        sees_all=True,
    )


@router.get(
    "/voice/calls/{call_id}/recording",
    response_class=StreamingResponse,
    summary="Play one call's recording (streamed through the CRM)",
)
async def get_voice_call_recording(
    call_id: uuid.UUID,
    request: Request,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    history: Annotated[VoiceCallHistoryService, Depends(_history_service)],
) -> StreamingResponse:
    """The audio, for whoever may see the call — never Bolna's open link.

    Same permission and the same 404 for another workspace's call as the call
    page itself. Cached privately by the browser only, so replaying is quick
    and nothing in between keeps a copy.
    """
    _require(scope, "view_call_history")
    entry = await history.get_call(call_id)
    url = recording_url(entry.call)
    if url is None:
        raise api_error(404, "no_recording", "This call has no recording")
    stream = await open_recording(
        url,
        hosts=request.app.state.settings.voice_recording_hosts,
        transport=getattr(request.app.state, "recording_transport", None),
    )
    headers = {
        "Cache-Control": "private, max-age=3600",
        "Content-Disposition": f'inline; filename="call-{call_id}.mp3"',
    }
    if stream.length:
        headers["Content-Length"] = stream.length
    return StreamingResponse(stream.chunks(), media_type=stream.media_type, headers=headers)


@executions_router.post(
    "/voice/executions",
    response_model=VoiceExecutionResult,
    summary="Bolna call-completion webhook (idempotent on execution_id)",
)
async def receive_voice_execution(
    workspace_id: uuid.UUID,
    payload: VoiceExecutionWebhook,
    request: Request,
    scope: Annotated[ApiKeyScope, Depends(require_api_key)],
) -> VoiceExecutionResult:
    """Fold a finished Bolna call back onto the lead it belongs to.

    Authenticated by API key (`X-API-Key`), which is what the CRM already has
    for machine callers — contract §5 wrote this as a bearer token, but the
    mechanism M10 actually shipped is the header, and inventing a second
    machine-auth scheme for one integration would be worse than the wording
    drift.

    The workspace in the path must match the key's own. The key is the
    authority; the path is checked so a misconfigured webhook URL fails loudly
    instead of writing somewhere surprising.

    Always a 200 for a delivery it understands, including a duplicate. Bolna
    retries on non-2xx, and retrying a delivery that has already been processed
    in full helps nobody.
    """
    if workspace_id != scope.workspace_id:
        # 404 rather than 403: a 403 would confirm the workspace exists.
        raise api_error(404, "not_found", "Workspace not found")

    return await _process_execution(scope, payload, request)


@bolna_router.get(
    "/voice/bolna/lookup",
    summary="Who is calling: the agent's variables for an inbound caller (docs/16)",
)
async def bolna_caller_lookup(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    contact_number: Annotated[str, Query(min_length=3, max_length=32)],
) -> dict[str, Any]:
    """Bolna's caller identification (`ingest_source_config`, Internal API).

    When a lead rings one of the workspace's numbers, Bolna asks here before
    the agent speaks, and merges the answer into the call's variables. The
    answer is exactly what an outbound call to that lead would carry — built by
    the same preview the lead panel uses — marked `crm_call_direction:
    inbound`, so the agent greets a returning lead by name and with their
    history instead of as a stranger.

    Authenticated by a CRM API key as a Bearer token, which is how Bolna's
    lookup sends it. The key's permission template decides which fields reach
    the agent, as on every machine path. An unknown or unreadable number is not
    an error: the caller simply gets no personal details.
    """
    header = request.headers.get("authorization", "")
    presented = header[7:].strip() if header.lower().startswith("bearer ") else None
    scope = await resolve_api_key(request, session, presented)
    leads = await _api_key_lead_service(scope)
    context = VoiceContextService(
        scope.session,
        workspace=scope.workspace,
        leads=leads,
        visible_membership_ids=frozenset(),
        sees_all=True,
        actor_id=None,
    )
    try:
        lead = await context.find_lead_by_phone(contact_number)
    except HTTPException:
        return {"crm_call_direction": "inbound"}
    service = VoiceCallService(
        scope.session,
        workspace=scope.workspace,
        leads=leads,
        context=context,
        client=bolna_client(request),
        config=bolna_config(request),
        actor_id=None,
    )
    preview = await service.preview(lead)
    return {**preview.user_data, "crm_call_direction": "inbound"}


async def _process_execution(
    scope: ApiKeyScope, payload: VoiceExecutionWebhook, request: Request
) -> VoiceExecutionResult:
    """One implementation, whichever way the key arrived.

    Both webhook routes land here, so the header route and the URL route cannot
    drift into behaving differently — which is the failure mode that turns a
    second entry point into a second, weaker security boundary.
    """
    leads = await _api_key_lead_service(scope)
    context = VoiceContextService(
        scope.session,
        workspace=scope.workspace,
        leads=leads,
        visible_membership_ids=frozenset(),
        sees_all=True,
        actor_id=None,
    )
    settings = request.app.state.settings
    service = VoiceCallService(
        scope.session,
        workspace=scope.workspace,
        leads=leads,
        context=context,
        client=bolna_client(request),
        config=bolna_config(request),
        actor_id=None,
        match_by_phone=settings.bolna_match_by_phone,
        create_missing_leads=settings.bolna_create_missing_leads,
        summarizer=call_summarizer(request),
    )
    outcome = await service.handle_execution(payload)
    return VoiceExecutionResult(
        status=outcome.status,
        execution_id=outcome.execution_id,
        lead_id=outcome.lead_id,
        written=outcome.written,
        call_count=outcome.call_count,
        last_call_summary=outcome.last_call_summary,
        # Additive — a workspace with no mappings sees three empty lists.
        extraction_written=list(outcome.extraction.written),
        extraction_noted=list(outcome.extraction.noted),
        extraction_unmapped=list(outcome.extraction.unmapped),
        call_summary=outcome.call_summary,
        summary_source=outcome.summary_source,
        call_log_id=outcome.call_log_id,
        call_id=outcome.call_id,
    )


def _client_ip(request: Request) -> str:
    """The peer address, honouring one hop of `X-Forwarded-For`.

    Behind ngrok or any reverse proxy the socket peer is the proxy, so the
    forwarded header is the only thing that names the real sender. That header
    is also trivially spoofable by whoever can reach the socket, which is why
    the allowlist below is defence in depth and never the only check.
    """
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else ""


@bolna_router.post(
    "/voice/bolna/{webhook_key}",
    response_model=VoiceExecutionResult,
    summary="Bolna call-completion webhook (key in the URL, idempotent)",
)
async def receive_bolna_webhook(
    payload: VoiceExecutionWebhook,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    webhook_key: Annotated[str, Path(min_length=8, max_length=200)],
) -> VoiceExecutionResult:
    """The endpoint a real Bolna agent posts to.

    **Why the key is in the URL.** Bolna's agent configuration accepts a bare
    `webhook_url` and nothing else — no custom headers, no signing secret
    (`.claude/skills/setup-webhook/SKILL.md`). So the header-authenticated route
    below cannot ever be called by Bolna: every real delivery would 401. A
    secret path segment is the only credential the vendor is capable of
    presenting.

    **What that costs, stated plainly.** A URL secret is weaker than a header or
    an HMAC signature: it can be captured by proxy access logs, browser history,
    or a `Referer`. It is mitigated, not eliminated, by four things — the key is
    an ordinary CRM API key, so it is stored Argon2-hashed, carries a narrow
    permission template, is revocable in one click from Settings → Integrations,
    and can be paired with `BOLNA_WEBHOOK_ALLOWED_IPS`. Use a key created *only*
    for this, never a shared one, and always over HTTPS.

    Everything downstream is identical to the header route, including the
    execution-id idempotency gate.
    """
    allowed = list(request.app.state.settings.bolna_webhook_allowed_ips)
    if allowed and _client_ip(request) not in allowed:
        # 404, not 403: an unexpected source learns nothing about whether the
        # path segment it tried is a real key.
        raise api_error(404, "not_found", "Not found")

    scope = await resolve_api_key(request, session, webhook_key)
    return await _process_execution(scope, payload, request)


# --- scheduled AI calls (docs/22) --------------------------------------------


def _scheduled_service(request: Request, scope: WorkspaceScope) -> ScheduledCallService:
    return ScheduledCallService(
        scope.session,
        workspace=scope.workspace,
        actor_id=scope.membership_id,
        hours=parse_calling_hours(request.app.state.settings.voice_calling_hours),
    )


def _scheduled_read(row: VoiceScheduledCall, lead: Lead) -> ScheduledCallRead:
    name = (lead.values or {}).get("name")
    return ScheduledCallRead(
        id=row.id,
        lead_id=row.lead_id,
        lead_name=str(name) if name else lead.identity_value,
        due_at=row.due_at,
        status=row.status,
        source=row.source,
        purpose=row.purpose,
        reason=row.reason,
        call_id=row.call_id,
        attempts=row.attempts,
        last_error=row.last_error,
        created_at=row.created_at,
    )


@router.get(
    "/voice/scheduled-calls",
    response_model=Page[ScheduledCallRead],
    summary="AI calls waiting to be placed (or one lead's, any status)",
)
async def list_scheduled_calls(
    request: Request,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    leads: Annotated[LeadService, Depends(_lead_service)],
    params: Annotated[PageParams, Depends(page_params)],
    lead_id: Annotated[uuid.UUID | None, Query()] = None,
    upcoming_only: Annotated[bool, Query()] = True,
) -> Page[ScheduledCallRead]:
    _require(scope, "view_call_history")
    if lead_id is not None:
        await leads.get_lead(lead_id)  # 404 for a lead this caller cannot see
    rows, total = await _scheduled_service(request, scope).list_calls(
        lead_id=lead_id,
        statuses=("PENDING", "PLACING") if upcoming_only else None,
        limit=params.limit,
        offset=params.offset,
    )
    visible = []
    for row, lead in rows:
        if (
            lead_id is None
            and not scope.sees_all_members
            and lead.assignee_id not in (scope.visible_membership_ids)
        ):
            continue
        visible.append(_scheduled_read(row, lead))
    return Page(items=visible, total=total, limit=params.limit, offset=params.offset)


@router.post(
    "/voice/scheduled-calls",
    response_model=ScheduledCallRead,
    status_code=201,
    summary="Schedule an AI call for later",
)
async def create_scheduled_call(
    payload: ScheduledCallCreate,
    request: Request,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    leads: Annotated[LeadService, Depends(_lead_service)],
) -> ScheduledCallRead:
    _require(scope, "log_calls")
    lead = await leads.get_lead(payload.lead_id)
    if payload.due_at.tzinfo is None:
        raise api_error(422, "naive_time", "Send the time with its timezone")
    row = await _scheduled_service(request, scope).schedule(
        lead, due_at=payload.due_at, source="MANUAL", reason=payload.reason
    )
    await scope.session.commit()
    await scope.session.refresh(row)
    await scope.session.refresh(lead)
    return _scheduled_read(row, lead)


@router.post(
    "/voice/scheduled-calls/bulk",
    response_model=BulkCallResult,
    status_code=201,
    summary="Call the selected leads with AI now — a few at a time, the rest queued",
)
async def bulk_ai_call(
    payload: BulkCallCreate,
    request: Request,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    leads: Annotated[LeadService, Depends(_lead_service)],
) -> BulkCallResult:
    """Queue the leads for the worker, which keeps `voice_max_parallel_calls`
    going and starts the next as each one ends (docs/23).

    Nothing is dialled from this request: a bulk call of 300 leads placed
    inline would hold the request open for minutes and pile every call onto
    Bolna at once.
    """
    _require(scope, "log_calls")
    if len(payload.lead_ids) > MAX_BULK_LEADS:  # pragma: no cover - the schema caps it
        raise api_error(422, "bulk_limit_exceeded", f"At most {MAX_BULK_LEADS} leads at once")
    found = await leads.visible_leads(payload.lead_ids)
    result = await _scheduled_service(request, scope).queue_bulk(found, now=dt.datetime.now(dt.UTC))
    await scope.session.commit()
    return BulkCallResult(
        queued=result.queued,
        already_waiting=result.already_waiting,
        never_call=result.never_call,
        not_found=len(set(payload.lead_ids)) - len(found),
        starts_at=result.starts_at,
        at_once=request.app.state.settings.voice_max_parallel_calls,
    )


@router.get(
    "/voice/scheduled-calls/bulk",
    response_model=BulkCallStatus,
    summary="How far the bulk AI call has got",
)
async def bulk_ai_call_status(
    request: Request,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
) -> BulkCallStatus:
    _require(scope, "log_calls")
    waiting = select(VoiceScheduledCall.id).where(
        VoiceScheduledCall.workspace_id == scope.workspace.id,
        VoiceScheduledCall.source == "BULK",
        VoiceScheduledCall.status == "PENDING",
    )
    clause = lead_visibility_clause(
        sees_all=scope.sees_all_members, visible=scope.visible_membership_ids
    )
    if clause is not None:
        waiting = waiting.join(Lead, Lead.id == VoiceScheduledCall.lead_id).where(clause)
    count = await scope.session.execute(select(func.count()).select_from(waiting.subquery()))
    return BulkCallStatus(
        waiting=int(count.scalar_one()),
        on_calls=await calls_in_progress(scope.session, dt.datetime.now(dt.UTC)),
        at_once=request.app.state.settings.voice_max_parallel_calls,
    )


@router.post(
    "/voice/scheduled-calls/bulk/stop",
    response_model=BulkCallStopped,
    summary="Stop the bulk AI calls still waiting their turn",
)
async def stop_bulk_ai_call(
    payload: BulkCallStop,
    request: Request,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    leads: Annotated[LeadService, Depends(_lead_service)],
) -> BulkCallStopped:
    """Calls already going finish; only the waiting ones are cancelled."""
    _require(scope, "log_calls")
    lead_ids = payload.lead_ids
    if not scope.sees_all_members:
        # Only the leads this caller can see — someone else's queue is theirs.
        if lead_ids is None:
            rows = await scope.session.execute(
                select(VoiceScheduledCall.lead_id).where(
                    VoiceScheduledCall.workspace_id == scope.workspace.id,
                    VoiceScheduledCall.source == "BULK",
                    VoiceScheduledCall.status == "PENDING",
                )
            )
            lead_ids = list(rows.scalars())
        lead_ids = [lead.id for lead in await leads.visible_leads(lead_ids)]
    user = await scope.session.raw.get(User, scope.membership.user_id)
    who = user.full_name if user else "a team member"
    cancelled = await _scheduled_service(request, scope).cancel_bulk(
        lead_ids=lead_ids, why=f"stopped by {who}"
    )
    await scope.session.commit()
    return BulkCallStopped(cancelled=cancelled)


@router.delete(
    "/voice/scheduled-calls/{scheduled_id}",
    response_model=ScheduledCallRead,
    summary="Cancel a scheduled AI call",
)
async def cancel_scheduled_call(
    scheduled_id: uuid.UUID,
    request: Request,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    leads: Annotated[LeadService, Depends(_lead_service)],
) -> ScheduledCallRead:
    _require(scope, "log_calls")
    service = _scheduled_service(request, scope)
    row = await service.get(scheduled_id)
    lead = await leads.get_lead(row.lead_id)  # 404 for a lead this caller cannot see
    user = await scope.session.raw.get(User, scope.membership.user_id)
    who = user.full_name if user else "a team member"
    row = await service.cancel(scheduled_id, why=f"cancelled by {who}")
    await scope.session.commit()
    await scope.session.refresh(row)
    await scope.session.refresh(lead)
    return _scheduled_read(row, lead)


@router.get(
    "/settings/voice-auto-callback",
    response_model=AutoCallbackSetting,
    summary="Whether callbacks a lead asks for are booked automatically",
)
async def get_auto_callback(
    scope: Annotated[WorkspaceScope, Depends(require_workspace_admin)],
) -> AutoCallbackSetting:
    enabled, key = read_auto_callback(scope.workspace.settings)
    raw = (scope.workspace.settings or {}).get("voice_auto_callback") or {}
    return AutoCallbackSetting(enabled=enabled, field_key=key or raw.get("field_key"))


@router.put(
    "/settings/voice-auto-callback",
    response_model=AutoCallbackSetting,
    summary="Switch automatic callbacks on or off, and say which field holds the time",
)
async def put_auto_callback(
    payload: AutoCallbackSetting,
    scope: Annotated[WorkspaceScope, Depends(require_workspace_admin)],
) -> AutoCallbackSetting:
    if payload.enabled and not payload.field_key:
        raise api_error(422, "field_required", "Choose the field that holds the callback time")
    if payload.field_key:
        exists = (
            await scope.session.execute(
                scope.session.select(LeadField).where(LeadField.key == payload.field_key)
            )
        ).scalar_one_or_none()
        if exists is None:
            raise api_error(422, "unknown_field", f"No field called {payload.field_key!r}")
    settings = write_auto_callback(
        scope.workspace.settings, enabled=payload.enabled, field_key=payload.field_key
    )
    scope.workspace.settings = settings
    await scope.session.commit()
    return AutoCallbackSetting(enabled=payload.enabled, field_key=payload.field_key)


@router.get(
    "/settings/voice-auto-call",
    response_model=AutoCallSetting,
    summary="Whether new leads are called automatically, and how retries are set",
)
async def get_auto_call(
    scope: Annotated[WorkspaceScope, Depends(require_workspace_admin)],
) -> AutoCallSetting:
    retry, minutes, attempts = read_retry_unanswered(scope.workspace.settings)
    waiting = (
        await scope.session.execute(
            select(func.count())
            .select_from(VoiceScheduledCall)
            .where(
                VoiceScheduledCall.workspace_id == scope.session.workspace_id,
                VoiceScheduledCall.status == "PENDING",
            )
        )
    ).scalar() or 0
    return AutoCallSetting(
        enabled=read_auto_call(scope.workspace.settings),
        retry_unanswered=retry,
        retry_after_minutes=minutes,
        retry_max_attempts=attempts,
        waiting=int(waiting),
    )


@router.put(
    "/settings/voice-auto-call",
    response_model=AutoCallSetting,
    summary="Switch automatic calling of new leads on or off",
)
async def put_auto_call(
    payload: AutoCallSetting,
    scope: Annotated[WorkspaceScope, Depends(require_workspace_admin)],
) -> AutoCallSetting:
    """Switching this on does not dial anything here.

    The worker queues the waiting leads on its next pass and places them at
    the account's concurrency limit, so the request returns at once however
    many leads are sitting in the initial stage.

    Switching it **off** empties the queue it filled. A row this setting
    queued but never dialled is deleted rather than cancelled, because
    `enqueue_auto_calls` skips a lead that has any scheduled call against it in
    any state — so a cancelled row would leave the lead permanently unreachable
    by the very switch that queued it. Deleting restores the lead to exactly
    what it was, and switching back on queues it afresh.

    Only this setting's own work is dropped: a callback the lead asked for, a
    workflow's call, the evening sweep and anything a person booked by hand are
    nobody else's to cancel. A call already being placed is left alone too —
    the phone may already be ringing, and nothing here can unring it.
    """
    was_on = read_auto_call(scope.workspace.settings)
    settings = write_auto_call(scope.workspace.settings, enabled=payload.enabled)
    settings = write_retry_unanswered(
        settings,
        enabled=payload.retry_unanswered,
        after_minutes=payload.retry_after_minutes,
        max_attempts=payload.retry_max_attempts,
    )
    scope.workspace.settings = settings
    if was_on and not payload.enabled:
        await scope.session.execute(
            delete(VoiceScheduledCall).where(
                VoiceScheduledCall.workspace_id == scope.session.workspace_id,
                VoiceScheduledCall.status == "PENDING",
                VoiceScheduledCall.source.in_(("AUTO", "RETRY")),
            )
        )
    await scope.session.commit()
    return await get_auto_call(scope)


@router.get(
    "/settings/voice-confirm-sweep",
    response_model=ConfirmSweepSetting,
    summary="The day's last pass over the leads who said they would come back",
)
async def get_confirm_sweep(
    scope: Annotated[WorkspaceScope, Depends(require_workspace_admin)],
) -> ConfirmSweepSetting:
    enabled, stage_id, minutes = read_confirm_sweep(scope.workspace.settings)
    waiting = 0
    if stage_id is not None:
        waiting = int(
            (
                await scope.session.execute(
                    select(func.count())
                    .select_from(Lead)
                    .where(
                        Lead.workspace_id == scope.session.workspace_id,
                        Lead.stage_id == stage_id,
                        Lead.deleted_at.is_(None),
                    )
                )
            ).scalar()
            or 0
        )
    return ConfirmSweepSetting(
        enabled=enabled,
        stage_id=stage_id,
        minutes_before_end=minutes,
        waiting=waiting,
    )


@router.put(
    "/settings/voice-confirm-sweep",
    response_model=ConfirmSweepSetting,
    summary="Switch the end-of-day confirmation pass on or off",
)
async def put_confirm_sweep(
    payload: ConfirmSweepSetting,
    scope: Annotated[WorkspaceScope, Depends(require_workspace_admin)],
) -> ConfirmSweepSetting:
    """The stage must be one of this workspace's own, and it must exist.

    A stage id from another workspace, or one that has been deleted, would
    leave the pass silently queueing nothing — which looks exactly like a
    quiet evening and would be found out weeks later.
    """
    if payload.enabled and payload.stage_id is None:
        raise api_error(422, "stage_required", "Choose the stage the pass should ring")
    if payload.stage_id is not None:
        stage = (
            await scope.session.execute(
                scope.session.select(Stage).where(Stage.id == payload.stage_id)
            )
        ).scalar_one_or_none()
        if stage is None:
            raise api_error(422, "unknown_stage", "That stage is not in this workspace")
    scope.workspace.settings = write_confirm_sweep(
        scope.workspace.settings,
        enabled=payload.enabled,
        stage_id=payload.stage_id,
        minutes_before_end=payload.minutes_before_end,
    )
    await scope.session.commit()
    return await get_confirm_sweep(scope)
