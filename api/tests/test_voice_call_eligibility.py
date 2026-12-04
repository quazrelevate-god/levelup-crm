"""Consent and the calling window — the two gates in front of a real phone.

The thing being pinned here is a refusal, and a refusal on the *endpoint*
rather than in the UI. CLAUDE.md's known trap says it plainly: a disabled
feature returns 403, it does not merely hide a menu item. An operator whose
"Initiate AI Call" button is greyed out can still POST `/voice/calls`, and on
the other side of that route a stranger's phone rings.

Three properties matter more than the happy path:

1. **Absent means off.** Every workspace that exists today has no gate
   configured, and must keep placing calls exactly as before. A product that
   shipped a refusal to everybody would not be shipping a feature.
2. **A broken gate is a closed gate.** A `consent_field_id` whose field has
   been hidden or deleted refuses the call. This is the opposite of how
   extraction write-back degrades, and deliberately so: there the cost of
   being wrong is a missing value, here it is an unconsented call.
3. **The window is the workspace's clock.** Not the server's, not the
   browser's (rule 10).

The window tests never hardcode a time of day. They read the workspace's
current local time and build a window relative to it, so they mean the same
thing at 3am in CI as at 3pm on a laptop, in any timezone, forever.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from tests.factories import WorkspaceFixture, add_member, build_workspace, login

from app.auth.passwords import PasswordHasherService
from app.integrations.bolna import BolnaSettings, RecordingBolnaClient
from app.services.voice_eligibility import (
    VOICE_CALL_ELIGIBILITY,
    CallingWindow,
    EligibilityConfig,
    _is_truthy,
    clear_eligibility,
    read_eligibility,
    workspace_now,
    write_eligibility,
)

PATH = "/voice/call-eligibility"
FAKE_BOLNA_KEY = "bn-test-key-do-not-use-0000000000"
FAKE_AGENT_ID = "11111111-2222-3333-4444-555555555555"
PHONE = "+919087822357"


# ===========================================================================
# Pure unit tests — no database, no app. The window arithmetic and the
# settings namespace are dictionary and datetime operations by design.
# ===========================================================================


def _at(hour: int, minute: int = 0) -> dt.datetime:
    """A Wednesday (weekday 2) at a given local time."""
    return dt.datetime(2026, 12, 2, hour, minute)


class TestCallingWindow:
    def test_an_ordinary_window_contains_its_middle(self) -> None:
        window = CallingWindow(start=dt.time(9, 0), end=dt.time(20, 0))
        assert window.contains(_at(12))

    def test_the_start_is_inside_and_the_end_is_not(self) -> None:
        """Half-open, like every other range in the codebase."""
        window = CallingWindow(start=dt.time(9, 0), end=dt.time(20, 0))
        assert window.contains(_at(9, 0))
        assert not window.contains(_at(20, 0))

    def test_before_and_after_are_outside(self) -> None:
        window = CallingWindow(start=dt.time(9, 0), end=dt.time(20, 0))
        assert not window.contains(_at(8, 59))
        assert not window.contains(_at(21))

    def test_a_window_wrapping_midnight_contains_both_sides(self) -> None:
        window = CallingWindow(start=dt.time(22, 0), end=dt.time(6, 0))
        assert window.contains(_at(23))
        assert window.contains(_at(2))
        assert not window.contains(_at(12))

    def test_equal_start_and_end_is_empty_not_everything(self) -> None:
        """An obvious typo must not silently mean its opposite."""
        window = CallingWindow(start=dt.time(9, 0), end=dt.time(9, 0))
        assert not window.contains(_at(9, 0))
        assert not window.contains(_at(12))

    def test_a_refused_weekday_is_reported_as_a_weekday_not_as_the_hours(self) -> None:
        """Otherwise the message reads as a contradiction.

        "Calls run 09:00-20:00, it is now 12:00 there" tells an operator the
        gate is broken, when the real reason is that today is a Saturday.
        """
        window = CallingWindow(
            start=dt.time(9, 0), end=dt.time(20, 0), weekdays=frozenset({0, 1, 2, 3, 4})
        )
        saturday_noon = dt.datetime(2026, 12, 5, 12, 0)
        assert not window.allows_day(saturday_noon)
        assert window.allows_day(_at(12))

    def test_a_weekday_outside_the_set_is_refused_whatever_the_hour(self) -> None:
        # Monday-Friday only; 2026-12-02 is a Wednesday, 2026-12-05 a Saturday.
        window = CallingWindow(
            start=dt.time(9, 0), end=dt.time(20, 0), weekdays=frozenset({0, 1, 2, 3, 4})
        )
        assert window.contains(_at(12))
        assert not window.contains(dt.datetime(2026, 12, 5, 12, 0))


class TestSettingsNamespace:
    def test_absent_reads_as_no_gate(self) -> None:
        assert read_eligibility({}).is_empty
        assert read_eligibility(None).is_empty
        assert read_eligibility({"other": 1}).is_empty

    def test_a_round_trip_preserves_both_parts(self) -> None:
        field_id = uuid.uuid4()
        config = EligibilityConfig(
            consent_field_id=field_id,
            window=CallingWindow(
                start=dt.time(9, 30), end=dt.time(18, 0), weekdays=frozenset({0, 2, 4})
            ),
        )
        stored = write_eligibility({}, config)
        assert stored[VOICE_CALL_ELIGIBILITY] == {
            "consent_field_id": str(field_id),
            "window": {"start": "09:30", "end": "18:00", "weekdays": [0, 2, 4]},
        }
        back = read_eligibility(stored)
        assert back.consent_field_id == field_id
        assert back.window is not None
        assert back.window.start == dt.time(9, 30)
        assert back.window.weekdays == frozenset({0, 2, 4})

    def test_the_two_parts_are_independent(self) -> None:
        only_window = write_eligibility(
            {}, EligibilityConfig(window=CallingWindow(start=dt.time(9), end=dt.time(17)))
        )
        assert "consent_field_id" not in only_window[VOICE_CALL_ELIGIBILITY]
        assert read_eligibility(only_window).consent_field_id is None

        field_id = uuid.uuid4()
        only_consent = write_eligibility({}, EligibilityConfig(consent_field_id=field_id))
        assert "window" not in only_consent[VOICE_CALL_ELIGIBILITY]
        assert read_eligibility(only_consent).window is None

    def test_writing_an_empty_config_removes_the_namespace(self) -> None:
        stored = write_eligibility(
            {VOICE_CALL_ELIGIBILITY: {"consent_field_id": str(uuid.uuid4())}},
            EligibilityConfig(),
        )
        assert VOICE_CALL_ELIGIBILITY not in stored

    def test_every_other_setting_survives_a_write_and_a_clear(self) -> None:
        """The door is narrow in both directions."""
        before: dict[str, Any] = {"voice_outcome_stages": {"answered": "x"}, "a_number": 7}
        after = write_eligibility(before, EligibilityConfig(consent_field_id=uuid.uuid4()))
        assert after["voice_outcome_stages"] == {"answered": "x"}
        assert after["a_number"] == 7
        cleared = clear_eligibility(after)
        assert VOICE_CALL_ELIGIBILITY not in cleared
        assert cleared["a_number"] == 7

    def test_a_write_returns_a_new_dict(self) -> None:
        """An in-place edit is not reliably seen as a JSONB column change."""
        before: dict[str, Any] = {}
        after = write_eligibility(before, EligibilityConfig(consent_field_id=uuid.uuid4()))
        assert before == {}
        assert after is not before

    def test_a_malformed_window_does_not_discard_a_good_consent_field(self) -> None:
        field_id = uuid.uuid4()
        config = read_eligibility(
            {
                VOICE_CALL_ELIGIBILITY: {
                    "consent_field_id": str(field_id),
                    "window": {"start": "not a time", "end": "18:00"},
                }
            }
        )
        assert config.consent_field_id == field_id
        assert config.window is None


class TestTruthiness:
    @pytest.mark.parametrize("value", [True, "true", "Yes", "y", "1", "agreed", 1, 2.5])
    def test_consent_given(self, value: Any) -> None:
        assert _is_truthy(value)

    @pytest.mark.parametrize(
        "value",
        [
            False,
            None,
            "",
            "  ",
            "no",
            "No",
            0,
            0.0,
            [],
            {},
            # The case plain `bool(value)` gets wrong, and the reason this
            # helper exists at all: a non-empty string that means "no".
            "false",
            "False",
        ],
    )
    def test_consent_not_given(self, value: Any) -> None:
        assert not _is_truthy(value)


class TestWorkspaceClock:
    def test_an_unknown_timezone_falls_back_to_utc_rather_than_raising(self) -> None:
        """This runs on the call path; a bad preference must not be a 500."""

        class FakeWorkspace:
            timezone = "Mars/Olympus_Mons"

        moment = dt.datetime(2026, 12, 2, 12, 0, tzinfo=dt.UTC)
        local = workspace_now(FakeWorkspace(), now=moment)  # type: ignore[arg-type]
        assert local.hour == 12

    def test_the_window_is_read_in_the_workspace_zone_not_utc(self) -> None:
        class FakeWorkspace:
            timezone = "Asia/Kolkata"

        # 05:00 UTC is 10:30 in Kolkata: inside a 09:00-20:00 window there,
        # and outside it if the server's clock were used instead.
        moment = dt.datetime(2026, 12, 2, 5, 0, tzinfo=dt.UTC)
        local = workspace_now(FakeWorkspace(), now=moment)  # type: ignore[arg-type]
        assert (local.hour, local.minute) == (10, 30)
        assert CallingWindow(start=dt.time(9), end=dt.time(20)).contains(local)


# ===========================================================================
# The endpoint and the gate.
# ===========================================================================


@pytest.fixture
def hasher(wired_app: FastAPI) -> PasswordHasherService:
    hasher = wired_app.state.password_hasher
    assert isinstance(hasher, PasswordHasherService)
    return hasher


@pytest.fixture
def bolna(wired_app: FastAPI) -> RecordingBolnaClient:
    client = RecordingBolnaClient()
    wired_app.state.bolna_client = client
    wired_app.state.bolna_settings = BolnaSettings(
        api_key=FAKE_BOLNA_KEY, base_url="https://api.bolna.invalid", agent_id=FAKE_AGENT_ID
    )
    return client


@pytest.fixture
async def ws(
    db_session: AsyncSession, hasher: PasswordHasherService, api: AsyncClient
) -> WorkspaceFixture:
    fixture = await build_workspace(
        db_session, hasher, name="Consent Gate Co", owner_email="owner@consent.example"
    )
    await login(api, fixture.owner)
    return fixture


@pytest.fixture
async def other_ws(
    db_session: AsyncSession, hasher: PasswordHasherService, api: AsyncClient
) -> WorkspaceFixture:
    """A second tenant, for the isolation tests."""
    fixture = await build_workspace(
        db_session, hasher, name="Other Gate Co", owner_email="owner@othergate.example"
    )
    await login(api, fixture.owner)
    return fixture


async def _consent_field(api: AsyncClient, ws: WorkspaceFixture, label: str = "Consent") -> dict:
    response = await api.post(
        ws.path("/settings/lead-fields"),
        headers=ws.owner.auth,
        json={"label": label, "field_type": "CHECKBOX"},
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def _lead(api: AsyncClient, ws: WorkspaceFixture, **values: Any) -> dict:
    response = await api.post(
        ws.path("/leads"),
        headers=ws.owner.auth,
        json={"values": {"name": "Rahul", "phone": PHONE, **values}},
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def _window_around_now(ws: WorkspaceFixture, *, containing: bool) -> dict[str, Any]:
    """A window that definitely does, or definitely does not, contain now.

    Built from the workspace's own clock rather than written as literal hours,
    so these tests are not quietly timezone- or time-of-day-dependent. The
    arithmetic is modulo 24h, and `CallingWindow` handles the wrap, so a run
    at 23:30 behaves exactly like one at noon.
    """
    local = workspace_now(ws.workspace)
    if containing:
        start, end = local - dt.timedelta(hours=1), local + dt.timedelta(hours=1)
    else:
        start, end = local + dt.timedelta(hours=2), local + dt.timedelta(hours=3)
    return {"start": f"{start:%H:%M}", "end": f"{end:%H:%M}"}


async def _trigger(api: AsyncClient, ws: WorkspaceFixture, lead: dict) -> Any:
    return await api.post(
        ws.path("/voice/calls"), headers=ws.owner.auth, json={"lead_id": lead["id"]}
    )


# --- absent means off --------------------------------------------------------


@pytest.mark.integration
async def test_nothing_is_configured_by_default(api: AsyncClient, ws: WorkspaceFixture) -> None:
    response = await api.get(ws.path(PATH), headers=ws.owner.auth)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["consent_field"] is None
    assert body["window"] is None
    # The timezone is echoed, because a window means nothing without it.
    assert body["timezone"] == ws.workspace.timezone


@pytest.mark.integration
async def test_an_unconfigured_workspace_still_places_calls(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """Every workspace that exists today. The gate must be opt-in."""
    lead = await _lead(api, ws)
    response = await _trigger(api, ws, lead)
    assert response.status_code == 200, response.text
    assert bolna.calls, "Bolna should have been asked to dial"


# --- configuring the gate ----------------------------------------------------


@pytest.mark.integration
async def test_the_gate_is_stored_and_read_back(
    api: AsyncClient, db_session: AsyncSession, ws: WorkspaceFixture
) -> None:
    field = await _consent_field(api, ws)
    put = await api.put(
        ws.path(PATH),
        headers=ws.owner.auth,
        json={
            "consent_field_id": field["id"],
            "window": {"start": "09:00", "end": "20:00", "weekdays": [0, 1, 2, 3, 4]},
        },
    )
    assert put.status_code == 200, put.text
    body = put.json()
    assert body["consent_field"]["id"] == field["id"]
    assert body["consent_field"]["label"] == "Consent"
    assert body["window"] == {"start": "09:00:00", "end": "20:00:00", "weekdays": [0, 1, 2, 3, 4]}

    got = await api.get(ws.path(PATH), headers=ws.owner.auth)
    assert got.json() == body

    await db_session.refresh(ws.workspace)
    stored = dict(ws.workspace.settings or {})
    assert stored[VOICE_CALL_ELIGIBILITY]["consent_field_id"] == field["id"]


@pytest.mark.integration
async def test_the_response_never_carries_a_leads_consent_value(
    api: AsyncClient, ws: WorkspaceFixture
) -> None:
    """The setting describes a field, not anybody's answer."""
    field = await _consent_field(api, ws)
    await api.put(ws.path(PATH), headers=ws.owner.auth, json={"consent_field_id": field["id"]})
    body = (await api.get(ws.path(PATH), headers=ws.owner.auth)).json()
    assert set(body["consent_field"]) == {"id", "key", "label"}


@pytest.mark.integration
async def test_unrelated_settings_survive(
    api: AsyncClient, db_session: AsyncSession, ws: WorkspaceFixture
) -> None:
    ws.workspace.settings = {"something_else": {"kept": True}}
    await db_session.commit()
    field = await _consent_field(api, ws)

    await api.put(ws.path(PATH), headers=ws.owner.auth, json={"consent_field_id": field["id"]})
    await db_session.refresh(ws.workspace)
    assert ws.workspace.settings["something_else"] == {"kept": True}

    await api.delete(ws.path(PATH), headers=ws.owner.auth)
    await db_session.refresh(ws.workspace)
    assert VOICE_CALL_ELIGIBILITY not in ws.workspace.settings
    assert ws.workspace.settings["something_else"] == {"kept": True}


@pytest.mark.integration
async def test_an_empty_window_is_refused_at_write_time(
    api: AsyncClient, ws: WorkspaceFixture
) -> None:
    """ "09:00 to 09:00" would refuse every call around the clock."""
    response = await api.put(
        ws.path(PATH),
        headers=ws.owner.auth,
        json={"window": {"start": "09:00", "end": "09:00"}},
    )
    assert response.status_code == 422, response.text


@pytest.mark.integration
async def test_a_hidden_consent_field_is_refused_at_write_time(
    api: AsyncClient, ws: WorkspaceFixture
) -> None:
    """Saving it would block every call; say so now rather than at 9am."""
    field = await _consent_field(api, ws)
    hide = await api.post(
        ws.path(f"/settings/lead-fields/{field['id']}/hide"), headers=ws.owner.auth
    )
    assert hide.status_code == 200, hide.text

    response = await api.put(
        ws.path(PATH), headers=ws.owner.auth, json={"consent_field_id": field["id"]}
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "consent_field_hidden"


# --- cross-workspace isolation ----------------------------------------------


@pytest.mark.integration
async def test_another_workspaces_field_is_a_404(
    api: AsyncClient, ws: WorkspaceFixture, other_ws: WorkspaceFixture
) -> None:
    """Indistinguishable from a field that never existed."""
    theirs = await _consent_field(api, other_ws, label="Their Consent")
    await login(api, ws.owner)

    response = await api.put(
        ws.path(PATH), headers=ws.owner.auth, json={"consent_field_id": theirs["id"]}
    )
    assert response.status_code == 404, response.text


@pytest.mark.integration
async def test_one_workspaces_gate_does_not_bind_another(
    api: AsyncClient, ws: WorkspaceFixture, other_ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """A settings namespace is per workspace, like everything else."""
    field = await _consent_field(api, ws)
    await api.put(
        ws.path(PATH),
        headers=ws.owner.auth,
        json={
            "consent_field_id": field["id"],
            "window": await _window_around_now(ws, containing=False),
        },
    )

    await login(api, other_ws.owner)
    lead = await _lead(api, other_ws)
    response = await _trigger(api, other_ws, lead)
    assert response.status_code == 200, response.text


@pytest.mark.integration
async def test_a_caller_cannot_read_or_change_the_gate_but_is_bound_by_it(
    api: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasherService,
    ws: WorkspaceFixture,
    bolna: RecordingBolnaClient,
) -> None:
    """The arrangement the gate exists for.

    A telecaller holds `calling.log_calls`, so they can place AI calls — and
    not `automations.manage_webhooks`, so they can neither see the consent
    setting nor switch it off. A compliance boundary the bound party can lift
    is not a boundary.
    """
    field = await _consent_field(api, ws)
    await api.put(ws.path(PATH), headers=ws.owner.auth, json={"consent_field_id": field["id"]})
    lead = await _lead(api, ws)

    rep = await add_member(
        db_session, hasher, ws, key="rep", email="rep@consent.example", template_name="Caller"
    )
    await login(api, rep)

    assert (await api.get(ws.path(PATH), headers=rep.auth)).status_code == 403
    assert (await api.delete(ws.path(PATH), headers=rep.auth)).status_code == 403

    refused = await api.post(
        ws.path("/voice/calls"), headers=rep.auth, json={"lead_id": lead["id"]}
    )
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"]["code"] == "consent_missing"
    assert not bolna.calls


# --- the gate, on the call path ---------------------------------------------


@pytest.mark.integration
async def test_a_lead_without_consent_is_not_called(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    field = await _consent_field(api, ws)
    await api.put(ws.path(PATH), headers=ws.owner.auth, json={"consent_field_id": field["id"]})

    lead = await _lead(api, ws)
    response = await _trigger(api, ws, lead)

    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "consent_missing"
    # The important assertion in this file: nothing rang.
    assert not bolna.calls


@pytest.mark.integration
async def test_a_lead_with_consent_is_called(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    field = await _consent_field(api, ws)
    await api.put(ws.path(PATH), headers=ws.owner.auth, json={"consent_field_id": field["id"]})

    lead = await _lead(api, ws, **{field["key"]: True})
    response = await _trigger(api, ws, lead)

    assert response.status_code == 200, response.text
    assert bolna.calls


@pytest.mark.integration
async def test_consent_withdrawn_stops_the_next_call(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """The gate reads the lead's current value, not the value at intake."""
    field = await _consent_field(api, ws)
    await api.put(ws.path(PATH), headers=ws.owner.auth, json={"consent_field_id": field["id"]})
    lead = await _lead(api, ws, **{field["key"]: True})
    assert (await _trigger(api, ws, lead)).status_code == 200

    patched = await api.patch(
        ws.path(f"/leads/{lead['id']}"),
        headers=ws.owner.auth,
        json={"values": {field["key"]: False}},
    )
    assert patched.status_code == 200, patched.text

    response = await _trigger(api, ws, lead)
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "consent_missing"


@pytest.mark.integration
async def test_a_deleted_consent_field_fails_closed(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """A broken gate is a closed gate. The whole point of the design.

    Hiding the field after the setting was saved is the realistic version of
    this: the write-time check cannot stop it, so the call-time check must.
    """
    field = await _consent_field(api, ws)
    await api.put(ws.path(PATH), headers=ws.owner.auth, json={"consent_field_id": field["id"]})
    lead = await _lead(api, ws, **{field["key"]: True})

    hide = await api.post(
        ws.path(f"/settings/lead-fields/{field['id']}/hide"), headers=ws.owner.auth
    )
    assert hide.status_code == 200, hide.text

    response = await _trigger(api, ws, lead)
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "consent_field_missing"
    assert not bolna.calls


@pytest.mark.integration
async def test_outside_the_calling_window_nothing_is_dialled(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    await api.put(
        ws.path(PATH),
        headers=ws.owner.auth,
        json={"window": await _window_around_now(ws, containing=False)},
    )
    lead = await _lead(api, ws)
    response = await _trigger(api, ws, lead)

    assert response.status_code == 403, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "outside_calling_window"
    # The operator is told the hours and whose hours they are.
    assert ws.workspace.timezone in detail["message"]
    assert not bolna.calls


@pytest.mark.integration
async def test_inside_the_calling_window_the_call_goes_through(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    await api.put(
        ws.path(PATH),
        headers=ws.owner.auth,
        json={"window": await _window_around_now(ws, containing=True)},
    )
    lead = await _lead(api, ws)
    assert (await _trigger(api, ws, lead)).status_code == 200
    assert bolna.calls


@pytest.mark.integration
async def test_clearing_the_gate_restores_calling(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    field = await _consent_field(api, ws)
    await api.put(ws.path(PATH), headers=ws.owner.auth, json={"consent_field_id": field["id"]})
    lead = await _lead(api, ws)
    assert (await _trigger(api, ws, lead)).status_code == 403

    deleted = await api.delete(ws.path(PATH), headers=ws.owner.auth)
    assert deleted.status_code == 204, deleted.text

    assert (await _trigger(api, ws, lead)).status_code == 200
    assert bolna.calls
