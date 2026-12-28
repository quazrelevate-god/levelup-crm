"""The notification bell (M11).

Three routes, all addressed to *the caller's own* membership. There is no
parameter naming a recipient, so there is no notification endpoint that can be
pointed at somebody else's bell — the same reasoning that keeps workspace ids
out of the session API.

No capability gates these. A notification is addressed to one member and
contains only what that member may already see, so "may I read my own bell"
has no useful answer other than yes. What a notification is *allowed to say*
is enforced instead by rendering through `LeadService.project`, per request,
per reader (rule 3).

The unread count is its own route because it is polled and the list is not:
the badge is a `count(*)` over a partial index, and making the client fetch
twenty rows to learn the number would be twenty rows of lead projection per
poll per open tab.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from app.errors import api_error
from app.models.pipeline import Stage
from app.schemas.common import Page, PageParams, page_params
from app.schemas.notification import (
    NotificationMarkRead,
    NotificationRead,
    UnreadCountRead,
)
from app.services.leads import LeadService
from app.services.notifications import NotificationService, render
from app.tenancy.scoping import WorkspaceScope, require_workspace

router = APIRouter(tags=["notifications"])


async def _service(
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
) -> NotificationService:
    return NotificationService(scope.session, scope.workspace, membership_id=scope.membership_id)


async def _leads(
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
) -> LeadService:
    """The same construction every other lead-reading router uses."""
    return LeadService(
        scope.session,
        workspace=scope.workspace,
        projection=await scope.projection(),
        write_filter=await scope.write_filter(),
        actor_id=scope.membership_id,
        visible_membership_ids=scope.visible_membership_ids,
        sees_all=scope.sees_all_members,
    )


@router.get(
    "/notifications",
    response_model=Page[NotificationRead],
    summary="This member's notifications, newest first",
)
async def list_notifications(
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    service: Annotated[NotificationService, Depends(_service)],
    leads: Annotated[LeadService, Depends(_leads)],
    params: Annotated[PageParams, Depends(page_params)],
) -> Page[NotificationRead]:
    """Server-paginated (rule 9), and projected per reader (rule 3).

    Leads are loaded once each and reused across the notifications that point
    at them, because a run of three notifications about one call is the normal
    case and projecting that lead three times would be three times the work
    for the same answer.
    """
    rows = await service.recent(limit=params.limit, offset=params.offset)
    total = await service.total()
    # One query for the whole page. A notification naming a stage is the
    # common case on this page, and the pipeline is a handful of rows.
    stage_labels = {
        str(stage.id): stage.label
        for stage in (await scope.session.execute(select(Stage))).scalars()
    }

    projected_by_lead: dict[str, dict[str, Any] | None] = {}
    items: list[NotificationRead] = []
    for row in rows:
        projected: dict[str, Any] | None = None
        if row.lead_id is not None:
            key = str(row.lead_id)
            if key not in projected_by_lead:
                projected_by_lead[key] = await _project(leads, row.lead_id)
            projected = projected_by_lead[key]
        rendered = render(row, projected=projected, stage_labels=stage_labels)
        items.append(
            NotificationRead(
                id=row.id,
                kind=row.kind.value,
                message=rendered.message,
                lead_headline=rendered.lead_headline,
                lead_id=row.lead_id,
                call_id=row.call_id,
                read_at=row.read_at,
                created_at=row.created_at,
            )
        )
    return Page(items=items, total=total, limit=params.limit, offset=params.offset)


async def _project(leads: LeadService, lead_id: uuid.UUID) -> dict[str, Any] | None:
    """This reader's view of a lead, or `None` if there isn't one.

    A lead can be deleted, or move to an assignee this reader cannot see,
    *after* the notification was written. Either way the notification stays
    listed and simply stops naming anybody: dropping it instead would leave an
    unread count that can never be cleared. `get_lead` raises for both cases
    and does not distinguish them, which is exactly what is wanted here.
    """
    try:
        lead = await leads.get_lead(lead_id)
    except HTTPException:
        return None
    return await leads.project(lead)


@router.get(
    "/notifications/unread-count",
    response_model=UnreadCountRead,
    summary="How many unread notifications this member has",
)
async def unread_count(
    service: Annotated[NotificationService, Depends(_service)],
) -> UnreadCountRead:
    """Cheap by design — this is the polled route."""
    return UnreadCountRead(unread=await service.unread_count())


@router.post(
    "/notifications/mark-read",
    response_model=UnreadCountRead,
    summary="Mark some, or all, of this member's notifications read",
)
async def mark_read(
    payload: NotificationMarkRead,
    scope: Annotated[WorkspaceScope, Depends(require_workspace)],
    service: Annotated[NotificationService, Depends(_service)],
) -> UnreadCountRead:
    """Returns the resulting unread count, so the badge needs no second call.

    Another member's notification id is silently ignored rather than refused:
    the update is scoped to this membership, so naming an id that is not
    theirs changes nothing, and answering 404 would confirm the id exists.
    """
    if not payload.all and not payload.notification_ids:
        raise api_error(
            422,
            "nothing_to_mark",
            "Give notification_ids, or all=true to mark every unread one read.",
        )
    if payload.all:
        await service.mark_all_read()
    else:
        await service.mark_read(payload.notification_ids)
    await scope.session.commit()
    return UnreadCountRead(unread=await service.unread_count())
