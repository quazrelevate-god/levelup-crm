"""In-app notifications: fan-out at write time, sentence at read time (M11).

Two halves that never meet in the middle.

**Writing** is synchronous and cheap. `prepare` loads the workspace's standing
recipients once per request; `add` is a plain `session.add` per recipient, so
it can be called from `ActionWriter._append`, which is not a coroutine. That
constraint is the reason for the split, and it is the same shape `_publish`
already uses for outbound events: load the fan-out targets when the changeset
opens, spend nothing per action in a workspace that has none.

**Reading** builds the sentence. Nothing rendered is stored, because a stored
string carries the *writer's* field permissions to every later reader — the
writer may hold View on the course field and the reader may not. So the row
keeps ids, and `render` assembles the message from a lead that has already
been through `LeadService.project`. Only fields the reader may view are in
that dict, which makes the projection itself the filter rather than something
this module has to remember to apply.

That is also why `context` never holds a lead field *value*. It holds field
*keys* (which the reader's own projected values then filter) and provider
facts like a failure reason.

**Who gets one.** The lead's assignee, plus every member whose template grants
`leads.admin_access` — the people who already see every lead, so a
notification tells them nothing their lead list would not. The actor is
excluded: nobody needs telling about what they just did themselves.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import func, select, update

from app.models.enums import AvailabilityStatus, NotificationKind
from app.models.lead import Lead
from app.models.notification import Notification
from app.models.workspace import Membership, PermissionTemplate, Workspace
from app.tenancy.session import ScopedSession

__all__ = ["NotificationService", "NotificationWriter", "RenderedNotification"]


@dataclasses.dataclass(frozen=True, slots=True)
class RenderedNotification:
    """One row plus the sentence and link the UI needs."""

    notification: Notification
    message: str
    lead_headline: str | None


class NotificationWriter:
    """The write half. Loaded once, then free to call per action."""

    def __init__(self, session: ScopedSession, *, actor_id: uuid.UUID | None) -> None:
        self._session = session
        self._actor_id = actor_id
        self._standing: frozenset[uuid.UUID] = frozenset()
        self._prepared = False

    async def prepare(self) -> None:
        """Load the memberships that get notified about everything.

        Once per request. A workspace with one admin and a workspace with
        forty both pay for this exactly once, and a workspace whose events
        produce no notifications pays only this.
        """
        if self._prepared:
            return
        rows = await self._session.execute(
            select(Membership.id, PermissionTemplate.capabilities)
            .join(PermissionTemplate, Membership.template_id == PermissionTemplate.id)
            .where(
                Membership.is_active.is_(True),
                Membership.availability != AvailabilityStatus.INACTIVE,
            )
        )
        self._standing = frozenset(
            membership_id
            for membership_id, capabilities in rows.all()
            if _grants_admin_access(capabilities)
        )
        self._prepared = True

    def recipients_for(self, lead: Lead) -> frozenset[uuid.UUID]:
        """Standing recipients plus this lead's assignee, minus the actor."""
        recipients = set(self._standing)
        if lead.assignee_id is not None:
            recipients.add(lead.assignee_id)
        if self._actor_id is not None:
            recipients.discard(self._actor_id)
        return frozenset(recipients)

    def add(
        self,
        *,
        kind: NotificationKind,
        lead: Lead,
        call_id: uuid.UUID | None = None,
        context: dict[str, Any] | None = None,
        recipients: frozenset[uuid.UUID] | None = None,
    ) -> int:
        """Queue one row per recipient. Returns how many were written.

        No flush: these belong to the caller's transaction, which is what makes
        a notification and the mutation that caused it atomic. A rolled-back
        edit must not leave somebody notified about it.
        """
        targets = recipients if recipients is not None else self.recipients_for(lead)
        for recipient_id in targets:
            self._session.add(
                Notification(
                    recipient_id=recipient_id,
                    kind=kind,
                    lead_id=lead.id,
                    call_id=call_id,
                    context=dict(context or {}),
                )
            )
        return len(targets)


def _grants_admin_access(capabilities: Any) -> bool:
    """Whether a template's capability map grants `leads.admin_access`.

    Tolerant of a malformed map: a template nobody can parse grants nothing,
    which keeps a corrupted row from silently widening a fan-out.
    """
    if not isinstance(capabilities, dict):
        return False
    leads = capabilities.get("leads")
    if not isinstance(leads, dict):
        return False
    return leads.get("admin_access") is True


class NotificationService:
    """The read half: one member's bell."""

    def __init__(
        self, session: ScopedSession, workspace: Workspace, *, membership_id: uuid.UUID
    ) -> None:
        self._session = session
        self._workspace = workspace
        self._membership_id = membership_id

    async def unread_count(self) -> int:
        """What the badge shows. Served by the partial index."""
        result = await self._session.execute(
            select(func.count())
            .select_from(Notification)
            .where(
                Notification.recipient_id == self._membership_id,
                Notification.read_at.is_(None),
            )
        )
        return int(result.scalar_one())

    async def recent(self, *, limit: int, offset: int = 0) -> list[Notification]:
        """Newest first. Server-paginated like every other list (rule 9)."""
        result = await self._session.execute(
            select(Notification)
            .where(Notification.recipient_id == self._membership_id)
            .order_by(Notification.created_at.desc(), Notification.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars().all())

    async def total(self) -> int:
        result = await self._session.execute(
            select(func.count())
            .select_from(Notification)
            .where(Notification.recipient_id == self._membership_id)
        )
        return int(result.scalar_one())

    async def mark_read(self, notification_ids: list[uuid.UUID]) -> int:
        """Mark some read. Scoped to this member — you cannot read somebody
        else's bell, and naming their id is a no-op rather than an error."""
        if not notification_ids:
            return 0
        result = await self._session.execute(
            update(Notification)
            .where(
                Notification.id.in_(notification_ids),
                Notification.recipient_id == self._membership_id,
                Notification.read_at.is_(None),
            )
            .values(read_at=dt.datetime.now(dt.UTC))
        )
        return int(result.rowcount or 0)

    async def mark_all_read(self) -> int:
        result = await self._session.execute(
            update(Notification)
            .where(
                Notification.recipient_id == self._membership_id,
                Notification.read_at.is_(None),
            )
            .values(read_at=dt.datetime.now(dt.UTC))
        )
        return int(result.rowcount or 0)


# --- rendering ---------------------------------------------------------------


def render(
    notification: Notification,
    *,
    projected: dict[str, Any] | None,
    stage_labels: Mapping[str, str] | None = None,
) -> RenderedNotification:
    """Build the sentence from what this reader is allowed to see.

    `projected` is `LeadService.project(lead)` — already View-filtered — or
    `None` when the lead has been deleted, or is no longer visible to this
    reader. A notification whose lead it cannot name still says what happened;
    it just stops naming anybody. That is the right degradation: suppressing
    the row entirely would make an unread count that can never be cleared.

    `stage_labels` maps stage id to this workspace's label for it. Optional,
    and an absent or unknown id simply drops that clause: a renamed or archived
    stage must not cost the reader the rest of the sentence.
    """
    headline = _headline(projected)
    who = headline or "a lead"

    if notification.kind is NotificationKind.NEW_LEAD:
        message = f"New lead received — {who}"
        extra = _secondary(projected)
        if extra:
            message = f"{message} ({extra})"
    elif notification.kind is NotificationKind.AI_CALL_COMPLETED:
        # What the call changed, when it changed anything. The stage is named
        # by resolving the id the writer stored against this workspace's own
        # stages, never by a label the writer baked in; the write-backs are a
        # count, for the reason EXTRACTION_MISMATCH gives below.
        changes: list[str] = []
        stage_id = notification.context.get("stage_id")
        label = (stage_labels or {}).get(str(stage_id)) if stage_id else None
        if label:
            changes.append(f"moved to {label}")
        count = notification.context.get("written")
        if isinstance(count, int) and count > 0:
            noun = "detail" if count == 1 else "details"
            changes.append(f"{count} {noun} updated from the call")
        if changes:
            message = f"AI call completed for {who} — {', '.join(changes)}."
        else:
            message = (
                f"AI call completed for {who}. The call summary and any extracted "
                "information are now available."
            )
    elif notification.kind is NotificationKind.AI_CALL_FAILED:
        reason = notification.context.get("reason")
        message = f"AI call failed for {who}."
        if isinstance(reason, str) and reason.strip():
            message = f"{message} {reason.strip()}"
    else:
        # EXTRACTION_MISMATCH. A count, deliberately — no field names.
        #
        # The signal behind this is `ExtractionOutcome.noted`: values the AI
        # produced that the CRM declined to write (low confidence, invalid, no
        # target field). Those are keyed by *disposition name*, not by field
        # key, so they cannot be filtered against this reader's projected
        # values the way a field key could. Naming them would be a new leak
        # surface for no gain: the operator has to open the call to verify
        # anything anyway, and that page already projects per reader.
        # `pending` is the review-mode half (docs/28): values queued for a
        # decision rather than declined. Also a count, for the same reason —
        # and the two are reported separately because only one of them is
        # somebody's job. A declined value is a note on the timeline; a queued
        # one is waiting for a person.
        count = notification.context.get("unapplied")
        pending = notification.context.get("pending")
        parts: list[str] = []
        if isinstance(pending, int) and pending > 0:
            noun = "value is" if pending == 1 else "values are"
            parts.append(f"{pending} extracted {noun} awaiting review")
        if isinstance(count, int) and count > 0:
            noun = "value was" if count == 1 else "values were"
            # "extracted" is repeated rather than hoisted into the stem. Each
            # clause usually appears alone — only review mode produces both —
            # and a clause that reads as a whole sentence on its own is worth
            # one redundant word on the rare occasion they are joined.
            parts.append(f"{count} extracted {noun} not applied automatically")
        stem = f"AI extraction for {who} needs verification"
        message = f"{stem} — {', '.join(parts)}." if parts else f"{stem}."

    return RenderedNotification(notification=notification, message=message, lead_headline=headline)


def _headline(projected: dict[str, Any] | None) -> str | None:
    """The lead's H1, or its identity, whichever this reader can see."""
    if not projected:
        return None
    primary = projected.get("primary") or {}
    h1 = primary.get("h1")
    if h1 not in (None, ""):
        return str(h1)
    identity = projected.get("identity_value")
    return str(identity) if identity not in (None, "") else None


def _secondary(projected: dict[str, Any] | None) -> str | None:
    if not projected:
        return None
    h2 = (projected.get("primary") or {}).get("h2")
    return str(h2) if h2 not in (None, "") else None
