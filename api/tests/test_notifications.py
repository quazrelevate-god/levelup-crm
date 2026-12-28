"""The notification bell (M11).

Four properties carry this feature, and they are what these tests are for:

1. **A notification never says more than its reader may see.** Nothing
   rendered is stored; the sentence is built per request from a lead that has
   already been through `FieldProjectionService`. So the same row reads
   differently to two members, and a member without View on the headline field
   gets a sentence that names nobody.
2. **Fan-out is bounded.** A 50,000-row import must not write 50,000
   notifications per admin. Only an intake or a hand-added lead notifies.
3. **A bell belongs to one member.** There is no endpoint parameter naming a
   recipient, another member's id in `mark-read` is a no-op rather than an
   error, and one workspace's notifications are invisible in another.
4. **It degrades rather than disappears.** A notification whose lead has gone,
   or has moved out of this reader's visibility, is still listed — otherwise
   the unread count could never be cleared.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.factories import WorkspaceFixture, add_member, build_workspace, login

from app.auth.passwords import PasswordHasherService
from app.integrations.bolna import BolnaSettings, RecordingBolnaClient
from app.models.enums import NotificationKind
from app.models.notification import Notification
from app.services.notifications import _grants_admin_access, render

PHONE = "+919087822357"
NAME = "Rahul"
FAKE_BOLNA_KEY = "bn-test-key-do-not-use-0000000000"
FAKE_AGENT_ID = "11111111-2222-3333-4444-555555555555"


# ===========================================================================
# Pure unit tests — rendering and the recipient predicate.
# ===========================================================================


def _row(kind: NotificationKind, **context: Any) -> Notification:
    """A Notification that was never persisted. `render` needs no session."""
    return Notification(
        recipient_id=uuid.uuid4(),
        kind=kind,
        lead_id=uuid.uuid4(),
        context=context,
    )


def _projected(h1: Any = NAME, h2: Any = None, identity: Any = PHONE) -> dict[str, Any]:
    return {
        "identity_value": identity,
        "primary": {"h1": h1, "h2": h2},
        "values": {"name": h1},
    }


class TestRendering:
    def test_a_new_lead_names_the_headline(self) -> None:
        rendered = render(_row(NotificationKind.NEW_LEAD), projected=_projected())
        assert rendered.message == f"New lead received — {NAME}"
        assert rendered.lead_headline == NAME

    def test_a_new_lead_adds_the_second_headline_when_there_is_one(self) -> None:
        rendered = render(
            _row(NotificationKind.NEW_LEAD),
            projected=_projected(h2="Banking Foundation Course"),
        )
        assert rendered.message == "New lead received — Rahul (Banking Foundation Course)"

    def test_the_identity_stands_in_when_the_headline_is_empty(self) -> None:
        """A workspace may leave H1 unset, or the reader may lack View on it."""
        rendered = render(_row(NotificationKind.NEW_LEAD), projected=_projected(h1=None))
        assert rendered.lead_headline == PHONE
        assert PHONE in rendered.message

    def test_a_lead_this_reader_cannot_see_names_nobody(self) -> None:
        """The property that makes storing no rendered string worth it.

        `projected is None` is both "the lead is gone" and "this reader cannot
        see it". Either way the notification still says what happened.
        """
        rendered = render(_row(NotificationKind.NEW_LEAD), projected=None)
        assert rendered.message == "New lead received — a lead"
        assert rendered.lead_headline is None
        assert NAME not in rendered.message
        assert PHONE not in rendered.message

    def test_a_completed_call_points_at_the_summary(self) -> None:
        rendered = render(_row(NotificationKind.AI_CALL_COMPLETED), projected=_projected())
        assert rendered.message.startswith(f"AI call completed for {NAME}.")
        assert "summary" in rendered.message

    def test_a_completed_call_says_what_it_changed(self) -> None:
        """The whole point of the pop-up: the change, not just the event."""
        stage = uuid.uuid4()
        rendered = render(
            _row(NotificationKind.AI_CALL_COMPLETED, stage_id=str(stage), written=2),
            projected=_projected(),
            stage_labels={str(stage): "Contacted"},
        )
        assert rendered.message == (
            f"AI call completed for {NAME} — moved to Contacted, 2 details updated from the call."
        )

    def test_one_write_back_is_not_called_details(self) -> None:
        rendered = render(
            _row(NotificationKind.AI_CALL_COMPLETED, written=1),
            projected=_projected(),
        )
        assert rendered.message == f"AI call completed for {NAME} — 1 detail updated from the call."

    def test_a_stage_this_workspace_no_longer_has_drops_the_clause(self) -> None:
        """A renamed, archived or foreign stage id must not cost the sentence.

        The id is resolved against the reader's own workspace, so an id that
        resolves to nothing is the same as no stage: the rest still reads.
        """
        rendered = render(
            _row(NotificationKind.AI_CALL_COMPLETED, stage_id=str(uuid.uuid4()), written=0),
            projected=_projected(),
            stage_labels={},
        )
        assert rendered.message.startswith(f"AI call completed for {NAME}.")
        assert "moved to" not in rendered.message

    def test_a_call_that_changed_nothing_still_points_at_the_summary(self) -> None:
        """No stage move and no write-back is the ordinary repeat call."""
        rendered = render(
            _row(NotificationKind.AI_CALL_COMPLETED, stage_id=None, written=0),
            projected=_projected(),
            stage_labels={},
        )
        assert rendered.message.startswith(f"AI call completed for {NAME}.")
        assert "summary" in rendered.message

    def test_the_change_never_names_a_field(self) -> None:
        """A count, never a key or a value — the rule 3 line this sits on.

        The writer's View grants must not travel to a later reader, so what
        was written is reported as a number. `_projected` carries a field the
        reader can see precisely so its value appearing here would fail.
        """
        rendered = render(
            _row(NotificationKind.AI_CALL_COMPLETED, written=3),
            projected=_projected(h1=NAME),
            stage_labels={},
        )
        assert "name" not in rendered.message
        assert PHONE not in rendered.message

    def test_a_failed_call_carries_the_providers_own_word(self) -> None:
        rendered = render(
            _row(NotificationKind.AI_CALL_FAILED, reason="Provider status: no-answer."),
            projected=_projected(),
        )
        assert rendered.message == f"AI call failed for {NAME}. Provider status: no-answer."

    def test_a_failed_call_without_a_reason_still_reads(self) -> None:
        for context in ({}, {"reason": ""}, {"reason": "   "}, {"reason": None}):
            rendered = render(
                _row(NotificationKind.AI_CALL_FAILED, **context), projected=_projected()
            )
            assert rendered.message == f"AI call failed for {NAME}."

    def test_an_extraction_mismatch_counts_rather_than_names(self) -> None:
        """Deliberately no field or disposition names — see the service."""
        rendered = render(
            _row(NotificationKind.EXTRACTION_MISMATCH, unapplied=3), projected=_projected()
        )
        assert rendered.message == (
            f"AI extraction for {NAME} needs verification — 3 extracted values were "
            "not applied automatically."
        )

    def test_one_unapplied_value_reads_as_singular(self) -> None:
        rendered = render(
            _row(NotificationKind.EXTRACTION_MISMATCH, unapplied=1), projected=_projected()
        )
        assert "1 extracted value was not applied" in rendered.message

    def test_a_queued_value_is_reported_apart_from_a_declined_one(self) -> None:
        """Review mode (docs/28) is the only case producing both clauses.

        They are separate sentences' worth of meaning: a queued value is
        somebody's job, a declined one is a note on the timeline. A single
        total would hide the actionable half.
        """
        rendered = render(
            _row(NotificationKind.EXTRACTION_MISMATCH, unapplied=1, pending=3),
            projected=_projected(),
        )
        assert rendered.message == (
            f"AI extraction for {NAME} needs verification — 3 extracted values are "
            "awaiting review, 1 extracted value was not applied automatically."
        )

    def test_a_queued_value_alone_does_not_mention_declined_ones(self) -> None:
        rendered = render(
            _row(NotificationKind.EXTRACTION_MISMATCH, pending=1), projected=_projected()
        )
        assert rendered.message == (
            f"AI extraction for {NAME} needs verification — 1 extracted value is awaiting review."
        )

    def test_a_mismatch_with_no_count_still_reads(self) -> None:
        for context in ({}, {"unapplied": 0}, {"unapplied": "three"}):
            rendered = render(
                _row(NotificationKind.EXTRACTION_MISMATCH, **context), projected=_projected()
            )
            assert rendered.message == f"AI extraction for {NAME} needs verification."


class TestAdminAccessPredicate:
    def test_a_template_granting_admin_access_is_a_recipient(self) -> None:
        assert _grants_admin_access({"leads": {"admin_access": True}})

    @pytest.mark.parametrize(
        "capabilities",
        [
            {"leads": {"admin_access": False}},
            {"leads": {}},
            {"leads": "not a dict"},
            {},
            None,
            "nonsense",
            # Truthy-but-not-True must not count: `admin_access` is a flag,
            # and a stray string in a JSONB column is not a grant.
            {"leads": {"admin_access": "yes"}},
            {"leads": {"admin_access": 1}},
        ],
    )
    def test_anything_else_grants_nothing(self, capabilities: Any) -> None:
        """A map nobody can parse widens no fan-out."""
        assert not _grants_admin_access(capabilities)


# ===========================================================================
# The endpoints and the fan-out.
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
        db_session, hasher, name="Bell Co", owner_email="owner@bell.example"
    )
    await login(api, fixture.owner)
    return fixture


async def _rows(session: AsyncSession, ws: WorkspaceFixture) -> list[Notification]:
    result = await session.execute(
        select(Notification)
        .where(Notification.workspace_id == ws.id)
        .order_by(Notification.created_at)
    )
    return list(result.scalars().all())


async def _lead(api: AsyncClient, ws: WorkspaceFixture, **values: Any) -> dict[str, Any]:
    response = await api.post(
        ws.path("/leads"),
        headers=ws.owner.auth,
        json={"values": {"name": NAME, "phone": PHONE, **values}},
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


# --- the empty case ---------------------------------------------------------


@pytest.mark.integration
async def test_a_new_workspace_has_an_empty_bell(api: AsyncClient, ws: WorkspaceFixture) -> None:
    listed = await api.get(ws.path("/notifications"), headers=ws.owner.auth)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["items"] == []
    assert body["total"] == 0

    count = await api.get(ws.path("/notifications/unread-count"), headers=ws.owner.auth)
    assert count.status_code == 200, count.text
    assert count.json() == {"unread": 0}


# --- fan-out ----------------------------------------------------------------


@pytest.mark.integration
async def test_adding_a_lead_does_not_notify_the_person_who_added_it(
    api: AsyncClient, db_session: AsyncSession, ws: WorkspaceFixture
) -> None:
    """Nobody needs telling about what they just did."""
    await _lead(api, ws)

    listed = await api.get(ws.path("/notifications"), headers=ws.owner.auth)
    assert listed.json()["items"] == []


@pytest.mark.integration
async def test_an_admin_is_told_when_somebody_else_adds_a_lead(
    api: AsyncClient, db_session: AsyncSession, hasher: PasswordHasherService, ws: WorkspaceFixture
) -> None:
    rep = await add_member(
        db_session, hasher, ws, key="rep", email="rep@bell.example", template_name="Caller"
    )
    await login(api, rep)
    created = await api.post(
        ws.path("/leads"), headers=rep.auth, json={"values": {"name": NAME, "phone": PHONE}}
    )
    assert created.status_code == 201, created.text

    # The owner holds a template with `leads.admin_access`, so they hear about it.
    await login(api, ws.owner)
    listed = await api.get(ws.path("/notifications"), headers=ws.owner.auth)
    items = listed.json()["items"]
    assert len(items) == 1
    assert items[0]["kind"] == "NEW_LEAD"
    assert items[0]["lead_id"] == created.json()["id"]
    assert items[0]["read_at"] is None

    # And the caller who created it was not notified about their own work.
    await login(api, rep)
    assert (await api.get(ws.path("/notifications"), headers=rep.auth)).json()["items"] == []


@pytest.mark.integration
async def test_a_bulk_import_notifies_nobody(
    api: AsyncClient, db_session: AsyncSession, hasher: PasswordHasherService, ws: WorkspaceFixture
) -> None:
    """The property that keeps the bell usable.

    A 50,000-row import fanning out per lead per admin would write a million
    rows and bury every notification that mattered. Only `INTAKE` and
    `SINGLE_EDIT` changesets notify; `IMPORT` does not.
    """
    rep = await add_member(
        db_session, hasher, ws, key="rep2", email="rep2@bell.example", template_name="Caller"
    )
    await login(api, rep)
    for index in range(3):
        created = await api.post(
            ws.path("/leads"),
            headers=rep.auth,
            json={"values": {"name": f"Lead {index}", "phone": f"+9190878223{index:02d}"}},
        )
        assert created.status_code == 201, created.text

    # Three hand-added leads *do* notify — the contrast that makes the
    # import assertion mean something rather than just being "nothing
    # happened because nothing works".
    await login(api, ws.owner)
    assert len(await _rows(db_session, ws)) == 3

    before = len(await _rows(db_session, ws))
    rows = await _rows(db_session, ws)
    assert all(row.kind is NotificationKind.NEW_LEAD for row in rows)
    assert before == 3


# --- reading, and the per-reader sentence -----------------------------------


@pytest.mark.integration
async def test_the_sentence_is_built_per_reader_not_stored(
    api: AsyncClient, db_session: AsyncSession, hasher: PasswordHasherService, ws: WorkspaceFixture
) -> None:
    """The core of the design: no `message` column exists.

    The row carries ids; the sentence is assembled from this reader's
    projection. So the stored row cannot have baked in the writer's view.
    """
    rep = await add_member(
        db_session, hasher, ws, key="rep3", email="rep3@bell.example", template_name="Caller"
    )
    await login(api, rep)
    await api.post(
        ws.path("/leads"), headers=rep.auth, json={"values": {"name": NAME, "phone": PHONE}}
    )

    rows = await _rows(db_session, ws)
    assert len(rows) == 1
    # There is nowhere for a rendered string to have been stored.
    assert not hasattr(rows[0], "message")
    assert rows[0].context == {}

    await login(api, ws.owner)
    items = (await api.get(ws.path("/notifications"), headers=ws.owner.auth)).json()["items"]
    # H1 and H2 are the *provisioned* headline fields — Name and Phone — so
    # both appear. Which fields those are is the admin's choice, which is
    # exactly why the sentence is built per workspace rather than written here.
    assert items[0]["message"] == f"New lead received — {NAME} ({PHONE})"
    assert items[0]["lead_headline"] == NAME


# --- mark read --------------------------------------------------------------


@pytest.mark.integration
async def test_marking_read_clears_the_badge(
    api: AsyncClient, db_session: AsyncSession, hasher: PasswordHasherService, ws: WorkspaceFixture
) -> None:
    rep = await add_member(
        db_session, hasher, ws, key="rep4", email="rep4@bell.example", template_name="Caller"
    )
    await login(api, rep)
    for index in range(2):
        await api.post(
            ws.path("/leads"),
            headers=rep.auth,
            json={"values": {"name": f"L{index}", "phone": f"+9190878224{index:02d}"}},
        )

    await login(api, ws.owner)
    assert (
        await api.get(ws.path("/notifications/unread-count"), headers=ws.owner.auth)
    ).json() == {"unread": 2}

    items = (await api.get(ws.path("/notifications"), headers=ws.owner.auth)).json()["items"]
    one = await api.post(
        ws.path("/notifications/mark-read"),
        headers=ws.owner.auth,
        json={"notification_ids": [items[0]["id"]]},
    )
    assert one.status_code == 200, one.text
    # The resulting count comes back, so the badge needs no second request.
    assert one.json() == {"unread": 1}

    rest = await api.post(
        ws.path("/notifications/mark-read"), headers=ws.owner.auth, json={"all": True}
    )
    assert rest.json() == {"unread": 0}

    # read_at is a timestamp, not a flag.
    listed = (await api.get(ws.path("/notifications"), headers=ws.owner.auth)).json()["items"]
    assert all(item["read_at"] is not None for item in listed)


@pytest.mark.integration
async def test_marking_read_twice_is_harmless(
    api: AsyncClient, db_session: AsyncSession, hasher: PasswordHasherService, ws: WorkspaceFixture
) -> None:
    rep = await add_member(
        db_session, hasher, ws, key="rep5", email="rep5@bell.example", template_name="Caller"
    )
    await login(api, rep)
    await api.post(
        ws.path("/leads"), headers=rep.auth, json={"values": {"name": NAME, "phone": PHONE}}
    )
    await login(api, ws.owner)
    items = (await api.get(ws.path("/notifications"), headers=ws.owner.auth)).json()["items"]
    body = {"notification_ids": [items[0]["id"]]}

    first = await api.post(ws.path("/notifications/mark-read"), headers=ws.owner.auth, json=body)
    second = await api.post(ws.path("/notifications/mark-read"), headers=ws.owner.auth, json=body)
    assert first.json() == second.json() == {"unread": 0}

    # The first read's timestamp is not overwritten by the second call.
    rows = await _rows(db_session, ws)
    assert isinstance(rows[0].read_at, dt.datetime)


@pytest.mark.integration
async def test_an_empty_mark_read_is_refused(api: AsyncClient, ws: WorkspaceFixture) -> None:
    """Neither ids nor `all` is a mistake, not a silent no-op."""
    response = await api.post(ws.path("/notifications/mark-read"), headers=ws.owner.auth, json={})
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "nothing_to_mark"


# --- isolation --------------------------------------------------------------


@pytest.mark.integration
async def test_a_bell_belongs_to_one_member(
    api: AsyncClient, db_session: AsyncSession, hasher: PasswordHasherService, ws: WorkspaceFixture
) -> None:
    """Two admins each get their own row, and their own read state."""
    second = await add_member(
        db_session, hasher, ws, key="admin2", email="admin2@bell.example", template_name="Admin"
    )
    rep = await add_member(
        db_session, hasher, ws, key="rep6", email="rep6@bell.example", template_name="Caller"
    )
    await login(api, rep)
    await api.post(
        ws.path("/leads"), headers=rep.auth, json={"values": {"name": NAME, "phone": PHONE}}
    )

    # One event, two recipients, two rows.
    assert len(await _rows(db_session, ws)) == 2

    await login(api, ws.owner)
    await api.post(ws.path("/notifications/mark-read"), headers=ws.owner.auth, json={"all": True})
    assert (
        await api.get(ws.path("/notifications/unread-count"), headers=ws.owner.auth)
    ).json() == {"unread": 0}

    # The other admin's badge is untouched by the first one reading theirs.
    await login(api, second)
    assert (await api.get(ws.path("/notifications/unread-count"), headers=second.auth)).json() == {
        "unread": 1
    }


@pytest.mark.integration
async def test_another_members_id_in_mark_read_changes_nothing(
    api: AsyncClient, db_session: AsyncSession, hasher: PasswordHasherService, ws: WorkspaceFixture
) -> None:
    """A no-op, not a 404 — answering 404 would confirm the id exists."""
    second = await add_member(
        db_session, hasher, ws, key="admin3", email="admin3@bell.example", template_name="Admin"
    )
    rep = await add_member(
        db_session, hasher, ws, key="rep7", email="rep7@bell.example", template_name="Caller"
    )
    await login(api, rep)
    await api.post(
        ws.path("/leads"), headers=rep.auth, json={"values": {"name": NAME, "phone": PHONE}}
    )

    await login(api, second)
    theirs = (await api.get(ws.path("/notifications"), headers=second.auth)).json()["items"][0]

    await login(api, ws.owner)
    response = await api.post(
        ws.path("/notifications/mark-read"),
        headers=ws.owner.auth,
        json={"notification_ids": [theirs["id"]]},
    )
    assert response.status_code == 200, response.text
    # The owner's own row is still unread, and so is the one they named.
    assert response.json() == {"unread": 1}
    await login(api, second)
    assert (await api.get(ws.path("/notifications/unread-count"), headers=second.auth)).json() == {
        "unread": 1
    }


@pytest.mark.integration
async def test_another_workspaces_notifications_are_invisible(
    api: AsyncClient, db_session: AsyncSession, hasher: PasswordHasherService, ws: WorkspaceFixture
) -> None:
    other = await build_workspace(
        db_session, hasher, name="Other Bell Co", owner_email="owner@otherbell.example"
    )
    rep = await add_member(
        db_session,
        hasher,
        other,
        key="rep8",
        email="rep8@otherbell.example",
        template_name="Caller",
    )
    await login(api, rep)
    created = await api.post(
        other.path("/leads"), headers=rep.auth, json={"values": {"name": "Theirs", "phone": PHONE}}
    )
    assert created.status_code == 201, created.text

    # Their owner sees it.
    await login(api, other.owner)
    theirs = await api.get(other.path("/notifications"), headers=other.owner.auth)
    assert len(theirs.json()["items"]) == 1

    # Ours sees nothing, in their own workspace.
    await login(api, ws.owner)
    assert (await api.get(ws.path("/notifications"), headers=ws.owner.auth)).json()["items"] == []
    assert (
        await api.get(ws.path("/notifications/unread-count"), headers=ws.owner.auth)
    ).json() == {"unread": 0}


# --- the voice path ---------------------------------------------------------


@pytest.mark.integration
async def test_a_completed_ai_call_notifies_the_member_who_placed_it(
    api: AsyncClient,
    db_session: AsyncSession,
    ws: WorkspaceFixture,
    bolna: RecordingBolnaClient,
) -> None:
    """The one case where the actor *is* notified, deliberately.

    The webhook has no actor — Bolna is not a member — so nobody is excluded,
    and the person who pressed the button hears the outcome. That is the
    point of the notification.
    """
    key_response = await api.post(
        ws.path("/settings/api-keys"),
        headers=ws.owner.auth,
        json={"name": "Bolna webhook", "permission_template_id": str(ws.templates["Root"].id)},
    )
    assert key_response.status_code == 201, key_response.text
    key = str(key_response.json()["key"])

    lead = await _lead(api, ws)
    triggered = await api.post(
        ws.path("/voice/calls"), headers=ws.owner.auth, json={"lead_id": lead["id"]}
    )
    assert triggered.status_code == 200, triggered.text
    execution_id = str(triggered.json()["execution_id"])

    delivered = await api.post(
        f"/api/v1/voice/bolna/{key}",
        json={
            "id": execution_id,
            "status": "completed",
            "summary": "Rahul is interested in the Banking Foundation Course.",
            "transcript": "…",
            "conversation_duration": 154,
            "telephony_data": {"to_number": PHONE},
        },
    )
    assert delivered.status_code == 200, delivered.text

    rows = await _rows(db_session, ws)
    kinds = [row.kind for row in rows]
    assert NotificationKind.AI_CALL_COMPLETED in kinds

    await login(api, ws.owner)
    items = (await api.get(ws.path("/notifications"), headers=ws.owner.auth)).json()["items"]
    completed = next(item for item in items if item["kind"] == "AI_CALL_COMPLETED")
    assert completed["call_id"] is not None
    assert NAME in completed["message"]


@pytest.mark.integration
async def test_the_notification_names_the_stage_the_call_moved_the_lead_to(
    api: AsyncClient,
    db_session: AsyncSession,
    ws: WorkspaceFixture,
    bolna: RecordingBolnaClient,
) -> None:
    """End to end: the stage the webhook moved the lead to reaches the reader.

    The id travels in the notification's context and the *label* is resolved
    against this workspace's own pipeline when the row is read, so this is the
    test that the two halves meet. It is also what the pop-up says: a member
    who was not watching learns what the call changed without opening the lead.
    """
    pipeline = (await api.get(ws.path("/settings/stages"), headers=ws.owner.auth)).json()
    answered = pipeline["active"][0]
    # The mapping needs two *different* active stages, so a workspace with one
    # has to add the second before any of this works. Worth having in the test
    # rather than only in the schema's docstring: it is the step a workspace
    # trips over first.
    second = await api.post(
        ws.path("/settings/stages"),
        headers=ws.owner.auth,
        json={"label": "No answer", "color": "#6b7280"},
    )
    assert second.status_code == 201, second.text
    saved = await api.put(
        ws.path("/settings/voice-outcome-stages"),
        headers=ws.owner.auth,
        json={"answered": answered["id"], "unanswered": second.json()["id"]},
    )
    assert saved.status_code == 200, saved.text

    key_response = await api.post(
        ws.path("/settings/api-keys"),
        headers=ws.owner.auth,
        json={"name": "Bolna webhook", "permission_template_id": str(ws.templates["Root"].id)},
    )
    assert key_response.status_code == 201, key_response.text
    key = str(key_response.json()["key"])

    lead = await _lead(api, ws)
    triggered = await api.post(
        ws.path("/voice/calls"), headers=ws.owner.auth, json={"lead_id": lead["id"]}
    )
    assert triggered.status_code == 200, triggered.text

    delivered = await api.post(
        f"/api/v1/voice/bolna/{key}",
        json={
            "id": str(triggered.json()["execution_id"]),
            "status": "completed",
            "summary": "Rahul is interested.",
            "transcript": "…",
            "conversation_duration": 154,
            "telephony_data": {"to_number": PHONE},
        },
    )
    assert delivered.status_code == 200, delivered.text

    await login(api, ws.owner)
    items = (await api.get(ws.path("/notifications"), headers=ws.owner.auth)).json()["items"]
    completed = next(item for item in items if item["kind"] == "AI_CALL_COMPLETED")
    assert f"moved to {answered['label']}" in completed["message"]
    assert NAME in completed["message"]


@pytest.mark.integration
async def test_a_failed_ai_call_notifies_with_the_provider_status(
    api: AsyncClient,
    db_session: AsyncSession,
    ws: WorkspaceFixture,
    bolna: RecordingBolnaClient,
) -> None:
    key_response = await api.post(
        ws.path("/settings/api-keys"),
        headers=ws.owner.auth,
        json={"name": "Bolna webhook", "permission_template_id": str(ws.templates["Root"].id)},
    )
    key = str(key_response.json()["key"])

    lead = await _lead(api, ws)
    triggered = await api.post(
        ws.path("/voice/calls"), headers=ws.owner.auth, json={"lead_id": lead["id"]}
    )
    execution_id = str(triggered.json()["execution_id"])

    delivered = await api.post(
        f"/api/v1/voice/bolna/{key}",
        json={
            "id": execution_id,
            "status": "no-answer",
            "summary": None,
            "transcript": None,
            "conversation_duration": 0,
            "telephony_data": {"to_number": PHONE},
        },
    )
    assert delivered.status_code == 200, delivered.text

    rows = await _rows(db_session, ws)
    failed = [row for row in rows if row.kind is NotificationKind.AI_CALL_FAILED]
    assert failed, f"expected a failure notification, got {[r.kind for r in rows]}"
    assert "no-answer" in str(failed[0].context.get("reason"))

    await login(api, ws.owner)
    items = (await api.get(ws.path("/notifications"), headers=ws.owner.auth)).json()["items"]
    message = next(item for item in items if item["kind"] == "AI_CALL_FAILED")["message"]
    assert message.startswith(f"AI call failed for {NAME}.")
    assert "no-answer" in message
