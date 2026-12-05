"""Cross-workspace isolation for the extraction review queue and the call gate.

Apart from `test_cross_workspace_voice.py` because these are two features that
arrived after it, each with its own leak shape, and that file is already the
longest in the package. The split is by feature, as elsewhere here.

Two shapes the rest of the voice surface does not have:

- **a review row holds lead field values** — both the extracted one and the
  value the field held when the call ended. So reading one is a lead read, and
  *writing* one is a lead write: accepting a decision puts a value into a
  field. A foreign review id must therefore not be a way to write into
  another workspace, which is sharper than the usual read leak.
- **the gate points at a field by id**, which is the one place in the voice
  surface where a configuration write names a row by uuid rather than by key.
  A key is only ever resolved inside the caller's workspace and so protects
  itself; an id does not.

Every direct-id probe asserts 404 specifically. A 403 would confirm the row
exists, which is the whole thing being denied.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from tests.isolation.conftest import TenantPair
from tests.isolation.test_cross_workspace import (
    _REVIEW_BODIES,
    REVIEW_COLLECTION_ROUTES,
    REVIEW_COLLECTION_WRITE_ROUTES,
    REVIEW_ID_ROUTES,
)

pytestmark = pytest.mark.integration

#: A uuid that is not a review anywhere. An id from B and an id from nowhere
#: must be indistinguishable, or the difference is itself the oracle.
_NOWHERE = "00000000-0000-4000-8000-0000000000ff"


# --- the extraction review queue (docs/28) ----------------------------------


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

    in_a = await api.get(tenants.a.path("/voice/extraction-mode"), headers=tenants.a.owner.auth)
    assert in_a.status_code == 200, in_a.text
    assert in_a.json()["mode"] == "auto_write", "B's mode reached A"


# --- the AI call eligibility gate (docs/26) ---------------------------------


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
    """The contrast with the test above, and the reason it is the sharp one.

    Mappings address their target by *key*, not by id, and a key is only ever
    resolved inside the caller's workspace — so B's key either names A's own
    field or names nothing. There is no cross-workspace reach to deny here,
    which is why the gate's id-addressed field needed its own probe.
    """
    response = await api.post(
        tenants.a.path("/voice/extraction-mappings"),
        headers=tenants.a.owner.auth,
        json={"disposition_name": "Smuggled", "target_field_key": "not_a_field_in_a"},
    )
    assert response.status_code == 422, response.text
