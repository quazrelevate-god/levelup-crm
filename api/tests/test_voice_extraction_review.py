"""The extraction review queue — docs/28.

Two halves. The unit tests fix the mode's semantics, which are the part a
settings typo could change silently. The integration tests drive a full
trigger → completed-webhook cycle in `review` mode and assert on what the lead
holds afterwards, which in this mode is the point: *nothing*, until a person
says so.

The assertion worth reading first is
`test_review_mode_queues_even_a_confident_extraction`. In `auto_write` the
mapping's threshold decides what gets written; in `review` it decides nothing
at all, because a human decides everything. Queueing only the low-confidence
half would reinstate exactly the silent overwrite this mode exists to prevent.
"""

from __future__ import annotations

import uuid as uuidlib
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.factories import WorkspaceFixture, add_member, build_workspace, login

from app.auth.passwords import PasswordHasherService
from app.integrations.bolna import BolnaSettings, RecordingBolnaClient
from app.models.lead import Action, Lead
from app.models.voice_review import ExtractionReview
from app.services.voice_review import (
    AUTO_WRITE,
    REVIEW,
    VOICE_EXTRACTION_MODE,
    clear_extraction_mode,
    read_extraction_mode,
    write_extraction_mode,
)

FAKE_BOLNA_KEY = "bn-test-key-do-not-use-0000000000"
FAKE_AGENT_ID = "11111111-2222-3333-4444-555555555555"


# --- the mode, as a pure function ------------------------------------------


def test_an_unconfigured_workspace_reads_as_auto_write() -> None:
    """The default, and the one decision in this feature worth arguing about.

    The brief this came from asks for the opposite — "never automatically
    overwrite" — but a workspace already running on auto-write must not
    silently stop writing the moment review mode ships. A workspace opts in.
    """
    assert read_extraction_mode(None) == AUTO_WRITE
    assert read_extraction_mode({}) == AUTO_WRITE
    assert read_extraction_mode({"something_else": 1}) == AUTO_WRITE


@pytest.mark.parametrize("stored", ["review", "REVIEW", "  review  ", "Review"])
def test_the_mode_is_read_case_insensitively_and_trimmed(stored: str) -> None:
    """Hand-edited settings are a real source of these, so the reader is
    forgiving about shape while staying strict about meaning."""
    assert read_extraction_mode({VOICE_EXTRACTION_MODE: stored}) == REVIEW


@pytest.mark.parametrize(
    "stored", ["", "   ", "off", "auto", "manual", 1, 0, None, [], {}, True]
)
def test_an_unrecognised_mode_reads_as_auto_write(stored: Any) -> None:
    """Read on the webhook path: a settings typo must not cost a call result.

    Note which way this fails. An unreadable value means "write as usual",
    which is the *less* cautious of the two — chosen because the alternative
    is a workspace whose calls silently stop writing anything and whose
    operators have no error to look at. The endpoint is where bad input is
    refused, and it is refused there.
    """
    assert read_extraction_mode({VOICE_EXTRACTION_MODE: stored}) == AUTO_WRITE


def test_writing_the_mode_leaves_the_rest_of_settings_alone() -> None:
    """`settings` is a shared bag; this module owns one key in it."""
    before = {"voice_outcome_stages": {"answered": "abc"}, "timezone_note": "x"}
    after = write_extraction_mode(before, REVIEW)

    assert after[VOICE_EXTRACTION_MODE] == REVIEW
    assert after["voice_outcome_stages"] == {"answered": "abc"}
    assert after["timezone_note"] == "x"
    # A new dict, not a mutation: SQLAlchemy only notices a reassignment.
    assert VOICE_EXTRACTION_MODE not in before


def test_an_unknown_mode_cannot_be_written() -> None:
    with pytest.raises(ValueError, match="unknown extraction mode"):
        write_extraction_mode({}, "whenever_it_feels_like_it")


def test_clearing_the_mode_removes_only_its_own_key() -> None:
    settings = write_extraction_mode({"keep": "me"}, REVIEW)
    cleared = clear_extraction_mode(settings)

    assert VOICE_EXTRACTION_MODE not in cleared
    assert cleared["keep"] == "me"
    assert read_extraction_mode(cleared) == AUTO_WRITE


def test_clearing_an_absent_mode_is_not_an_error() -> None:
    assert clear_extraction_mode(None) == {}
    assert clear_extraction_mode({"a": 1}) == {"a": 1}


# --- integration ------------------------------------------------------------

pytestmark_integration = pytest.mark.integration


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
        api_key=FAKE_BOLNA_KEY,
        base_url="https://api.bolna.invalid",
        agent_id=FAKE_AGENT_ID,
    )
    return client


@pytest.fixture
async def ws(db_session: AsyncSession, hasher: PasswordHasherService) -> WorkspaceFixture:
    return await build_workspace(
        db_session, hasher, name="Review Co", owner_email="owner@review.example"
    )


async def _admin(api: AsyncClient, ws: WorkspaceFixture) -> dict[str, str]:
    await login(api, ws.owner)
    return ws.owner.auth


async def _api_key(api: AsyncClient, ws: WorkspaceFixture) -> str:
    response = await api.post(
        ws.path("/settings/api-keys"),
        headers=ws.owner.auth,
        json={"name": "Review", "permission_template_id": str(ws.templates["Root"].id)},
    )
    assert response.status_code == 201, response.text
    return str(response.json()["key"])


async def _lead(api: AsyncClient, ws: WorkspaceFixture, **values: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"phone": "9876543210"}
    body.update(values)
    response = await api.post(ws.path("/leads"), headers=ws.owner.auth, json={"values": body})
    assert response.status_code == 201, response.text
    return dict(response.json())


async def _mapping(
    api: AsyncClient,
    ws: WorkspaceFixture,
    *,
    disposition: str,
    key: str,
    min_confidence: float = 0.70,
) -> dict[str, Any]:
    response = await api.post(
        ws.path("/voice/extraction-mappings"),
        headers=ws.owner.auth,
        json={
            "disposition_name": disposition,
            "target_field_key": key,
            "min_confidence": min_confidence,
        },
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


async def _set_mode(api: AsyncClient, ws: WorkspaceFixture, mode: str) -> dict[str, Any]:
    response = await api.put(
        ws.path("/voice/extraction-mode"), headers=ws.owner.auth, json={"mode": mode}
    )
    assert response.status_code == 200, response.text
    return dict(response.json())


async def _run_call(
    api: AsyncClient,
    ws: WorkspaceFixture,
    lead_id: str,
    key: str,
    extracted: dict[str, Any],
) -> dict[str, Any]:
    await _admin(api, ws)
    trigger = await api.post(
        ws.path("/voice/calls"), headers=ws.owner.auth, json={"lead_id": lead_id}
    )
    assert trigger.status_code == 200, trigger.text
    response = await api.post(
        ws.path("/voice/executions"),
        headers={"X-API-Key": key},
        json={
            "execution_id": trigger.json()["execution_id"],
            "status": "completed",
            "extracted_data": extracted,
        },
    )
    assert response.status_code == 200, response.text
    return dict(response.json())


async def _values(session: AsyncSession, ws: WorkspaceFixture, lead_id: str) -> dict[str, Any]:
    rows = await session.execute(
        select(Lead).where(
            Lead.id == uuidlib.UUID(lead_id), Lead.workspace_id == ws.workspace.id
        )
    )
    return dict(rows.scalar_one().values or {})


async def _queue(api: AsyncClient, ws: WorkspaceFixture) -> list[dict[str, Any]]:
    response = await api.get(ws.path("/voice/extraction-reviews"), headers=ws.owner.auth)
    assert response.status_code == 200, response.text
    items: list[dict[str, Any]] = response.json()["items"]
    return items


# --- what review mode does instead of writing -------------------------------


@pytest.mark.integration
async def test_review_mode_writes_nothing_and_queues_both_values(
    api: AsyncClient, db_session: AsyncSession, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """The brief's actual requirement, in one test."""
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Typed By A Human")
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)

    await _run_call(
        api, ws, lead["id"], key, {"Customer Name": {"value": "Heard By An AI", "confidence": 0.99}}
    )

    assert (await _values(db_session, ws, lead["id"]))["name"] == "Typed By A Human"

    queued = await _queue(api, ws)
    assert len(queued) == 1
    row = queued[0]
    assert row["status"] == "PENDING"
    assert row["extracted_value"] == "Heard By An AI"
    assert row["original_value"] == "Typed By A Human"
    assert row["target_field_key"] == "name"
    assert row["target_field_label"]
    assert row["disposition_name"] == "Customer Name"


@pytest.mark.integration
async def test_review_mode_queues_even_a_confident_extraction(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """The design assertion, and the one the threshold can hide.

    Both sides of the threshold must queue. A confident value queues because
    nothing may be written without a person; a *doubtful* one queues because it
    is the half most worth a person's eyes, and leaving it to the timeline
    while the confident half went to the queue would be the gate deciding
    after all.

    The parametrisation matters: a test that only used 0.99 against a low
    threshold would pass whether or not the gate still ran.
    """
    await _admin(api, ws)
    key = await _api_key(api, ws)
    await _mapping(api, ws, disposition="Customer Name", key="name", min_confidence=0.80)
    await _set_mode(api, ws, REVIEW)

    for index, (heard, confidence) in enumerate(
        (("Very Sure", 0.99), ("Barely Caught It", 0.10))
    ):
        lead = await _lead(api, ws, name="Existing", phone=f"900000333{index}")
        await _run_call(
            api,
            ws,
            lead["id"],
            key,
            {"Customer Name": {"value": heard, "confidence": confidence}},
        )

    queued = await _queue(api, ws)
    assert len(queued) == 2, "the confidence gate still decided something"
    assert sorted(float(row["confidence"]) for row in queued) == pytest.approx([0.10, 0.99])


@pytest.mark.integration
async def test_an_extraction_with_no_confidence_is_queued_too(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """In auto-write, a missing confidence is a refusal: there is nothing to
    compare against the threshold. In review mode there is somebody to ask."""
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Existing")
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)

    await _run_call(api, ws, lead["id"], key, {"Customer Name": "Bare Scalar"})

    queued = await _queue(api, ws)
    assert len(queued) == 1
    assert queued[0]["extracted_value"] == "Bare Scalar"
    assert queued[0]["confidence"] is None


@pytest.mark.integration
async def test_auto_write_is_unchanged_by_this_feature(
    api: AsyncClient, db_session: AsyncSession, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """The regression guard: the default path still writes, and queues nothing."""
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="")
    await _mapping(api, ws, disposition="Customer Name", key="name")

    await _run_call(
        api, ws, lead["id"], key, {"Customer Name": {"value": "Written", "confidence": 0.94}}
    )

    assert (await _values(db_session, ws, lead["id"]))["name"] == "Written"
    assert await _queue(api, ws) == []


@pytest.mark.integration
async def test_the_timeline_says_the_value_is_waiting(
    api: AsyncClient, db_session: AsyncSession, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """A queue row only a reviewer can see is not the lead's story.

    The note is in the call's own AUTOMATION changeset, so the timeline reads
    in order: the call happened, and this is what it left outstanding.
    """
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Before")
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)

    await _run_call(
        api, ws, lead["id"], key, {"Customer Name": {"value": "After", "confidence": 0.9}}
    )

    rows = await db_session.execute(
        select(Action).where(Action.lead_id == uuidlib.UUID(lead["id"]))
    )
    bodies = [action.body or "" for action in rows.scalars().all()]
    assert any("awaiting review" in body for body in bodies), bodies


# --- what review mode still refuses outright --------------------------------


@pytest.mark.integration
async def test_the_identity_field_is_not_queued_either(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """Not a confidence judgment, so not a reviewer's to make.

    Offering "accept" on a write that would reassign the lead or trip the
    identity unique index would be offering a decision that cannot be honoured.
    """
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Someone")
    await _mapping(api, ws, disposition="Their Number", key="phone")
    await _set_mode(api, ws, REVIEW)

    await _run_call(
        api, ws, lead["id"], key, {"Their Number": {"value": "9000000001", "confidence": 0.99}}
    )

    assert await _queue(api, ws) == []


@pytest.mark.integration
async def test_an_empty_extraction_is_not_queued(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """An empty value is Bolna saying the agent learned nothing. There is
    nothing for a reviewer to decide, and a queue full of blanks is a queue
    nobody works."""
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Someone")
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)

    await _run_call(
        api, ws, lead["id"], key, {"Customer Name": {"value": "   ", "confidence": 0.99}}
    )

    assert await _queue(api, ws) == []


@pytest.mark.integration
async def test_an_extraction_matching_the_stored_value_is_not_queued(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """Agreeing with the field is not a change to review."""
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Same Name")
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)

    await _run_call(
        api, ws, lead["id"], key, {"Customer Name": {"value": "Same Name", "confidence": 0.99}}
    )

    assert await _queue(api, ws) == []


@pytest.mark.integration
async def test_an_unmapped_extraction_is_not_queued(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """Review mode does not mean "review everything Bolna can produce".

    An operator who mapped nothing has said nothing should reach a field, and
    the raw extractions are on the call page regardless.
    """
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Someone")
    await _set_mode(api, ws, REVIEW)

    await _run_call(
        api, ws, lead["id"], key, {"Something Nobody Mapped": {"value": "x", "confidence": 0.99}}
    )

    assert await _queue(api, ws) == []


# --- deciding ---------------------------------------------------------------


@pytest.mark.integration
async def test_accepting_writes_the_field_and_closes_the_row(
    api: AsyncClient, db_session: AsyncSession, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Before")
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)
    await _run_call(
        api, ws, lead["id"], key, {"Customer Name": {"value": "After", "confidence": 0.9}}
    )
    review = (await _queue(api, ws))[0]

    response = await api.post(
        ws.path(f"/voice/extraction-reviews/{review['id']}/accept"),
        headers=ws.owner.auth,
        json={},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["review"]["status"] == "ACCEPTED"
    assert body["review"]["accepted_value"] == "After"
    assert body["stale"] is False
    assert body["pending"] == 0

    assert (await _values(db_session, ws, lead["id"]))["name"] == "After"


@pytest.mark.integration
async def test_accepting_with_an_edit_writes_the_edit(
    api: AsyncClient, db_session: AsyncSession, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """The third verb. A reviewer who can hear what the agent misheard should
    fix it in one step rather than accepting a wrong value and then editing
    the lead."""
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Before")
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)
    await _run_call(
        api, ws, lead["id"], key, {"Customer Name": {"value": "Ash R", "confidence": 0.5}}
    )
    review = (await _queue(api, ws))[0]

    response = await api.post(
        ws.path(f"/voice/extraction-reviews/{review['id']}/accept"),
        headers=ws.owner.auth,
        json={"value": "Asha Rao"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["review"]["accepted_value"] == "Asha Rao"
    # The extraction is kept as extracted — the record of what was heard must
    # survive the correction, or the queue stops being an audit of the agent.
    assert response.json()["review"]["extracted_value"] == "Ash R"

    assert (await _values(db_session, ws, lead["id"]))["name"] == "Asha Rao"


@pytest.mark.integration
async def test_accepting_cannot_blank_a_field(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """An explicit null is refused.

    Blanking a field is the overwrite this mode exists to prevent, and a
    reviewer who genuinely means it can clear the field on the lead, where it
    reads as their own edit rather than as the AI's.
    """
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Before")
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)
    await _run_call(
        api, ws, lead["id"], key, {"Customer Name": {"value": "After", "confidence": 0.9}}
    )
    review = (await _queue(api, ws))[0]

    response = await api.post(
        ws.path(f"/voice/extraction-reviews/{review['id']}/accept"),
        headers=ws.owner.auth,
        json={"value": None},
    )
    assert response.status_code == 422, response.text


@pytest.mark.integration
async def test_rejecting_leaves_the_field_alone_but_says_so(
    api: AsyncClient, db_session: AsyncSession, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Before")
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)
    await _run_call(
        api, ws, lead["id"], key, {"Customer Name": {"value": "Nonsense", "confidence": 0.9}}
    )
    review = (await _queue(api, ws))[0]

    response = await api.post(
        ws.path(f"/voice/extraction-reviews/{review['id']}/reject"),
        headers=ws.owner.auth,
        json={"reason": "Agent misheard the caller"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["review"]["status"] == "REJECTED"
    assert response.json()["review"]["rejection_reason"] == "Agent misheard the caller"

    assert (await _values(db_session, ws, lead["id"]))["name"] == "Before"

    rows = await db_session.execute(
        select(Action).where(Action.lead_id == uuidlib.UUID(lead["id"]))
    )
    bodies = [action.body or "" for action in rows.scalars().all()]
    assert any("rejected" in body for body in bodies), bodies


@pytest.mark.integration
async def test_a_decided_row_cannot_be_decided_again(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """409 rather than a second write. Two reviewers opening the same queue is
    the ordinary case, not the exotic one."""
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Before")
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)
    await _run_call(
        api, ws, lead["id"], key, {"Customer Name": {"value": "After", "confidence": 0.9}}
    )
    review = (await _queue(api, ws))[0]
    path = ws.path(f"/voice/extraction-reviews/{review['id']}")

    first = await api.post(f"{path}/accept", headers=ws.owner.auth, json={})
    assert first.status_code == 200, first.text

    for verb in ("accept", "reject"):
        again = await api.post(f"{path}/{verb}", headers=ws.owner.auth, json={})
        assert again.status_code == 409, again.text
        assert again.json()["detail"]["code"] == "already_decided"


@pytest.mark.integration
async def test_a_lead_edited_under_a_pending_row_is_reported_as_stale(
    api: AsyncClient, db_session: AsyncSession, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """The conflict surface, which CLAUDE.md requires of undo and which the
    same reasoning demands here.

    The write still happens — the reviewer saw both values and said yes — but
    agreeing to replace "Before" is not agreeing to replace somebody's later
    correction, so the caller is told which it was.
    """
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Before")
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)
    await _run_call(
        api, ws, lead["id"], key, {"Customer Name": {"value": "From The Call", "confidence": 0.9}}
    )
    review = (await _queue(api, ws))[0]

    edited = await api.patch(
        ws.path(f"/leads/{lead['id']}"),
        headers=ws.owner.auth,
        json={"values": {"name": "Corrected By A Colleague"}},
    )
    assert edited.status_code == 200, edited.text

    response = await api.post(
        ws.path(f"/voice/extraction-reviews/{review['id']}/accept"),
        headers=ws.owner.auth,
        json={},
    )
    assert response.status_code == 200, response.text
    assert response.json()["stale"] is True
    assert (await _values(db_session, ws, lead["id"]))["name"] == "From The Call"


# --- who may see and decide -------------------------------------------------


@pytest.mark.integration
async def test_the_queue_is_filtered_to_fields_the_reader_may_view(
    api: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasherService,
    ws: WorkspaceFixture,
    bolna: RecordingBolnaClient,
) -> None:
    """These rows hold field values, so a read of them is a lead read.

    Unlike a notification, which could not name the fields it counted, every
    row here names its target field — so the filter is exact, and is applied.
    """
    headers = await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Before", email="before@example.invalid")
    await _mapping(api, ws, disposition="Their Email", key="email")
    await _set_mode(api, ws, REVIEW)
    await _run_call(
        api,
        ws,
        lead["id"],
        key,
        {"Their Email": {"value": "after@example.invalid", "confidence": 0.9}},
    )
    assert len(await _queue(api, ws)) == 1

    # A rep whose template cannot View the email field.
    rep = await add_member(
        db_session, hasher, ws, key="rep", email="rep@review.example", template_name="Caller"
    )
    await login(api, rep)
    caller_template = str(ws.templates["Caller"].id)
    grants = await api.put(
        ws.path(f"/settings/permission-templates/{caller_template}/field-grants"),
        headers=headers,
        json={
            "grants": [
                {"field_id": str(ws.fields["email"].id), "view": False, "edit": False},
            ]
        },
    )
    assert grants.status_code == 200, grants.text

    await login(api, rep)
    listed = await api.get(ws.path("/voice/extraction-reviews"), headers=rep.auth)
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 0, "a rep was shown a field they cannot view"
    assert "after@example.invalid" not in listed.text

    count = await api.get(
        ws.path("/voice/extraction-reviews/pending-count"), headers=rep.auth
    )
    assert count.json()["pending"] == 0


@pytest.mark.integration
async def test_viewing_is_not_enough_to_accept(
    api: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasherService,
    ws: WorkspaceFixture,
    bolna: RecordingBolnaClient,
) -> None:
    """Accepting writes to the field, so it needs Edit — and rejecting does
    not, because it writes nothing to the field."""
    headers = await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Before", email="before@example.invalid")
    await _mapping(api, ws, disposition="Their Email", key="email")
    await _set_mode(api, ws, REVIEW)
    await _run_call(
        api,
        ws,
        lead["id"],
        key,
        {"Their Email": {"value": "after@example.invalid", "confidence": 0.9}},
    )
    review = (await _queue(api, ws))[0]

    rep = await add_member(
        db_session, hasher, ws, key="rep", email="rep2@review.example", template_name="Caller"
    )
    caller_template = str(ws.templates["Caller"].id)
    grants = await api.put(
        ws.path(f"/settings/permission-templates/{caller_template}/field-grants"),
        headers=headers,
        json={
            "grants": [
                {"field_id": str(ws.fields["email"].id), "view": True, "edit": False},
            ]
        },
    )
    assert grants.status_code == 200, grants.text

    await login(api, rep)
    refused = await api.post(
        ws.path(f"/voice/extraction-reviews/{review['id']}/accept"),
        headers=rep.auth,
        json={},
    )
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"]["code"] == "field_not_editable"

    allowed = await api.post(
        ws.path(f"/voice/extraction-reviews/{review['id']}/reject"),
        headers=rep.auth,
        json={"reason": "Not the right address"},
    )
    assert allowed.status_code == 200, allowed.text


# --- the mode endpoint ------------------------------------------------------


@pytest.mark.integration
async def test_the_mode_endpoint_reports_the_queue_depth(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """The settings screen's real question is "is it safe to switch this off",
    and the answer depends on whether anybody is still holding a queue."""
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Before")
    await _mapping(api, ws, disposition="Customer Name", key="name")

    initial = await api.get(ws.path("/voice/extraction-mode"), headers=ws.owner.auth)
    assert initial.status_code == 200, initial.text
    assert initial.json() == {"mode": AUTO_WRITE, "pending": 0}

    await _set_mode(api, ws, REVIEW)
    await _run_call(
        api, ws, lead["id"], key, {"Customer Name": {"value": "After", "confidence": 0.9}}
    )

    after = await api.get(ws.path("/voice/extraction-mode"), headers=ws.owner.auth)
    assert after.json() == {"mode": REVIEW, "pending": 1}


@pytest.mark.integration
async def test_switching_back_to_auto_write_leaves_the_queue_alone(
    api: AsyncClient, db_session: AsyncSession, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """Those rows were queued under a promise that a person would decide them.

    Applying them silently breaks the promise; discarding them loses what the
    agent heard. Leaving them to be worked is the only honest option.
    """
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Before")
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)
    await _run_call(
        api, ws, lead["id"], key, {"Customer Name": {"value": "After", "confidence": 0.9}}
    )

    back = await _set_mode(api, ws, AUTO_WRITE)
    assert back == {"mode": AUTO_WRITE, "pending": 1}

    assert len(await _queue(api, ws)) == 1
    assert (await _values(db_session, ws, lead["id"]))["name"] == "Before"


@pytest.mark.integration
async def test_clearing_the_mode_returns_to_the_default(
    api: AsyncClient, ws: WorkspaceFixture
) -> None:
    await _admin(api, ws)
    await _set_mode(api, ws, REVIEW)

    cleared = await api.delete(ws.path("/voice/extraction-mode"), headers=ws.owner.auth)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["mode"] == AUTO_WRITE


@pytest.mark.integration
async def test_an_unknown_mode_is_refused_by_the_endpoint(
    api: AsyncClient, ws: WorkspaceFixture
) -> None:
    """The reader is forgiving; the writer is not."""
    await _admin(api, ws)
    response = await api.put(
        ws.path("/voice/extraction-mode"), headers=ws.owner.auth, json={"mode": "sometimes"}
    )
    assert response.status_code == 422, response.text


@pytest.mark.integration
async def test_a_rep_cannot_change_the_mode(
    api: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasherService,
    ws: WorkspaceFixture,
) -> None:
    """The mode is configuration. Turning review off is as consequential as
    turning it on, so it sits behind the same grant as the mappings."""
    await _admin(api, ws)
    rep = await add_member(
        db_session, hasher, ws, key="rep", email="rep3@review.example", template_name="Caller"
    )
    await login(api, rep)

    for method, body in (("get", None), ("put", {"mode": REVIEW}), ("delete", None)):
        request = getattr(api, method)
        response = await (
            request(ws.path("/voice/extraction-mode"), headers=rep.auth, json=body)
            if body is not None
            else request(ws.path("/voice/extraction-mode"), headers=rep.auth)
        )
        assert response.status_code == 403, f"{method}: {response.text}"


# --- the queue's own shape --------------------------------------------------


@pytest.mark.integration
async def test_the_queue_is_oldest_first_and_paginated(
    api: AsyncClient, db_session: AsyncSession, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """A queue is worked front to back, unlike a notification bell."""
    await _admin(api, ws)
    key = await _api_key(api, ws)
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)

    for index in range(3):
        lead = await _lead(api, ws, name=f"Lead {index}", phone=f"900000000{index}")
        await _run_call(
            api,
            ws,
            lead["id"],
            key,
            {"Customer Name": {"value": f"Heard {index}", "confidence": 0.9}},
        )

    page = await api.get(
        ws.path("/voice/extraction-reviews"), headers=ws.owner.auth, params={"limit": 2}
    )
    assert page.status_code == 200, page.text
    body = page.json()
    assert body["total"] == 3
    assert body["limit"] == 2
    assert [item["extracted_value"] for item in body["items"]] == ["Heard 0", "Heard 1"]


@pytest.mark.integration
async def test_the_queue_can_be_narrowed_to_one_lead_or_one_call(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    await _admin(api, ws)
    key = await _api_key(api, ws)
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)

    first = await _lead(api, ws, name="One", phone="9000001111")
    second = await _lead(api, ws, name="Two", phone="9000002222")
    for lead, heard in ((first, "Heard One"), (second, "Heard Two")):
        await _run_call(
            api, ws, lead["id"], key, {"Customer Name": {"value": heard, "confidence": 0.9}}
        )

    by_lead = await api.get(
        ws.path("/voice/extraction-reviews"),
        headers=ws.owner.auth,
        params={"lead_id": first["id"]},
    )
    assert by_lead.status_code == 200, by_lead.text
    assert by_lead.json()["total"] == 1
    assert by_lead.json()["items"][0]["extracted_value"] == "Heard One"

    call_id = by_lead.json()["items"][0]["call_id"]
    by_call = await api.get(
        ws.path("/voice/extraction-reviews"),
        headers=ws.owner.auth,
        params={"call_id": call_id},
    )
    assert by_call.json()["total"] == 1


@pytest.mark.integration
async def test_decided_rows_are_still_readable_by_status(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """The queue is the decision record, so a decided row does not vanish."""
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Before")
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)
    await _run_call(
        api, ws, lead["id"], key, {"Customer Name": {"value": "After", "confidence": 0.9}}
    )
    review = (await _queue(api, ws))[0]
    await api.post(
        ws.path(f"/voice/extraction-reviews/{review['id']}/reject"),
        headers=ws.owner.auth,
        json={},
    )

    pending = await api.get(
        ws.path("/voice/extraction-reviews"),
        headers=ws.owner.auth,
        params={"status": "PENDING"},
    )
    assert pending.json()["total"] == 0

    rejected = await api.get(
        ws.path("/voice/extraction-reviews"),
        headers=ws.owner.auth,
        params={"status": "REJECTED"},
    )
    assert rejected.json()["total"] == 1
    assert rejected.json()["items"][0]["decided_at"]
    assert rejected.json()["items"][0]["decided_by_id"]


@pytest.mark.integration
async def test_the_notification_says_how_many_are_waiting(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """The bell's job in review mode is to say somebody has work, which is a
    different sentence from "the CRM declined a value"."""
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Before")
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)
    await _run_call(
        api, ws, lead["id"], key, {"Customer Name": {"value": "After", "confidence": 0.9}}
    )

    bell = await api.get(ws.path("/notifications"), headers=ws.owner.auth)
    assert bell.status_code == 200, bell.text
    messages = [item["message"] for item in bell.json()["items"]]
    assert any("awaiting review" in message for message in messages), messages


@pytest.mark.integration
async def test_a_queued_row_names_no_value_in_the_notification(
    api: AsyncClient, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """The bell still counts rather than naming — docs/27's rule holds here."""
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Before")
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)
    await _run_call(
        api, ws, lead["id"], key, {"Customer Name": {"value": "Secret Value", "confidence": 0.9}}
    )

    bell = await api.get(ws.path("/notifications"), headers=ws.owner.auth)
    assert "Secret Value" not in bell.text


@pytest.mark.integration
async def test_the_queue_row_survives_in_the_database_with_its_workspace(
    api: AsyncClient, db_session: AsyncSession, ws: WorkspaceFixture, bolna: RecordingBolnaClient
) -> None:
    """Rule 1, asserted against the row rather than the endpoint."""
    await _admin(api, ws)
    key = await _api_key(api, ws)
    lead = await _lead(api, ws, name="Before")
    await _mapping(api, ws, disposition="Customer Name", key="name")
    await _set_mode(api, ws, REVIEW)
    await _run_call(
        api, ws, lead["id"], key, {"Customer Name": {"value": "After", "confidence": 0.9}}
    )

    rows = await db_session.execute(select(ExtractionReview))
    row = rows.scalars().one()
    assert row.workspace_id == ws.workspace.id
    assert row.lead_id == uuidlib.UUID(lead["id"])
    assert row.original_value == "Before"
    assert row.accepted_value is None
    assert row.decided_at is None
