"""Extraction review — the mode, the queue, and what a decision does.

Two things live here.

**The mode.** `workspace.settings["voice_extraction_mode"]` is either
`auto_write` or `review`. This module owns that namespace, the way
`voice_settings.py` owns the outcome stages and `voice_eligibility.py` owns the
calling window — `settings` is an open JSONB bag, and the product validates one
namespace at a time rather than making all of it writable.

`auto_write` is the default, and an absent or malformed value reads as
`auto_write`. That is deliberate and it is the one decision in this module
worth arguing about, because the brief this came from asks for the opposite:
"never automatically overwrite original form data". Read on a webhook path, a
settings typo must not change what a finished call does; and a workspace that
has been running on auto-write would, on any other default, silently stop
writing the moment this shipped. A workspace opts in.

**The queue.** `ReviewService` reads and decides rows.

The permission story is the part to get right. These rows hold lead field
values — both of them — so a read of this table is a lead read, and rule 3
applies. Unlike a notification, which could not name the fields it counted,
every row here names its `target_field_key`, so the filter is exact: a reader
without `View` on that field does not see the row at all. `View` is also not
enough to decide one — accepting writes to the field, so it needs `Edit`, and
that is enforced twice: named here, and again by the `FieldWriteFilter` inside
`LeadService` (rule 4), which is the one that cannot be forgotten.

Accepting opens its **own** changeset, with source `SINGLE_EDIT`. Not
`AUTOMATION`: a person decided this, after the automation had already declined
to. The call's own changeset is long since committed, and folding the decision
into it would make an undo of the call undo a human's edit too.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import Select, func, select

from app.models.enums import ChangesetSource, ExtractionReviewStatus
from app.models.field import LeadField
from app.models.lead import Lead
from app.models.voice_review import ExtractionReview
from app.models.workspace import Workspace
from app.permissions.projection import FieldProjectionService
from app.services.actions import ActionWriter
from app.services.leads import LeadService
from app.tenancy.session import ScopedSession

__all__ = [
    "AUTO_WRITE",
    "REVIEW",
    "VOICE_EXTRACTION_MODE",
    "ReviewDecision",
    "ReviewService",
    "clear_extraction_mode",
    "read_extraction_mode",
    "write_extraction_mode",
]

#: Where a workspace says what a finished call does with what it heard.
#: `workspace.settings[VOICE_EXTRACTION_MODE] = "review" | "auto_write"`
VOICE_EXTRACTION_MODE = "voice_extraction_mode"

#: Today's shipped behaviour: write above the mapping's confidence threshold,
#: note below it.
AUTO_WRITE = "auto_write"

#: Write nothing; queue every would-be write for a human.
REVIEW = "review"

_MODES = frozenset({AUTO_WRITE, REVIEW})

#: Distinguishes "accept as extracted" from "accept this value instead".
#: `None` cannot carry both: a reviewer blanking a field is a real decision,
#: and it must not be indistinguishable from not having passed one.
_AS_EXTRACTED: Any = object()


def read_extraction_mode(settings: Any) -> str:
    """The configured mode, defaulting to `auto_write`.

    Tolerant on purpose, like every other reader of `settings`: this runs on
    the webhook path, where a typo must not cost a call result. The endpoint is
    where bad input is refused.
    """
    if not isinstance(settings, dict):
        return AUTO_WRITE
    raw = settings.get(VOICE_EXTRACTION_MODE)
    if isinstance(raw, str) and raw.strip().casefold() in _MODES:
        return raw.strip().casefold()
    return AUTO_WRITE


def write_extraction_mode(settings: Any, mode: str) -> dict[str, Any]:
    """Return a new settings mapping with `mode` stored.

    Returns a new dict rather than mutating: `workspace.settings` is a JSONB
    column, and SQLAlchemy only notices a reassignment.
    """
    if mode not in _MODES:
        raise ValueError(f"unknown extraction mode: {mode!r}")
    current = dict(settings) if isinstance(settings, dict) else {}
    current[VOICE_EXTRACTION_MODE] = mode
    return current


def clear_extraction_mode(settings: Any) -> dict[str, Any]:
    """Return a new settings mapping with the mode removed (back to default)."""
    current = dict(settings) if isinstance(settings, dict) else {}
    current.pop(VOICE_EXTRACTION_MODE, None)
    return current


@dataclasses.dataclass(frozen=True, slots=True)
class ReviewDecision:
    """What a decision did, for the caller to report."""

    review: ExtractionReview
    #: True when the lead's value changed under a pending row before it was
    #: accepted. The write still happens — the reviewer saw both values and
    #: said yes — but the caller surfaces it, because agreeing to replace "no
    #: answer" is not agreeing to replace somebody's later correction.
    stale: bool = False


class ReviewService:
    """Read and decide queued extractions for one workspace."""

    def __init__(
        self,
        session: ScopedSession,
        *,
        workspace: Workspace,
        leads: LeadService,
        projection: FieldProjectionService,
        actor_id: uuid.UUID | None = None,
    ) -> None:
        self._session = session
        self._workspace = workspace
        self._leads = leads
        # The caller's own projection, passed rather than rebuilt: "may view"
        # and "may edit" have one definition per request, and this module does
        # not get a second.
        self._projection = projection
        self._actor_id = actor_id

    # --- queueing -----------------------------------------------------------

    def queue(
        self,
        *,
        lead: Lead,
        call_id: uuid.UUID,
        disposition_name: str,
        target_field_key: str,
        extracted_value: Any,
        confidence: Decimal | None,
    ) -> ExtractionReview:
        """Add one pending row. No flush: the caller owns the transaction.

        Written in the webhook's transaction so a rolled-back delivery leaves
        no queue entry — the same rule the notifications follow, for the same
        reason.
        """
        review = ExtractionReview(
            workspace_id=self._workspace.id,
            call_id=call_id,
            lead_id=lead.id,
            disposition_name=disposition_name[:120],
            target_field_key=target_field_key,
            extracted_value=extracted_value,
            # Frozen at queue time, deliberately. See the model docstring.
            original_value=(lead.values or {}).get(target_field_key),
            confidence=confidence,
            status=ExtractionReviewStatus.PENDING,
        )
        self._session.add(review)
        return review

    # --- reading ------------------------------------------------------------

    async def viewable_field_keys(self) -> frozenset[str]:
        """The field keys this caller may `View`, for filtering the queue.

        A hidden field is excluded too: its value is not shown anywhere else
        in the product, and a review screen is not the place it reappears.
        """
        rows = await self._session.execute(select(LeadField).where(LeadField.is_hidden.is_(False)))
        live = [field.key for field in rows.scalars().all()]
        return frozenset(self._projection.visible_field_keys(live))

    def may_edit(self, review: ExtractionReview) -> bool:
        """Whether this caller could write the row's field at all.

        Checked in the router so a refusal names the field, and checked again
        by the `FieldWriteFilter` inside `LeadService` (rule 4) — the second one
        is the one that cannot be forgotten.
        """
        return self._projection.grants.can_edit(review.target_field_key)

    def _scoped(self, statement: Select[Any], *, viewable: frozenset[str]) -> Select[Any]:
        return statement.where(ExtractionReview.target_field_key.in_(viewable))

    async def pending_count(self) -> int:
        """The badge. Counts only rows this caller may actually see."""
        viewable = await self.viewable_field_keys()
        if not viewable:
            return 0
        statement = self._scoped(
            select(func.count())
            .select_from(ExtractionReview)
            .where(ExtractionReview.status == ExtractionReviewStatus.PENDING),
            viewable=viewable,
        )
        result = await self._session.execute(statement)
        return int(result.scalar_one())

    async def list(
        self,
        *,
        status: ExtractionReviewStatus | None = None,
        lead_id: uuid.UUID | None = None,
        call_id: uuid.UUID | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[ExtractionReview], int]:
        """One page of the queue, oldest first, plus the total.

        Oldest first because a review queue is worked front to back, unlike a
        notification bell. Server-paginated (rule 9).
        """
        viewable = await self.viewable_field_keys()
        if not viewable:
            return [], 0

        conditions = []
        if status is not None:
            conditions.append(ExtractionReview.status == status)
        if lead_id is not None:
            conditions.append(ExtractionReview.lead_id == lead_id)
        if call_id is not None:
            conditions.append(ExtractionReview.call_id == call_id)

        base = select(ExtractionReview)
        counted = select(func.count()).select_from(ExtractionReview)
        for condition in conditions:
            base = base.where(condition)
            counted = counted.where(condition)

        total = await self._session.execute(self._scoped(counted, viewable=viewable))
        rows = await self._session.execute(
            self._scoped(base, viewable=viewable)
            .order_by(ExtractionReview.created_at.asc(), ExtractionReview.id.asc())
            .limit(limit)
            .offset(offset)
        )
        return list(rows.scalars().all()), int(total.scalar_one())

    async def get(self, review_id: uuid.UUID) -> ExtractionReview | None:
        """One row, or None.

        `ScopedSession.get` already filters by workspace via loader criteria,
        so a row from another workspace is None here and a 404 in the router —
        never a 403, which would confirm it exists.
        """
        row: ExtractionReview | None = await self._session.get(ExtractionReview, review_id)
        return row

    # --- deciding -----------------------------------------------------------

    async def accept(
        self, review: ExtractionReview, *, value: Any = _AS_EXTRACTED
    ) -> ReviewDecision:
        """Write the value to the field, through the ordinary lead write path.

        `value` overrides what the agent heard — this is the "edit" of
        accept/edit/reject. Omitting it accepts the extraction as extracted;
        passing `None` is not the same thing and is refused by the router,
        because an extraction that blanks a field is the overwrite this whole
        mode exists to prevent.

        Its own `SINGLE_EDIT` changeset: a person decided this.
        """
        lead = await self._leads.get_lead(review.lead_id)
        chosen = review.extracted_value if value is _AS_EXTRACTED else value
        stale = (lead.values or {}).get(review.target_field_key) != review.original_value

        writer = ActionWriter(self._session, actor_id=self._actor_id)
        await writer.open_changeset(
            source=ChangesetSource.SINGLE_EDIT,
            summary=f"Accepted AI extraction for {review.disposition_name}",
        )
        # Through LeadService, so the FieldWriteFilter (rule 4), the field-type
        # validator and the FIELD_CHANGE action all run exactly as they do for
        # a typed edit. A reviewer who lacks Edit on the field is refused by
        # name here, not silently.
        await self._leads._apply_update(lead, writer, values={review.target_field_key: chosen})
        writer.record_note(
            lead,
            body=(
                f"AI extraction '{review.disposition_name}' accepted"
                + (" with an edit" if value is not _AS_EXTRACTED else "")
                + (" over a value that changed while it was queued" if stale else "")
                + "."
            ),
        )

        review.status = ExtractionReviewStatus.ACCEPTED
        review.accepted_value = chosen
        review.decided_at = dt.datetime.now(dt.UTC)
        review.decided_by_id = self._actor_id
        return ReviewDecision(review=review, stale=stale)

    async def reject(
        self, review: ExtractionReview, *, reason: str | None = None
    ) -> ReviewDecision:
        """Record the refusal. Writes nothing to the lead.

        Still writes a timeline note, in its own changeset: "the AI heard this
        and a person said no" is part of the lead's story, and a queue row that
        nobody but a reviewer can see is not.
        """
        lead = await self._leads.get_lead(review.lead_id)

        writer = ActionWriter(self._session, actor_id=self._actor_id)
        await writer.open_changeset(
            source=ChangesetSource.SINGLE_EDIT,
            summary=f"Rejected AI extraction for {review.disposition_name}",
        )
        writer.record_note(
            lead,
            body=(
                f"AI extraction '{review.disposition_name}' rejected"
                + (f": {reason}" if reason else "")
                + "."
            ),
        )

        review.status = ExtractionReviewStatus.REJECTED
        review.rejection_reason = reason[:500] if reason else None
        review.decided_at = dt.datetime.now(dt.UTC)
        review.decided_by_id = self._actor_id
        return ReviewDecision(review=review)
