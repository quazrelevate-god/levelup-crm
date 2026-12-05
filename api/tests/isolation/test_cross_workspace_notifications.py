"""Cross-workspace isolation for in-app notifications (docs/17).

This surface has no id route and no recipient parameter: every route means the
caller's own bell. That is the isolation property worth asserting rather than
assuming — there is no path here that can be aimed at somebody else's
notifications, in this workspace or any other, and a later route that added one
should fail these tests.

What a notification *says* is assembled per reader from the projected lead, so
the leak this package hunts has a second shape here: not only "can A list B's
rows", but "can a row say something about a lead A is not allowed to see".
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from tests.isolation.conftest import TenantPair
from tests.isolation.test_cross_workspace import (
    _NOTIFICATION_BODIES,
    NOTIFICATION_COLLECTION_ROUTES,
    NOTIFICATION_COLLECTION_WRITE_ROUTES,
)

pytestmark = pytest.mark.integration

_B_LEAD_NAME = "Bianca In B"
_B_PHONE = "+919000008888"

_NOWHERE = "00000000-0000-4000-8000-0000000000fe"


async def _notify_in_b(api: AsyncClient, tenants: TenantPair) -> str:
    """Put one unread notification in B's owner's bell, and return its id.

    The lead is created by B's *manager*, because the actor is never a
    recipient of their own action and only Root and Admin hold
    `leads.admin_access` — so a lead B's owner created would notify nobody.
    """
    manager = tenants.b.members["manager"]
    created = await api.post(
        tenants.b.path("/leads"),
        headers=manager.auth,
        json={"values": {"name": _B_LEAD_NAME, "phone": _B_PHONE}},
    )
    assert created.status_code == 201, created.text

    listed = await api.get(tenants.b.path("/notifications"), headers=tenants.b.owner.auth)
    assert listed.status_code == 200, listed.text
    items = listed.json()["items"]
    assert items, "the fixture produced no notification to probe with"
    return str(items[0]["id"])


# --- 1. by direct path ------------------------------------------------------


@pytest.mark.parametrize("route", NOTIFICATION_COLLECTION_ROUTES)
async def test_reading_notifications_under_a_foreign_workspace_path_is_a_404(
    api: AsyncClient, tenants: TenantPair, route: str
) -> None:
    await _notify_in_b(api, tenants)

    response = await api.get(tenants.b.path(route), headers=tenants.a.owner.auth)
    assert response.status_code == 404, f"GET {route} leaked: {response.text}"


@pytest.mark.parametrize(("method", "route"), NOTIFICATION_COLLECTION_WRITE_ROUTES)
async def test_marking_read_under_a_foreign_workspace_path_is_a_404(
    api: AsyncClient, tenants: TenantPair, method: str, route: str
) -> None:
    """A must not be able to clear B's badge, which would hide a new lead from
    the person whose job it is to act on it."""
    await _notify_in_b(api, tenants)

    response = await api.request(
        method,
        tenants.b.path(route),
        headers=tenants.a.owner.auth,
        json=_NOTIFICATION_BODIES.get(route, {}),
    )
    assert response.status_code == 404, f"{method} {route} leaked: {response.text}"


# --- 2. by list -------------------------------------------------------------


async def test_a_bell_never_shows_another_workspaces_notifications(
    api: AsyncClient, tenants: TenantPair
) -> None:
    """Checked against the raw response text, and against the count.

    The text assertion catches a leak through a field nobody anticipated; the
    count catches one whose rendering happens to be empty, which would still
    be a row A was handed.
    """
    await _notify_in_b(api, tenants)

    listed = await api.get(tenants.a.path("/notifications"), headers=tenants.a.owner.auth)
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 0, "A was handed B's notifications"

    body = listed.text
    assert _B_LEAD_NAME not in body
    assert _B_PHONE not in body
    assert str(tenants.b.id) not in body


async def test_the_badge_is_counted_per_workspace_and_per_person(
    api: AsyncClient, tenants: TenantPair
) -> None:
    """B's owner has one. A's owner has none. B's manager, who made the lead,
    also has none — the actor is not a recipient of their own action."""
    await _notify_in_b(api, tenants)

    in_b = await api.get(
        tenants.b.path("/notifications/unread-count"), headers=tenants.b.owner.auth
    )
    assert in_b.status_code == 200, in_b.text
    assert in_b.json()["unread"] == 1

    in_a = await api.get(
        tenants.a.path("/notifications/unread-count"), headers=tenants.a.owner.auth
    )
    assert in_a.status_code == 200, in_a.text
    assert in_a.json()["unread"] == 0

    actor = await api.get(
        tenants.b.path("/notifications/unread-count"),
        headers=tenants.b.members["manager"].auth,
    )
    assert actor.status_code == 200, actor.text
    assert actor.json()["unread"] == 0


# --- 3. by reference --------------------------------------------------------


async def test_marking_another_workspaces_notification_read_changes_nothing(
    api: AsyncClient, tenants: TenantPair
) -> None:
    """A names B's real notification id on A's own path.

    A no-op rather than a 404, deliberately: the update is scoped to the
    caller's own membership, so a foreign id matches no row, and answering 404
    would confirm the id exists. The property that matters is that B's badge is
    untouched.
    """
    notification_id = await _notify_in_b(api, tenants)

    marked = await api.post(
        tenants.a.path("/notifications/mark-read"),
        headers=tenants.a.owner.auth,
        json={"notification_ids": [notification_id]},
    )
    assert marked.status_code == 200, marked.text
    assert marked.json()["unread"] == 0

    invented = await api.post(
        tenants.a.path("/notifications/mark-read"),
        headers=tenants.a.owner.auth,
        json={"notification_ids": [_NOWHERE]},
    )
    assert invented.status_code == marked.status_code
    assert invented.json() == marked.json(), "a real foreign id answered differently"

    still_unread = await api.get(
        tenants.b.path("/notifications/unread-count"), headers=tenants.b.owner.auth
    )
    assert still_unread.json()["unread"] == 1, "A cleared B's badge"


async def test_marking_all_read_clears_only_the_callers_own_bell(
    api: AsyncClient, tenants: TenantPair
) -> None:
    """`{all: true}` is the widest write this surface has, so it is the one
    worth aiming across a tenant boundary."""
    await _notify_in_b(api, tenants)

    cleared = await api.post(
        tenants.a.path("/notifications/mark-read"),
        headers=tenants.a.owner.auth,
        json={"all": True},
    )
    assert cleared.status_code == 200, cleared.text

    in_b = await api.get(
        tenants.b.path("/notifications/unread-count"), headers=tenants.b.owner.auth
    )
    assert in_b.json()["unread"] == 1, "A's mark-all reached B"
