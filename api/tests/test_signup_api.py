"""Self-serve signup (docs/29).

This endpoint reverses the product's invite-only posture, so most of what is
asserted here is a boundary rather than a behaviour. Three of them would each
be a different kind of incident:

- **A signup must never reach an existing workspace.** It provisions a new one
  and nothing else. The schema refuses a body naming a tenant rather than
  ignoring it, because a field quietly dropped is a field somebody wires up.
- **A fresh workspace must be metered.** `ensure_can_call` returns early when
  there is no wallet — "unmetered workspaces are never refused" — and AI calls
  run on the deployment's single shared Bolna key. Unmetered self-signup is a
  stranger spending the operator's call credits. That is a funding bug, and no
  isolation test would have caught it.
- **The response must not say whether an address has an account.** Identical
  in every case, like `password-reset/request`.

The flag is checked at the endpoint, not in the UI: a missing signup page stops
nobody from posting the route.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.factories import build_workspace

from app.auth.passwords import PasswordHasherService
from app.models import Membership, PasswordResetToken, User
from app.models.billing import Wallet
from app.models.workspace import PermissionTemplate, Workspace
from app.services.credentials import SIGNUP_TTL, TokenPurpose

pytestmark = pytest.mark.integration

_BODY = {
    "email": "founder@newco.example.com",
    "full_name": "A Founder",
    "workspace_name": "NewCo",
}


@pytest.fixture
def hasher(wired_app: FastAPI) -> PasswordHasherService:
    hasher = wired_app.state.password_hasher
    assert isinstance(hasher, PasswordHasherService)
    return hasher


@pytest.fixture
def mailbox(wired_app: FastAPI) -> object:
    """A recording sender, so no test can reach a real address."""
    from app.services.email import RecordingEmailSender

    sender = RecordingEmailSender()
    wired_app.state.email_sender = sender
    return sender


@pytest.fixture
def signup_on(wired_app: FastAPI) -> FastAPI:
    """Turn the deployment flag on for this test only."""
    wired_app.state.settings = wired_app.state.settings.model_copy(update={"signup_enabled": True})
    return wired_app


async def _workspace_named(session: AsyncSession, name: str) -> Workspace | None:
    rows = await session.execute(select(Workspace).where(Workspace.name == name).limit(1))
    return rows.scalar_one_or_none()


# --- the flag ----------------------------------------------------------------


async def test_signup_is_absent_unless_the_deployment_opts_in(api: AsyncClient) -> None:
    """404, not 403. A deployment that has not opted into self-serve should
    not advertise that the capability exists."""
    response = await api.post("/api/v1/auth/signup", json=_BODY)
    assert response.status_code == 404, response.text

    # And the body gives away nothing either. Asserting only the status let a
    # hand-written message through once; this is the property that one broke.
    detail = response.json()["detail"]
    assert detail["code"] == "not_found"
    assert "signup" not in detail["message"].casefold()
    assert "sign up" not in detail["message"].casefold()


async def test_the_flag_gates_the_endpoint_not_the_page(
    api: AsyncClient, db_session: AsyncSession
) -> None:
    """With signup off, posting the route directly still creates nothing."""
    await api.post("/api/v1/auth/signup", json=_BODY)

    assert await _workspace_named(db_session, "NewCo") is None
    found = await db_session.execute(select(User).where(User.email == _BODY["email"]))
    assert found.scalar_one_or_none() is None


# --- what a signup creates ---------------------------------------------------


async def test_a_signup_creates_a_workspace_owned_by_the_signer(
    api: AsyncClient, signup_on: FastAPI, db_session: AsyncSession, mailbox: object
) -> None:
    response = await api.post("/api/v1/auth/signup", json=_BODY)
    assert response.status_code == 202, response.text

    user = (await db_session.execute(select(User).where(User.email == _BODY["email"]))).scalar_one()
    assert user.full_name == "A Founder"

    workspace = await _workspace_named(db_session, "NewCo")
    assert workspace is not None

    membership = (
        await db_session.execute(
            select(Membership).where(
                Membership.user_id == user.id, Membership.workspace_id == workspace.id
            )
        )
    ).scalar_one()
    assert membership.has_license is True

    template = (
        await db_session.execute(
            select(PermissionTemplate).where(PermissionTemplate.id == membership.template_id)
        )
    ).scalar_one()
    # Root, for the same reason bootstrap gives it: a workspace whose only
    # administrator can be locked out by an editable template is a support
    # ticket waiting to happen.
    assert template.name == "Root"


async def test_the_signer_cannot_log_in_until_the_mailbox_proves_itself(
    api: AsyncClient, signup_on: FastAPI, mailbox: object
) -> None:
    """The account exists, but its password is random and undisclosed.

    This is what makes an unverified signup harmless: somebody can type an
    address they do not own, and still hold nothing.
    """
    await api.post("/api/v1/auth/signup", json=_BODY)

    attempt = await api.post(
        "/api/v1/auth/login",
        json={"email": _BODY["email"], "password": "whatever-they-guessed"},
    )
    assert attempt.status_code == 401, attempt.text


async def test_the_emailed_link_lets_the_signer_set_a_password_and_sign_in(
    api: AsyncClient, signup_on: FastAPI, db_session: AsyncSession, mailbox: object
) -> None:
    """End to end, through the same `/set-password` path an invite uses."""
    await api.post("/api/v1/auth/signup", json=_BODY)

    sent = getattr(mailbox, "sent", [])
    assert len(sent) == 1, f"expected one mail, got {len(sent)}"
    assert _BODY["email"] in sent[0].to

    token = sent[0].body.split("token=")[1].split()[0].strip()
    confirmed = await api.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": token, "new_password": "a-long-enough-password"},
    )
    assert confirmed.status_code == 200, confirmed.text

    signed_in = await api.post(
        "/api/v1/auth/login",
        json={"email": _BODY["email"], "password": "a-long-enough-password"},
    )
    assert signed_in.status_code == 200, signed_in.text


async def test_the_signup_token_is_its_own_purpose_with_its_own_ttl(
    api: AsyncClient, signup_on: FastAPI, db_session: AsyncSession, mailbox: object
) -> None:
    """SIGNUP rather than INVITE: an invite says a colleague vouched for this
    address, a signup says only that somebody typed it."""
    await api.post("/api/v1/auth/signup", json=_BODY)

    user = (await db_session.execute(select(User).where(User.email == _BODY["email"]))).scalar_one()
    token = (
        await db_session.execute(
            select(PasswordResetToken).where(PasswordResetToken.user_id == user.id)
        )
    ).scalar_one()

    assert token.purpose == TokenPurpose.SIGNUP
    lifetime = token.expires_at - token.issued_at
    # Within a minute of 24h, rather than exact: the row is written a moment
    # after the TTL is computed.
    assert abs(lifetime - SIGNUP_TTL).total_seconds() < 60


# --- the funding boundary ----------------------------------------------------


async def test_a_signed_up_workspace_is_metered_at_a_non_zero_rate(
    api: AsyncClient, signup_on: FastAPI, db_session: AsyncSession, mailbox: object
) -> None:
    """The security property, not a billing nicety.

    A zero balance only refuses a call when a minute costs something. A wallet
    at rate zero is as unmetered as no wallet at all, and unmetered means
    dialling on the deployment's shared Bolna key for free.
    """
    await api.post("/api/v1/auth/signup", json=_BODY)

    workspace = await _workspace_named(db_session, "NewCo")
    assert workspace is not None

    wallet = (
        await db_session.execute(select(Wallet).where(Wallet.workspace_id == workspace.id))
    ).scalar_one()

    assert wallet.balance == Decimal("0.00")
    assert wallet.rate_per_minute > 0, "an unmetered signup spends the operator's credits"


async def test_provisioning_still_defaults_to_unmetered_for_everybody_else(
    db_session: AsyncSession, hasher: PasswordHasherService
) -> None:
    """The wallet is signup's doing, not a change to every caller.

    An operator provisioning a customer decides the plan afterwards; starting
    them refused would be wrong, and silently metering existing deployments
    would stop calls that work today.
    """
    fixture = await build_workspace(
        db_session, hasher, name="Invited Co", owner_email="invited@example.com"
    )
    wallets = await db_session.execute(
        select(func.count()).select_from(Wallet).where(Wallet.workspace_id == fixture.workspace.id)
    )
    assert int(wallets.scalar_one()) == 0


# --- the tenancy boundary ----------------------------------------------------


@pytest.mark.parametrize(
    "smuggled",
    [
        {"workspace_id": "00000000-0000-4000-8000-000000000001"},
        {"workspace_slug": "someone-else"},
        {"invite_code": "abc123"},
        {"template_id": "00000000-0000-4000-8000-000000000002"},
    ],
)
async def test_a_body_naming_an_existing_tenant_is_refused_not_ignored(
    api: AsyncClient, signup_on: FastAPI, mailbox: object, smuggled: dict[str, str]
) -> None:
    """422, because `extra="forbid"`.

    Ignoring these would be safe today and unsafe the first time somebody
    wires one up. Refusing them means signup can never grow a way into
    somebody else's workspace by accident.
    """
    response = await api.post("/api/v1/auth/signup", json={**_BODY, **smuggled})
    assert response.status_code == 422, response.text


async def test_a_signup_never_joins_an_existing_workspace_of_the_same_name(
    api: AsyncClient,
    signup_on: FastAPI,
    db_session: AsyncSession,
    hasher: PasswordHasherService,
    mailbox: object,
) -> None:
    """Naming an existing workspace gets you a new one, not theirs."""
    existing = await build_workspace(
        db_session, hasher, name="Shared Name", owner_email="incumbent@example.com"
    )

    response = await api.post(
        "/api/v1/auth/signup",
        json={**_BODY, "workspace_name": "Shared Name"},
    )
    assert response.status_code == 202, response.text

    user = (await db_session.execute(select(User).where(User.email == _BODY["email"]))).scalar_one()
    memberships = (
        (await db_session.execute(select(Membership).where(Membership.user_id == user.id)))
        .scalars()
        .all()
    )

    assert len(memberships) == 1
    assert memberships[0].workspace_id != existing.workspace.id, "signup joined another tenant"


async def test_two_workspaces_may_share_a_name_and_not_a_slug(
    api: AsyncClient, signup_on: FastAPI, db_session: AsyncSession, mailbox: object
) -> None:
    await api.post("/api/v1/auth/signup", json=_BODY)
    await api.post(
        "/api/v1/auth/signup",
        json={**_BODY, "email": "second@newco.example.com"},
    )

    rows = await db_session.execute(select(Workspace).where(Workspace.name == "NewCo"))
    workspaces = list(rows.scalars().all())
    assert len(workspaces) == 2
    assert len({w.slug for w in workspaces}) == 2


# --- what the response gives away --------------------------------------------


async def test_an_address_that_already_has_an_account_answers_identically(
    api: AsyncClient,
    signup_on: FastAPI,
    db_session: AsyncSession,
    hasher: PasswordHasherService,
    mailbox: object,
) -> None:
    """Otherwise signup is an oracle for "is this person a customer"."""
    await build_workspace(db_session, hasher, name="Incumbent Co", owner_email="taken@example.com")

    fresh = await api.post("/api/v1/auth/signup", json=_BODY)
    taken = await api.post("/api/v1/auth/signup", json={**_BODY, "email": "taken@example.com"})

    assert fresh.status_code == taken.status_code == 202
    assert fresh.json() == taken.json(), "the body distinguishes a known address"


async def test_an_existing_account_gets_no_workspace_and_no_mail(
    api: AsyncClient,
    signup_on: FastAPI,
    db_session: AsyncSession,
    hasher: PasswordHasherService,
    mailbox: object,
) -> None:
    """A verified account is left alone.

    Re-issuing a link here would let anybody who knows a colleague's address
    mail them a password link on demand.
    """
    await build_workspace(db_session, hasher, name="Incumbent Co", owner_email="taken@example.com")

    await api.post("/api/v1/auth/signup", json={**_BODY, "email": "taken@example.com"})

    assert await _workspace_named(db_session, "NewCo") is None
    assert getattr(mailbox, "sent", []) == []


async def test_signing_up_twice_unverified_resends_rather_than_failing(
    api: AsyncClient, signup_on: FastAPI, db_session: AsyncSession, mailbox: object
) -> None:
    """The anti-squatting property.

    Somebody can type an address they do not own. The rightful owner must
    still be able to sign up and receive the link — so a second signup for an
    unclaimed account re-sends, and does not build a second workspace.
    """
    await api.post("/api/v1/auth/signup", json=_BODY)
    again = await api.post("/api/v1/auth/signup", json=_BODY)
    assert again.status_code == 202, again.text

    assert len(getattr(mailbox, "sent", [])) == 2
    rows = await db_session.execute(select(Workspace).where(Workspace.name == "NewCo"))
    assert len(list(rows.scalars().all())) == 1


async def test_the_older_link_stops_working_once_a_new_one_is_sent(
    api: AsyncClient, signup_on: FastAPI, mailbox: object
) -> None:
    """Two live tokens mean two chances for a stale email to still work."""
    await api.post("/api/v1/auth/signup", json=_BODY)
    await api.post("/api/v1/auth/signup", json=_BODY)

    sent = getattr(mailbox, "sent", [])
    first = sent[0].body.split("token=")[1].split()[0].strip()

    spent = await api.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": first, "new_password": "a-long-enough-password"},
    )
    assert spent.status_code == 400, spent.text


# --- cost control ------------------------------------------------------------


async def test_signups_from_one_address_are_budgeted(
    api: AsyncClient, signup_on: FastAPI, mailbox: object
) -> None:
    """Each signup provisions a whole workspace, so the budget is low.

    By IP only: every signup presents a different address, so an email
    counter would read 1 forever while one host created a thousand tenants.
    """
    limit = signup_on.state.settings.signup_rate_limit_ip_attempts
    for index in range(limit):
        response = await api.post(
            "/api/v1/auth/signup",
            json={**_BODY, "email": f"founder{index}@newco.example.com"},
        )
        assert response.status_code == 202, response.text

    blocked = await api.post(
        "/api/v1/auth/signup",
        json={**_BODY, "email": "one-too-many@newco.example.com"},
    )
    assert blocked.status_code == 429, blocked.text
    assert blocked.headers.get("Retry-After")


# --- what the new workspace knows --------------------------------------------


async def test_a_signed_up_workspace_learns_no_customer_vocabulary(
    api: AsyncClient, signup_on: FastAPI, db_session: AsyncSession, mailbox: object
) -> None:
    """CLAUDE.md's first trap, asserted on the self-serve path too.

    A new workspace gets the product's neutral defaults and nothing from any
    customer's business — the provisioner has no vocabulary to give, and this
    keeps it that way as signup grows.
    """
    await api.post("/api/v1/auth/signup", json=_BODY)
    workspace = await _workspace_named(db_session, "NewCo")
    assert workspace is not None

    templates = await db_session.execute(
        select(PermissionTemplate.name).where(PermissionTemplate.workspace_id == workspace.id)
    )
    names = {name for (name,) in templates.all()}
    assert "Root" in names

    forbidden = {"course", "student", "application", "admission", "enquiry"}
    for name in names:
        assert not (forbidden & set(name.casefold().split())), f"{name} names a business concept"
