"""Calling new leads without a button, and ringing back the ones who did not
answer (docs/30).

Two automations that dial a person on their own, so both tests here are as
much about **what must not happen** as what must: a company that never asked
for this gets no calls, a lead is queued once and not once a minute, and a
call somebody answered is never rung back a quarter of an hour later.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.factories import WorkspaceFixture, build_workspace, login

from app.auth.passwords import PasswordHasherService
from app.config import Settings
from app.integrations.bolna import BolnaSettings, RecordingBolnaClient
from app.models import VoiceScheduledCall
from app.services.scheduled_call_runner import enqueue_auto_calls

AGENT = "agent-auto-0000-0000-000000000000"
PHONE = "+919000007001"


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
        api_key="bn-test-key-do-not-use-0000000000",
        base_url="https://api.bolna.invalid",
        agent_id=AGENT,
    )
    return client


@pytest.fixture
def worker_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "bolna_api_key": "bn-test-key-do-not-use-0000000000",
            "bolna_base_url": "https://api.bolna.invalid",
            "bolna_agent_id": AGENT,
            "voice_calling_hours": "",
        }
    )


@pytest.fixture
async def ws(
    api: AsyncClient, db_session: AsyncSession, hasher: PasswordHasherService
) -> WorkspaceFixture:
    fixture = await build_workspace(
        db_session, hasher, name="Auto Co", owner_email="owner@auto.example"
    )
    fixture.workspace.default_country_code = "91"
    await db_session.commit()
    await login(api, fixture.owner)
    return fixture


async def _lead(api: AsyncClient, ws: WorkspaceFixture, **values: Any) -> str:
    made = await api.post(
        ws.path("/leads"),
        headers=ws.owner.auth,
        json={"values": {"name": "Asha", "phone": PHONE, **values}},
    )
    assert made.status_code == 201, made.text
    return str(made.json()["id"])


async def _set_auto(api: AsyncClient, ws: WorkspaceFixture, **body: Any) -> dict[str, Any]:
    saved = await api.put(
        ws.path("/settings/voice-auto-call"),
        headers=ws.owner.auth,
        json={
            "enabled": True,
            "retry_unanswered": False,
            "retry_after_minutes": 15,
            "retry_max_attempts": 1,
            **body,
        },
    )
    assert saved.status_code == 200, saved.text
    result: dict[str, Any] = saved.json()
    return result


async def _queued(db_session: AsyncSession, source: str) -> list[VoiceScheduledCall]:
    rows = await db_session.execute(
        select(VoiceScheduledCall).where(VoiceScheduledCall.source == source)
    )
    return list(rows.scalars().all())


async def test_new_leads_are_queued_only_once_the_setting_is_on(
    api: AsyncClient,
    ws: WorkspaceFixture,
    session_factory: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
) -> None:
    """Off is the default, and off means nothing is dialled.

    The lead exists before the setting is touched, so the pass that finds
    nothing is looking at a lead it would otherwise have queued.
    """
    await _lead(api, ws)

    silent = await enqueue_auto_calls(session_factory)

    assert silent == {"queued": 0, "companies": 0}
    assert await _queued(db_session, "AUTO") == []

    await _set_auto(api, ws)
    result = await enqueue_auto_calls(session_factory)

    assert result == {"queued": 1, "companies": 1}
    rows = await _queued(db_session, "AUTO")
    assert [r.status for r in rows] == ["PENDING"]


async def test_a_lead_is_queued_once_and_never_again(
    api: AsyncClient,
    ws: WorkspaceFixture,
    session_factory: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
) -> None:
    """The guard that stops the pass re-queueing the same lead every minute.

    A lead stays in the initial stage until a call moves it, so without this
    the worker would pile a fresh row onto it on every pass — which is how an
    automation like this floods a calling account.
    """
    await _lead(api, ws)
    await _set_auto(api, ws)

    first = await enqueue_auto_calls(session_factory)
    second = await enqueue_auto_calls(session_factory)
    third = await enqueue_auto_calls(session_factory)

    assert first["queued"] == 1
    assert second["queued"] == 0 and third["queued"] == 0
    assert len(await _queued(db_session, "AUTO")) == 1


async def test_another_company_is_never_touched(
    api: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasherService,
    ws: WorkspaceFixture,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Architecture rule 1, on a worker that deliberately runs across companies.

    The neighbour has a lead in its own initial stage and has not asked for
    automatic calling. The pass must walk straight past it.
    """
    await _set_auto(api, ws)
    await _lead(api, ws)

    neighbour = await build_workspace(
        db_session, hasher, name="Next Door", owner_email="owner@next.example"
    )
    await db_session.commit()
    await login(api, neighbour.owner)
    await _lead(api, neighbour, phone="+919000007002")
    await login(api, ws.owner)

    result = await enqueue_auto_calls(session_factory)

    assert result == {"queued": 1, "companies": 1}
    rows = await _queued(db_session, "AUTO")
    assert len(rows) == 1
    assert rows[0].workspace_id == ws.workspace.id


async def _api_key(api: AsyncClient, ws: WorkspaceFixture) -> str:
    key = await api.post(
        ws.path("/settings/api-keys"),
        headers=ws.owner.auth,
        json={"name": "Bolna", "permission_template_id": str(ws.templates["Root"].id)},
    )
    assert key.status_code == 201, key.text
    return str(key.json()["key"])


async def _call_ending(
    api: AsyncClient, ws: WorkspaceFixture, key: str, lead_id: str, *, status: str, **extra: Any
) -> None:
    """Place a call and hand back the delivery Bolna would send for it."""
    trigger = await api.post(
        ws.path("/voice/calls"), headers=ws.owner.auth, json={"lead_id": lead_id}
    )
    assert trigger.status_code == 200, trigger.text
    done = await api.post(
        ws.path("/voice/executions"),
        headers={"X-API-Key": key},
        json={
            "execution_id": trigger.json()["execution_id"],
            "status": status,
            **extra,
        },
    )
    assert done.status_code == 200, done.text


async def test_a_call_nobody_answered_is_booked_again_and_an_answered_one_is_not(
    api: AsyncClient,
    ws: WorkspaceFixture,
    bolna: RecordingBolnaClient,
    db_session: AsyncSession,
) -> None:
    """The line between the two is evidence of a conversation, not the status.

    `no-answer` earns a retry. `completed` with real talk time does not —
    ringing somebody back a quarter of an hour after they spoke to the agent
    is harassment, and no setting should be able to ask for it.
    """
    await _set_auto(api, ws, retry_unanswered=True)
    key = await _api_key(api, ws)

    missed = await _lead(api, ws)
    await _call_ending(api, ws, key, missed, status="no-answer")

    booked = await _queued(db_session, "RETRY")
    assert len(booked) == 1
    assert booked[0].lead_id.hex == missed.replace("-", "")
    assert "not answered" in (booked[0].reason or "")

    spoke = await _lead(api, ws, phone="+919000007003")
    await _call_ending(
        api, ws, key, spoke, status="completed", conversation_duration=50, transcript="hello"
    )

    assert len(await _queued(db_session, "RETRY")) == 1  # still only the missed one
    assert len(bolna.calls) == 2


async def test_the_retry_limit_stops_a_number_being_rung_all_day(
    api: AsyncClient,
    ws: WorkspaceFixture,
    bolna: RecordingBolnaClient,
    db_session: AsyncSession,
) -> None:
    """One retry by default, and the second unanswered call books nothing.

    The previous retry is cancelled first, so the guard cannot lean on a
    pending row being there — it counts what was booked today, which is the
    point of the limit.
    """
    await _set_auto(api, ws, retry_unanswered=True)
    key = await _api_key(api, ws)
    lead_id = await _lead(api, ws)

    await _call_ending(api, ws, key, lead_id, status="no-answer")
    booked = await _queued(db_session, "RETRY")
    assert len(booked) == 1
    cancelled = await api.post(
        ws.path(f"/voice/scheduled-calls/{booked[0].id}/cancel"), headers=ws.owner.auth
    )
    assert cancelled.status_code == 200, cancelled.text

    await _call_ending(api, ws, key, lead_id, status="busy")

    db_session.expire_all()
    assert len(await _queued(db_session, "RETRY")) == 1
