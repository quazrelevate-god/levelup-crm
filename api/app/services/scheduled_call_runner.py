"""The worker's half of scheduled calls and paused workflows (docs/22).

`place_due_calls` dials what is due, keeping **at most
`voice_max_parallel_calls` going at once** (10 by default) — the rest wait for
the next pass, so a bulk AI call of 300 leads runs ten at a time instead of
piling 300 calls onto Bolna at once (docs/23). The limit is across every
company together, because they all share one Bolna account and its
concurrency limit. Every call goes through
`VoiceCallService.trigger`, the exact path of the AI Call button: calling hours,
the wallet and the never-AI-call rule all apply, and their refusals are handled:

| Refusal | What happens |
|---|---|
| outside calling hours | waits for the next window |
| never-AI-call rule, no phone | SKIPPED, with the reason on the lead's timeline |
| wallet empty, Bolna unreachable | tried again later; FAILED after 5 tries |

`resume_waiting_runs` carries on every workflow whose Wait has run out, and
sends the WhatsApp messages and API calls workflows queued for the worker.

Both take a session factory and build each company's services themselves, so
one company's failure never stops another's.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Callable
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import HTTPException
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.integrations.bolna import BolnaClient, HttpxBolnaClient, bolna_settings_from
from app.models import Lead, VoiceCallExecution, VoiceScheduledCall, Workspace
from app.models.automation import WorkflowRun
from app.models.enums import ChangesetSource, StageKind, VoiceCallPurpose, VoiceCallStatus
from app.models.pipeline import Stage
from app.services.actions import ActionWriter
from app.services.program_context import ProgramContextService
from app.services.scheduled_calls import BATCH_SOURCES, clamp_to_hours
from app.services.system_filters import system_lead_service
from app.services.voice_calls import VoiceCallService
from app.services.voice_context import VoiceContextService
from app.services.voice_hours import parse_calling_hours
from app.services.voice_settings import (
    read_auto_call,
    read_confirm_sweep,
    read_ignore_calling_hours,
)
from app.services.workflows import WorkflowEngine
from app.tenancy.session import ScopedSession

__all__ = [
    "MAX_ATTEMPTS",
    "Placement",
    "calls_in_progress",
    "enqueue_auto_calls",
    "enqueue_confirmation_sweep",
    "place_due_calls",
    "resume_waiting_runs",
]

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
#: A call this young and not finished is still going (or about to).
_IN_PROGRESS = dt.timedelta(minutes=20)
_RETRY_AFTER = dt.timedelta(minutes=30)
#: A number Bolna refused is tried again soon, not in half an hour. The long
#: wait is for an account-level problem — an empty wallet, Bolna down — which
#: will still be true in a minute. A refusal of one number usually will not.
_RETRY_NUMBER_AFTER = dt.timedelta(minutes=2)


class Placement(NamedTuple):
    """What `_place_one` did, and whether the rest of the queue may continue.

    `fatal` is the whole point. A refusal that is about the *company* — outside
    calling hours, an empty wallet, Bolna unreachable — will refuse the next
    lead for the same reason, so the pass stops. A refusal that is about *this
    number* says nothing about the next one, so the queue carries on.

    Collapsing the two was a real defect: a batch of thirty calls with ten
    running at once would stop dead the moment Bolna refused a single number,
    because `place_due_calls` broke out of the loop on anything that was not
    PLACED or SKIPPED. The twenty-nine good numbers behind it waited for the
    next minute's pass — and if the refusal repeated, the queue crawled at one
    attempt a minute instead of running ten at a time.
    """

    status: str
    fatal: bool


def _refusal_is_about_this_number(status_code: int | None) -> bool:
    """Whether Bolna refused this request rather than the account.

    A 4xx is Bolna rejecting what was sent — an unreachable or malformed
    number, a recipient it will not dial. The next lead is a different request
    and deserves its turn.

    Everything else stops the pass. `None` means the client never got an
    answer, so Bolna is unreachable and the next call would not fare better.
    429 is rate limiting or the account's own concurrency ceiling: the queue is
    already at the limit and hammering it is exactly wrong. 5xx is Bolna
    failing on its side.
    """
    return status_code is not None and 400 <= status_code < 500 and status_code != 429


def _detail(exc: HTTPException) -> tuple[str, str]:
    detail: Any = exc.detail
    if isinstance(detail, dict):
        return str(detail.get("code") or ""), str(detail.get("message") or "")
    return "", str(detail)


async def calls_in_progress(session: ScopedSession, now: dt.datetime) -> int:
    """How many of this company's AI calls are still going."""
    count = await session.execute(
        select(func.count())
        .select_from(VoiceCallExecution)
        .where(
            VoiceCallExecution.workspace_id == session.workspace_id,
            VoiceCallExecution.status.in_((VoiceCallStatus.QUEUED, VoiceCallStatus.DISPATCHED)),
            VoiceCallExecution.completed_at.is_(None),
            VoiceCallExecution.created_at >= now - _IN_PROGRESS,
        )
    )
    return int(count.scalar_one())


async def _reload[T](raw: AsyncSession, model: type[T], row_id: uuid.UUID) -> T:
    """A fresh copy of a row after a commit or rollback expired it."""
    found = await raw.get(model, row_id, populate_existing=True)
    assert found is not None
    return found


async def _note(session: ScopedSession, lead: Lead, body: str) -> None:
    writer = ActionWriter(session, actor_id=None)
    await writer.open_changeset(
        source=ChangesetSource.AUTOMATION,
        summary=f"Scheduled AI call for {lead.identity_value}"[:200],
    )
    writer.record_note(lead, body=body)
    await session.flush()


async def _place_one(
    raw: AsyncSession,
    workspace: Workspace,
    row: VoiceScheduledCall,
    *,
    settings: Settings,
    client: BolnaClient | None,
    now: dt.datetime,
) -> Placement:
    session = ScopedSession(raw, workspace.id)
    # `None` is the value that already means "no restriction", so an exempt
    # company takes the same path as a deployment with no window configured
    # rather than a second branch around the check.
    hours = (
        None
        if read_ignore_calling_hours(workspace.settings)
        else parse_calling_hours(settings.voice_calling_hours)
    )
    lead = await session.get(Lead, row.lead_id)
    if lead is None or lead.deleted_at is not None:
        row.status, row.last_error = "SKIPPED", "The lead no longer exists"
        return Placement(row.status, fatal=False)

    leads = await system_lead_service(session, workspace)
    context = VoiceContextService(
        session,
        workspace=workspace,
        leads=leads,
        visible_membership_ids=frozenset(),
        sees_all=True,
        actor_id=None,
    )
    service = VoiceCallService(
        session,
        workspace=workspace,
        leads=leads,
        context=context,
        client=client,
        config=bolna_settings_from(settings),
        actor_id=None,
        program_context=ProgramContextService(settings.kb_base_url),
        calling_hours=hours,
    )
    row.status = "PLACING"
    row.attempts += 1
    # Kept as plain values: a rollback or commit expires the rows, and an async
    # session cannot lazy-load them back.
    row_id, lead_id, attempts = row.id, lead.id, row.attempts
    await raw.commit()

    purpose = VoiceCallPurpose(row.purpose) if row.purpose else None
    try:
        outcome = await service.trigger(lead, purpose=purpose)
    except HTTPException as exc:
        await raw.rollback()
        row = await _reload(raw, VoiceScheduledCall, row_id)
        lead = await _reload(raw, Lead, lead_id)
        code, message = _detail(exc)
        # Only the two lead-specific refusals let the queue carry on. The
        # rest are about the company and would refuse the next lead too.
        fatal = True
        if code == "outside_calling_hours":
            row.status = "PENDING"
            row.due_at = clamp_to_hours(
                now + dt.timedelta(minutes=1), timezone=workspace.timezone, hours=hours
            )
            row.last_error = message
        elif code in {"lead_excluded_from_ai_calls", "lead_has_no_phone"}:
            row.status, row.last_error = "SKIPPED", message
            await _note(session, lead, f"📅 Scheduled AI call not placed — {message}")
            fatal = False
        elif row.attempts >= MAX_ATTEMPTS:
            row.status, row.last_error = "FAILED", message
            await _note(
                session, lead, f"📅 Scheduled AI call failed after {row.attempts} tries — {message}"
            )
        else:
            row.status, row.last_error = "PENDING", message
            row.due_at = now + _RETRY_AFTER
        await raw.commit()
        return Placement(row.status, fatal=fatal)

    call_id = outcome.execution.id
    error = outcome.error
    row = await _reload(raw, VoiceScheduledCall, row_id)
    row.call_id = call_id
    row.placed_at = now
    fatal = False
    if error:
        # Bolna took the request and refused it. Whether that refusal was
        # about this number or about the account decides both how soon it is
        # tried again and whether the rest of the queue gets its turn now.
        about_this_number = _refusal_is_about_this_number(outcome.status_code)
        row.status = "PENDING" if attempts < MAX_ATTEMPTS else "FAILED"
        row.last_error = error
        row.due_at = now + (_RETRY_NUMBER_AFTER if about_this_number else _RETRY_AFTER)
        fatal = not about_this_number
    else:
        row.status, row.last_error = "PLACED", None
    await raw.commit()
    return Placement(row.status, fatal=fatal)


async def _account_calls_in_progress(raw: AsyncSession, now: dt.datetime) -> int:
    """AI calls still going across every company: they share one Bolna account."""
    count = await raw.execute(
        select(func.count())
        .select_from(VoiceCallExecution)
        .where(
            VoiceCallExecution.status.in_((VoiceCallStatus.QUEUED, VoiceCallStatus.DISPATCHED)),
            VoiceCallExecution.completed_at.is_(None),
            VoiceCallExecution.created_at >= now - _IN_PROGRESS,
        )
    )
    return int(count.scalar_one())


async def enqueue_auto_calls(
    factory: async_sessionmaker[Any],
    *,
    clock: Callable[[], dt.datetime] | None = None,
    at_most: int = 500,
) -> dict[str, int]:
    """Queue the new leads of every company that has asked for it (docs/30).

    A lead qualifies when it sits in that company's **initial** stage and has
    never had an AI call scheduled — in any state, for any reason. That second
    half is what keeps this idempotent: a lead with no phone, or one the
    never-AI-call rule covers, is queued once, refused once by
    `VoiceCallService.trigger` with the reason on its timeline, and never
    considered again. Without it the pass would re-queue that lead every
    minute for as long as it sat in New.

    It is also why a lead already waiting for a callback is left alone, and why
    a lead that has been called before and has somehow returned to the initial
    stage is not called a second time. Queuing is deliberately once-only; the
    bulk button is there for anything a person wants to call again.

    Nothing is placed here. These are `PENDING` rows due now, and
    `place_due_calls` dials them at the account's concurrency limit like any
    other queued call — so switching this on cannot flood Bolna.
    """
    now = (clock or (lambda: dt.datetime.now(dt.UTC)))()
    totals = {"queued": 0, "companies": 0}

    async with factory() as raw:
        companies = list(
            (await raw.execute(select(Workspace).where(Workspace.is_active.is_(True))))
            .scalars()
            .all()
        )
    wanted = [c.id for c in companies if read_auto_call(c.settings)]

    for workspace_id in wanted:
        async with factory() as raw:
            initial = (
                await raw.execute(
                    select(Stage.id).where(
                        Stage.workspace_id == workspace_id,
                        Stage.kind == StageKind.INITIAL,
                        Stage.is_archived.is_(False),
                    )
                )
            ).scalar_one_or_none()
            if initial is None:
                continue
            already = select(VoiceScheduledCall.id).where(
                VoiceScheduledCall.lead_id == Lead.id,
                VoiceScheduledCall.workspace_id == workspace_id,
            )
            leads = list(
                (
                    await raw.execute(
                        select(Lead)
                        .where(
                            Lead.workspace_id == workspace_id,
                            Lead.stage_id == initial,
                            Lead.deleted_at.is_(None),
                            ~already.exists(),
                        )
                        .order_by(Lead.created_at)
                        .limit(at_most)
                    )
                )
                .scalars()
                .all()
            )
            if not leads:
                continue
            for lead in leads:
                raw.add(
                    VoiceScheduledCall(
                        workspace_id=workspace_id,
                        lead_id=lead.id,
                        due_at=now,
                        status="PENDING",
                        source="AUTO",
                        reason="A new lead, queued by the automatic calling setting",
                    )
                )
            await raw.commit()
            totals["queued"] += len(leads)
            totals["companies"] += 1
            logger.info("voice.auto_call queued %s new leads for %s", len(leads), workspace_id)
    return totals


async def enqueue_confirmation_sweep(
    factory: async_sessionmaker[Any],
    *,
    settings: Settings,
    clock: Callable[[], dt.datetime] | None = None,
    at_most: int = 500,
) -> dict[str, int]:
    """Ring the leads who said they would come back to you, before the day ends.

    A lead who answered "let me ask my parents" is parked in a stage the
    workspace nominates and rung again a few hours later. Some of those calls
    go unanswered too, and the day runs out. This is the last pass: a while
    before calling hours close, every lead still sitting in that stage is
    queued once more, so nobody is left overnight on a promise nobody chased.

    **Once per lead per local day.** The tick runs every minute and the window
    is hours wide, so the guard is a `SWEEP` row for that lead since local
    midnight — not a marker on the workspace, which would make one lead added
    at five o'clock wait until tomorrow. A lead already waiting for any call
    is left alone; it is about to be rung anyway.

    With no calling hours configured there is no end to count back from, and
    the pass stays quiet rather than inventing one.
    """
    now = (clock or (lambda: dt.datetime.now(dt.UTC)))()
    totals = {"queued": 0, "companies": 0}
    window = parse_calling_hours(settings.voice_calling_hours)
    if window is None:
        return totals

    async with factory() as raw:
        companies = list(
            (await raw.execute(select(Workspace).where(Workspace.is_active.is_(True))))
            .scalars()
            .all()
        )

    for company in companies:
        enabled, stage_id, minutes = read_confirm_sweep(company.settings)
        if not enabled or stage_id is None:
            continue
        try:
            local = now.astimezone(ZoneInfo(company.timezone))
        except ZoneInfoNotFoundError:  # pragma: no cover - a bad tz is the admin's to fix
            logger.warning("voice.sweep unknown timezone %r", company.timezone)
            continue
        closes = local.replace(
            hour=window[1].hour, minute=window[1].minute, second=0, microsecond=0
        )
        if not closes - dt.timedelta(minutes=minutes) <= local < closes:
            continue
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(dt.UTC)

        async with factory() as raw:
            swept = select(VoiceScheduledCall.id).where(
                VoiceScheduledCall.lead_id == Lead.id,
                VoiceScheduledCall.workspace_id == company.id,
                VoiceScheduledCall.source == "SWEEP",
                VoiceScheduledCall.created_at >= midnight,
            )
            waiting = select(VoiceScheduledCall.id).where(
                VoiceScheduledCall.lead_id == Lead.id,
                VoiceScheduledCall.workspace_id == company.id,
                VoiceScheduledCall.status == "PENDING",
            )
            leads = list(
                (
                    await raw.execute(
                        select(Lead)
                        .where(
                            Lead.workspace_id == company.id,
                            Lead.stage_id == stage_id,
                            Lead.deleted_at.is_(None),
                            ~swept.exists(),
                            ~waiting.exists(),
                        )
                        .order_by(Lead.created_at)
                        .limit(at_most)
                    )
                )
                .scalars()
                .all()
            )
            if not leads:
                continue
            for lead in leads:
                raw.add(
                    VoiceScheduledCall(
                        workspace_id=company.id,
                        lead_id=lead.id,
                        due_at=now,
                        status="PENDING",
                        source="SWEEP",
                        purpose=VoiceCallPurpose.FOLLOWUP.value,
                        reason="Still to confirm, and calling hours close soon",
                    )
                )
            await raw.commit()
            totals["queued"] += len(leads)
            totals["companies"] += 1
            logger.info("voice.sweep queued %s leads for %s", len(leads), company.id)
    return totals


async def place_due_calls(
    factory: async_sessionmaker[Any],
    *,
    settings: Settings,
    client: BolnaClient | None = None,
    clock: Callable[[], dt.datetime] | None = None,
) -> dict[str, int]:
    """Place what is due, up to the free call slots on the Bolna account.

    Appointments before batch work, each oldest first (`BATCH_SOURCES`). A
    retry, a callback the lead asked for, a workflow's follow-up and a call
    somebody just pressed were all promised for a time; the first call to a
    new lead was not. Ordered by due time alone, a batch queued at noon takes
    every slot ahead of the 12:15 retry sitting behind it.

    A refusal that is about the company rather than the lead — outside calling
    hours, an empty wallet, Bolna unreachable — stops that company's pass: the
    next lead would be refused for the same reason.
    """
    now = (clock or (lambda: dt.datetime.now(dt.UTC)))()
    config = bolna_settings_from(settings)
    caller = client or (HttpxBolnaClient(config) if config is not None else None)
    totals = {"placed": 0, "waiting": 0, "skipped": 0, "failed": 0}

    async with factory() as raw:
        due = list(
            (
                await raw.execute(
                    select(VoiceScheduledCall.workspace_id, VoiceScheduledCall.id)
                    .where(VoiceScheduledCall.status == "PENDING", VoiceScheduledCall.due_at <= now)
                    .order_by(
                        case((VoiceScheduledCall.source.in_(sorted(BATCH_SOURCES)), 1), else_=0),
                        VoiceScheduledCall.due_at,
                    )
                )
            ).all()
        )
        free = settings.voice_max_parallel_calls - await _account_calls_in_progress(raw, now)
    by_workspace: dict[uuid.UUID, list[uuid.UUID]] = {}
    for workspace_id, scheduled_id in due:
        by_workspace.setdefault(workspace_id, []).append(scheduled_id)

    for workspace_id, scheduled_ids in by_workspace.items():
        async with factory() as raw:
            company = await raw.get(Workspace, workspace_id)
            if company is None or not company.is_active:
                continue
        for scheduled_id in scheduled_ids:
            if free <= 0:
                totals["waiting"] += 1
                break
            async with factory() as raw:
                try:
                    # Loaded in the session that places the call: the services
                    # below write through it (wallet, number rotation).
                    workspace = await raw.get(Workspace, workspace_id)
                    assert workspace is not None
                    row = (
                        await raw.execute(
                            select(VoiceScheduledCall)
                            .where(VoiceScheduledCall.id == scheduled_id)
                            .with_for_update(skip_locked=True)
                        )
                    ).scalar_one_or_none()
                    if row is None or row.status != "PENDING":
                        continue
                    placement = await _place_one(
                        raw, workspace, row, settings=settings, client=caller, now=now
                    )
                except Exception:
                    await raw.rollback()
                    logger.exception(
                        "scheduled_call.failed", extra={"workspace": str(workspace_id)}
                    )
                    totals["failed"] += 1
                    break
            key = {"PLACED": "placed", "SKIPPED": "skipped", "FAILED": "failed"}.get(
                placement.status, "waiting"
            )
            totals[key] += 1
            if placement.status == "PLACED":
                free -= 1
            elif placement.fatal:
                # About the company, not this lead: the next one would be
                # refused for the same reason, so stop and come back.
                break
    return totals


async def resume_waiting_runs(
    factory: async_sessionmaker[Any],
    *,
    http: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], dt.datetime] | None = None,
    limit: int = 50,
) -> dict[str, int]:
    """Carry on every paused workflow whose moment has come."""
    now = (clock or (lambda: dt.datetime.now(dt.UTC)))()
    totals = {"resumed": 0, "failed": 0}
    async with factory() as raw:
        due = list(
            (
                await raw.execute(
                    select(WorkflowRun.workspace_id, WorkflowRun.id)
                    .where(WorkflowRun.status == "WAITING", WorkflowRun.resume_at <= now)
                    .order_by(WorkflowRun.resume_at)
                    .limit(limit)
                )
            ).all()
        )
    for workspace_id, run_id in due:
        async with factory() as raw:
            try:
                workspace = await raw.get(Workspace, workspace_id)
                if workspace is None:
                    continue
                run = (
                    await raw.execute(
                        select(WorkflowRun)
                        .where(WorkflowRun.id == run_id, WorkflowRun.status == "WAITING")
                        .with_for_update(skip_locked=True)
                    )
                ).scalar_one_or_none()
                if run is None:
                    continue
                engine = WorkflowEngine(
                    ScopedSession(raw, workspace_id),
                    workspace=workspace,
                    http=http,
                    clock=lambda: now,
                )
                await engine.resume(run)
                await raw.commit()
                totals["resumed"] += 1
            except Exception:
                await raw.rollback()
                logger.exception("workflow.resume_failed", extra={"run": str(run_id)})
                totals["failed"] += 1
    return totals
