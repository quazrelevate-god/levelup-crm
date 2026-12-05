"""The extraction review queue's endpoints (docs/28).

Two capabilities, deliberately different.

**The mode** is configuration, so it sits behind `automations.manage_webhooks`
— the same grant that governs the extraction mappings and the calling-window
gate. Turning review off is as consequential as turning it on.

**A decision** is lead work, not configuration. It needs `leads.add_or_update`
plus `Edit` on the field in question, which is what a telecaller working their
own queue already holds. Gating a decision behind an admin grant would mean the
one person who knows what the lead actually said cannot act on it.

The queue is filtered to the fields the caller may `View` before it is
serialised, in `ReviewService`. These rows hold lead field values, so reading
them is a lead read and rule 3 applies — the difference from everywhere else is
only that the filter is on `target_field_key` rather than inside
`FieldProjectionService`, because the values here are not on a lead object.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.errors import api_error, not_found
from app.models.enums import ExtractionReviewStatus
from app.models.field import LeadField
from app.models.voice_review import ExtractionReview
from app.schemas.common import Page
from app.schemas.voice_review import (
    ExtractionModeRead,
    ExtractionModeUpdate,
    ExtractionReviewDecisionResult,
    ExtractionReviewRead,
    PendingReviewCount,
    ReviewAccept,
    ReviewReject,
)
from app.services.leads import LeadService
from app.services.voice_review import (
    ReviewService,
    clear_extraction_mode,
    read_extraction_mode,
    write_extraction_mode,
)
from app.tenancy.scoping import WorkspaceScope, require_workspace

router = APIRouter(tags=["voice"])


def _require(scope: WorkspaceScope, group: str, capability: str) -> None:
    if not scope.capability(group, capability):
        raise api_error(
            403,
            "insufficient_permissions",
            f"This permission template does not allow: {capability.replace('_', ' ')}",
        )


async def _lead_service(
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
) -> LeadService:
    """Same construction `routers/leads.py` uses, so the caller's projection
    and write filter are bound before the service exists."""
    return LeadService(
        scope.session,
        workspace=scope.workspace,
        projection=await scope.projection(),
        write_filter=await scope.write_filter(),
        actor_id=scope.membership_id,
        visible_membership_ids=scope.visible_membership_ids,
        sees_all=scope.sees_all_members,
    )


async def _reviews(
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    leads: Annotated[LeadService, Depends(_lead_service)],
) -> ReviewService:
    return ReviewService(
        scope.session,
        workspace=scope.workspace,
        leads=leads,
        projection=leads.projection,
        actor_id=scope.membership_id,
    )


async def _labels(scope: WorkspaceScope, keys: set[str]) -> dict[str, str]:
    """Field labels for the keys on this page, in one query.

    The queue stores a key, because keys are immutable; the screen shows a
    label, because that is what the workspace calls the field. Resolved here so
    the client does not have to hold a second copy of the schema.
    """
    if not keys:
        return {}
    from sqlalchemy import select

    rows = await scope.session.execute(select(LeadField).where(LeadField.key.in_(keys)))
    return {field.key: field.label for field in rows.scalars().all()}


def _to_read(review: ExtractionReview, labels: dict[str, str]) -> ExtractionReviewRead:
    read = ExtractionReviewRead.model_validate(review)
    return read.model_copy(update={"target_field_label": labels.get(review.target_field_key)})


# --- the mode ---------------------------------------------------------------


@router.get(
    "/voice/extraction-mode",
    response_model=ExtractionModeRead,
    summary="Whether finished calls write extractions or queue them for review",
)
async def read_mode(
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    reviews: Annotated[ReviewService, Depends(_reviews)],
) -> ExtractionModeRead:
    """`auto_write` is the default, and what an unconfigured workspace reads."""
    _require(scope, "automations", "manage_webhooks")
    return ExtractionModeRead(
        mode=read_extraction_mode(scope.workspace.settings),
        pending=await reviews.pending_count(),
    )


@router.put(
    "/voice/extraction-mode",
    response_model=ExtractionModeRead,
    summary="Set the extraction mode",
)
async def set_mode(
    payload: ExtractionModeUpdate,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    reviews: Annotated[ReviewService, Depends(_reviews)],
) -> ExtractionModeRead:
    """Switching to `auto_write` leaves anything already queued alone.

    It is not discarded and not applied: those rows were queued under a
    promise that a person would decide them, and both honouring that promise
    and breaking it silently are worse than leaving the queue to be worked.
    """
    _require(scope, "automations", "manage_webhooks")
    scope.workspace.settings = write_extraction_mode(scope.workspace.settings, payload.mode)
    await scope.session.commit()
    return ExtractionModeRead(
        mode=read_extraction_mode(scope.workspace.settings),
        pending=await reviews.pending_count(),
    )


@router.delete(
    "/voice/extraction-mode",
    response_model=ExtractionModeRead,
    summary="Return to the default extraction mode",
)
async def clear_mode(
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    reviews: Annotated[ReviewService, Depends(_reviews)],
) -> ExtractionModeRead:
    _require(scope, "automations", "manage_webhooks")
    scope.workspace.settings = clear_extraction_mode(scope.workspace.settings)
    await scope.session.commit()
    return ExtractionModeRead(
        mode=read_extraction_mode(scope.workspace.settings),
        pending=await reviews.pending_count(),
    )


# --- the queue --------------------------------------------------------------


@router.get(
    "/voice/extraction-reviews",
    response_model=Page[ExtractionReviewRead],
    summary="Extractions awaiting, or having had, a human decision",
)
async def list_reviews(
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    reviews: Annotated[ReviewService, Depends(_reviews)],
    status: Annotated[ExtractionReviewStatus | None, Query()] = None,
    lead_id: Annotated[uuid.UUID | None, Query()] = None,
    call_id: Annotated[uuid.UUID | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[ExtractionReviewRead]:
    """Oldest first: a queue is worked front to back.

    No capability gate beyond workspace membership. Every row is already
    filtered to a field this caller may View, so there is nothing here they
    could not read on the lead itself.
    """
    rows, total = await reviews.list(
        status=status, lead_id=lead_id, call_id=call_id, limit=limit, offset=offset
    )
    labels = await _labels(scope, {row.target_field_key for row in rows})
    return Page(
        items=[_to_read(row, labels) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/voice/extraction-reviews/pending-count",
    response_model=PendingReviewCount,
    summary="How many extractions are waiting for this caller",
)
async def pending_count(
    reviews: Annotated[ReviewService, Depends(_reviews)],
) -> PendingReviewCount:
    return PendingReviewCount(pending=await reviews.pending_count())


async def _pending(
    reviews: ReviewService, review_id: uuid.UUID, *, scope: WorkspaceScope
) -> ExtractionReview:
    """Load a row that can still be decided.

    404 for a row from another workspace *and* for one this caller may not
    View: a row they cannot see must not be distinguishable from one that does
    not exist.
    """
    row = await reviews.get(review_id)
    if row is None:
        raise not_found("Extraction review")
    if row.target_field_key not in await reviews.viewable_field_keys():
        raise not_found("Extraction review")
    if row.status is not ExtractionReviewStatus.PENDING:
        raise api_error(
            409,
            "already_decided",
            f"This extraction was already {row.status.value.lower()}.",
        )
    return row


@router.post(
    "/voice/extraction-reviews/{review_id}/accept",
    response_model=ExtractionReviewDecisionResult,
    summary="Write a queued extraction to its field, optionally edited",
)
async def accept_review(
    review_id: uuid.UUID,
    payload: ReviewAccept,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    reviews: Annotated[ReviewService, Depends(_reviews)],
) -> ExtractionReviewDecisionResult:
    """Needs `add_or_update` and `Edit` on the field.

    The `Edit` check is named here and enforced again by the write filter
    inside `LeadService` (rule 4). Both, because a refusal that names the field
    is worth having and a refusal that cannot be bypassed is worth more.
    """
    _require(scope, "leads", "add_or_update")
    review = await _pending(reviews, review_id, scope=scope)
    if not reviews.may_edit(review):
        raise api_error(
            403,
            "field_not_editable",
            f"This permission template does not allow editing {review.target_field_key!r}.",
        )

    decision = (
        await reviews.accept(review, value=payload.value)
        if "value" in payload.model_fields_set
        else await reviews.accept(review)
    )
    await scope.session.commit()

    labels = await _labels(scope, {review.target_field_key})
    return ExtractionReviewDecisionResult(
        review=_to_read(decision.review, labels),
        stale=decision.stale,
        pending=await reviews.pending_count(),
    )


@router.post(
    "/voice/extraction-reviews/{review_id}/reject",
    response_model=ExtractionReviewDecisionResult,
    summary="Refuse a queued extraction; the field is left alone",
)
async def reject_review(
    review_id: uuid.UUID,
    payload: ReviewReject,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    reviews: Annotated[ReviewService, Depends(_reviews)],
) -> ExtractionReviewDecisionResult:
    """Needs `add_or_update`, but not `Edit`: refusing writes nothing.

    It does write a timeline note, which is a lead mutation in the sense rule 5
    means — hence the changeset — but not a field write, so the field's own
    grant is not what governs it.
    """
    _require(scope, "leads", "add_or_update")
    review = await _pending(reviews, review_id, scope=scope)

    decision = await reviews.reject(review, reason=payload.reason)
    await scope.session.commit()

    labels = await _labels(scope, {review.target_field_key})
    return ExtractionReviewDecisionResult(
        review=_to_read(decision.review, labels),
        stale=decision.stale,
        pending=await reviews.pending_count(),
    )
