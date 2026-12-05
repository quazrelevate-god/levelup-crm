"""Cross-workspace isolation for the AI voice integration.

The voice surface is the most leak-prone read in the product, because it is the
only one deliberately built to be *complete*. Everywhere else a caller sees a
projection; `/voice/context` exists to hand an agent everything the CRM knows
about a person so it can hold a conversation. If that read is not scoped, one
request returns a competitor's lead in full.

Three shapes, as in the rest of this package, plus two the voice surface adds:

- **by phone number**, because a trigger starts from a number rather than an
  id, so the lookup *is* the parameter and there is no uuid to get wrong
- **by API key**, because the completion webhook authenticates as a machine
  and carries its own workspace, so the path must not be able to redirect it

Every direct-id probe asserts 404 specifically. A 403 would confirm the call,
the context or the mapping exists.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from tests.isolation.conftest import TenantPair
from tests.isolation.test_cross_workspace import (
    _REVIEW_BODIES,
    _VOICE_BODIES,
    REVIEW_COLLECTION_ROUTES,
    REVIEW_COLLECTION_WRITE_ROUTES,
    REVIEW_ID_ROUTES,
    VOICE_COLLECTION_ROUTES,
    VOICE_COLLECTION_WRITE_ROUTES,
    VOICE_ID_ROUTES,
)

pytestmark = pytest.mark.integration

#: B's lead carries this number. A must never be able to turn it into a lead.
_B_PHONE = "+919000007777"

#: A uuid that is not a call anywhere, for the routes where no real row is
#: needed to prove the point — an id from B and an id from nowhere must be
#: indistinguishable, or the difference is itself the oracle.
_NOWHERE = "00000000-0000-4000-8000-0000000000ff"


async def _lead_in_b(api: AsyncClient, tenants: TenantPair) -> str:
    response = await api.post(
        tenants.b.path("/leads"),
        headers=tenants.b.owner.auth,
        json={"values": {"name": "Bianca In B", "phone": _B_PHONE}},
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _mapping_in_b(api: AsyncClient, tenants: TenantPair) -> str:
    response = await api.post(
        tenants.b.path("/voice/extraction-mappings"),
        headers=tenants.b.owner.auth,
        json={"disposition_name": "B's own disposition", "target_field_key": "name"},
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _key_in_b(api: AsyncClient, tenants: TenantPair) -> str:
    templates = await api.get(
        tenants.b.path("/settings/permission-templates"), headers=tenants.b.owner.auth
    )
    assert templates.status_code == 200, templates.text
    created = await api.post(
        tenants.b.path("/settings/api-keys"),
        headers=tenants.b.owner.auth,
        json={
            "name": "B's voice webhook",
            "permission_template_id": str(templates.json()[0]["id"]),
        },
    )
    assert created.status_code == 201, created.text
    return str(created.json()["key"])


# --- 1. by direct id --------------------------------------------------------


@pytest.mark.parametrize(("method", "template"), VOICE_ID_ROUTES)
async def test_a_voice_id_from_another_workspace_is_a_404(
    api: AsyncClient, tenants: TenantPair, method: str, template: str
) -> None:
    """A's owner, A's path, B's ids."""
    lead_id = await _lead_in_b(api, tenants)
    mapping_id = await _mapping_in_b(api, tenants)
    path = tenants.a.path(
        template.format(call_id=_NOWHERE, lead_id=lead_id, mapping_id=mapping_id)
    )
    body = _VOICE_BODIES.get(template)

    kwargs: dict[str, object] = {"headers": tenants.a.owner.auth}
    if body is not None:
        kwargs["json"] = body

    response = await api.request(method, path, **kwargs)  # type: ignore[arg-type]
    assert response.status_code == 404, f"{method} {template} leaked: {response.text}"


async def test_a_mapping_id_from_b_is_indistinguishable_from_one_from_nowhere(
    api: AsyncClient, tenants: TenantPair
) -> None:
    """The oracle test.

    404 on a foreign id is only half the property. If a real-but-foreign id
    answered differently from an invented one — a different code, a different
    message — the pair of responses would still tell an attacker which ids are
    real, which is the thing a 404 was chosen to avoid.
    """
    mapping_id = await _mapping_in_b(api, tenants)

    real = await api.get(
        tenants.a.path(f"/voice/extraction-mappings/{mapping_id}"),
        headers=tenants.a.owner.auth,
    )
    invented = await api.get(
        tenants.a.path(f"/voice/extraction-mappings/{_NOWHERE}"),
        headers=tenants.a.owner.auth,
    )

    assert real.status_code == invented.status_code == 404
    assert real.json() == invented.json()


# --- 2. by list -------------------------------------------------------------


@pytest.mark.parametrize("route", VOICE_COLLECTION_ROUTES)
async def test_voice_collections_never_show_another_workspaces_rows(
    api: AsyncClient, tenants: TenantPair, route: str
) -> None:
    """Checked against the raw response text, so a leak through an
    unanticipated field still fails."""
    await _lead_in_b(api, tenants)
    await _mapping_in_b(api, tenants)
    await api.put(
        tenants.b.path("/voice/call-eligibility"),
        headers=tenants.b.owner.auth,
        json={"window": {"start": "01:00", "end": "02:00"}},
    )

    response = await api.get(tenants.a.path(route), headers=tenants.a.owner.auth)
    assert response.status_code == 200, response.text

    body = response.text
    assert str(tenants.b.id) not in body
    assert "B's own disposition" not in body
    assert "Bianca In B" not in body
    assert _B_PHONE not in body
    # B's window, which A has not set. A's own gate must read as unconfigured
    # rather than inheriting the neighbour's hours.
    assert "01:00" not in body


# --- 3. by filter / reference -----------------------------------------------


@pytest.mark.parametrize(("method", "route"), VOICE_COLLECTION_WRITE_ROUTES)
async def test_voice_writes_under_a_foreign_workspace_path_return_404(
    api: AsyncClient, tenants: TenantPair, method: str, route: str
) -> None:
    """A's admin cannot configure, or place a call from, workspace B."""
    body = dict(_VOICE_BODIES.get(route, {}))
    if route == "/voice/calls":
        body["lead_id"] = await _lead_in_b(api, tenants)

    kwargs: dict[str, object] = {"headers": tenants.a.owner.auth}
    if body:
        kwargs["json"] = body

    response = await api.request(method, tenants.b.path(route), **kwargs)  # type: ignore[arg-type]
    assert response.status_code == 404, f"{method} {route} leaked: {response.text}"


async def test_a_call_cannot_be_placed_to_another_workspaces_lead(
    api: AsyncClient, tenants: TenantPair
) -> None:
    """The by-reference leak, and the one that would cost money.

    The read is scoped but the foreign key might not be. A trigger in A naming
    B's lead must not dial B's contact — and must not confirm the lead exists
    by answering anything other than 404.
    """
    lead_id = await _lead_in_b(api, tenants)

    response = await api.post(
        tenants.a.path("/voice/calls"),
        headers=tenants.a.owner.auth,
        json={"lead_id": lead_id},
    )
    assert response.status_code == 404, response.text


async def test_a_foreign_field_cannot_become_the_consent_field(
    api: AsyncClient, tenants: TenantPair
) -> None:
    """A's gate must not be able to point at B's field.

    If it could, A's calls would be gated on a value A cannot read, and
    renaming a field in B would change who A is allowed to call.
    """
    response = await api.put(
        tenants.a.path("/voice/call-eligibility"),
        headers=tenants.a.owner.auth,
        json={"consent_field_id": str(tenants.b.builtin_field_id)},
    )
    assert response.status_code == 404, response.text


async def test_a_foreign_field_cannot_be_an_extraction_target(
    api: AsyncClient, tenants: TenantPair
) -> None:
    """Mappings address fields by key rather than id, which is its own
    protection — a key is only ever resolved inside the caller's workspace, so
    B's key either names A's own field or names nothing."""
    response = await api.post(
        tenants.a.path("/voice/extraction-mappings"),
        headers=tenants.a.owner.auth,
        json={"disposition_name": "Smuggled", "target_field_key": "not_a_field_in_a"},
    )
    assert response.status_code == 422, response.text


# --- 4. by phone number -----------------------------------------------------


async def test_another_workspaces_phone_number_is_not_a_lead_here(
    api: AsyncClient, tenants: TenantPair
) -> None:
    """The voice surface's own leak shape.

    `/voice/context` takes a number rather than an id, so an attacker needs no
    uuid at all — just a phone number, which is the one identifier they are
    most likely to already have. It must answer as though the number is
    unknown, because in A it is.
    """
    await _lead_in_b(api, tenants)

    response = await api.get(
        tenants.a.path("/voice/context"),
        headers=tenants.a.owner.auth,
        params={"phone": _B_PHONE},
    )
    assert response.status_code == 404, response.text
    assert "Bianca In B" not in response.text


# --- 5. by API key ----------------------------------------------------------


async def test_a_voice_webhook_cannot_be_redirected_at_another_workspace(
    api: AsyncClient, tenants: TenantPair
) -> None:
    """B's key under A's path.

    The key is the authority and the path is checked against it, so a webhook
    URL misconfigured — or rewritten — to name a different workspace fails
    loudly rather than folding a finished call onto a stranger's lead.
    """
    secret = await _key_in_b(api, tenants)

    response = await api.post(
        tenants.a.path("/voice/executions"),
        headers={"X-API-Key": secret},
        json={
            "execution_id": "smuggled-execution-1",
            "status": "completed",
            "lead_id": await _lead_in_b(api, tenants),
        },
    )
    assert response.status_code in (403, 404), (
        f"B's key wrote into A: {response.status_code} {response.text}"
    )


# --- 6. the extraction review queue (docs/18) -------------------------------


@pytest.mark.parametrize(("method", "template"), REVIEW_ID_ROUTES)
async def test_a_review_id_from_nowhere_is_a_404(
    api: AsyncClient, tenants: TenantPair, method: str, template: str
) -> None:
    """The decision routes write to a lead field, so a review id that is not
    this workspace's must not be a way in.

    An invented id rather than one of B's, because queueing a row requires a
    finished Bolna call and the property under test is the lookup, not the
    fixture: `ScopedSession.get` is what makes both cases identical.
    """
    path = tenants.a.path(template.format(review_id=_NOWHERE))
    response = await api.request(
        method,
        path,
        headers=tenants.a.owner.auth,
        json=_REVIEW_BODIES.get(template, {}),
    )
    assert response.status_code == 404, f"{method} {template} answered {response.text}"


@pytest.mark.parametrize("route", REVIEW_COLLECTION_ROUTES)
async def test_review_collections_under_a_foreign_path_are_a_404(
    api: AsyncClient, tenants: TenantPair, route: str
) -> None:
    response = await api.get(tenants.b.path(route), headers=tenants.a.owner.auth)
    assert response.status_code == 404, f"GET {route} leaked: {response.text}"


@pytest.mark.parametrize(("method", "route"), REVIEW_COLLECTION_WRITE_ROUTES)
async def test_the_extraction_mode_cannot_be_set_in_another_workspace(
    api: AsyncClient, tenants: TenantPair, method: str, route: str
) -> None:
    """Switching a neighbour out of review mode would make their next call
    write to fields they had decided nothing may write to."""
    response = await api.request(
        method,
        tenants.b.path(route),
        headers=tenants.a.owner.auth,
        json=_REVIEW_BODIES.get(route, {}),
    )
    assert response.status_code == 404, f"{method} {route} leaked: {response.text}"


async def test_the_mode_is_per_workspace(api: AsyncClient, tenants: TenantPair) -> None:
    """B opting into review must not change what A's calls do."""
    set_in_b = await api.put(
        tenants.b.path("/voice/extraction-mode"),
        headers=tenants.b.owner.auth,
        json={"mode": "review"},
    )
    assert set_in_b.status_code == 200, set_in_b.text
    assert set_in_b.json()["mode"] == "review"

    in_a = await api.get(
        tenants.a.path("/voice/extraction-mode"), headers=tenants.a.owner.auth
    )
    assert in_a.status_code == 200, in_a.text
    assert in_a.json()["mode"] == "auto_write", "B's mode reached A"
