"""Self-serve signup (docs/29).

This endpoint reverses the product's invite-only posture, so most of what is
asserted here is a boundary rather than a behaviour. Four of them would each be
a different kind of incident:

- **A signup must never reach an existing workspace.** It provisions a new one
  and nothing else. Both schemas refuse a body naming a tenant rather than
  ignoring it, because a field quietly dropped is a field somebody wires up.
- **A fresh workspace must be metered.** `ensure_can_call` returns early when
  there is no wallet — "unmetered workspaces are never refused" — and AI calls
  run on the deployment's single shared Bolna key. Unmetered self-signup is a
  stranger spending the operator's call credits. That is a funding bug, and no
  isolation test would have caught it.
- **Nothing exists until the code comes back.** The password is chosen on the
  form, so between the two steps there is a person who has typed a password
  and has not yet shown they can read mail at the address. No user, no
  workspace, and no way to sign in, until they have.
- **Neither response says whether an address has an account.** Identical in
  every case, like `password-reset/request`.

The flag is checked at the endpoint, not in the UI: a missing signup page stops
nobody from posting the route.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.factories import build_workspace

from app.auth.passwords import PasswordHasherService
from app.auth.rate_limit import SIGNUP_VERIFY_EMAIL_BUDGET, SIGNUP_VERIFY_IP_BUDGET
from app.models import Membership, User
from app.models.billing import Wallet
from app.models.user import SignupVerification
from app.models.workspace import PermissionTemplate, Workspace
from app.services.email import RecordingEmailSender
from app.services.provisioning import ROOT_TEMPLATE_NAME
from app.services.signup import MAX_ATTEMPTS

pytestmark = pytest.mark.integration

_PASSWORD = "a-perfectly-fine-passphrase"
_BODY = {
    "email": "founder@newco.example.com",
    "full_name": "A Founder",
    "workspace_name": "NewCo",
    "password": _PASSWORD,
}


@pytest.fixture
def hasher(wired_app: FastAPI) -> PasswordHasherService:
    hasher = wired_app.state.password_hasher
    assert isinstance(hasher, PasswordHasherService)
    return hasher


@pytest.fixture
def mailbox(wired_app: FastAPI) -> RecordingEmailSender:
    """A recording sender, so no test can reach a real address."""
    sender = RecordingEmailSender()
    wired_app.state.email_sender = sender
    return sender


@pytest.fixture
def signup_on(wired_app: FastAPI) -> FastAPI:
    """Self-serve on, **with the emailed code required**.

    Both flags, because the code is not the default: a fixture that set only
    `signup_enabled` would quietly point every test below at the one-step path
    and assert two-step properties against it.
    """
    wired_app.state.settings = wired_app.state.settings.model_copy(
        update={"signup_enabled": True, "signup_require_email_code": True}
    )
    return wired_app


@pytest.fixture
def signup_instant(wired_app: FastAPI) -> FastAPI:
    """Self-serve on, the way a deployment gets it by default: no code.

    `signup_require_email_code` is left at its default rather than written
    here, so if that default ever flips this fixture stops being the one-step
    path and the tests using it say so.
    """
    wired_app.state.settings = wired_app.state.settings.model_copy(update={"signup_enabled": True})
    assert wired_app.state.settings.signup_require_email_code is False
    return wired_app


async def _workspace_named(session: AsyncSession, name: str) -> Workspace | None:
    rows = await session.execute(select(Workspace).where(Workspace.name == name).limit(1))
    return rows.scalar_one_or_none()


async def _user(session: AsyncSession, email: str) -> User | None:
    rows = await session.execute(select(User).where(User.email == email))
    return rows.scalar_one_or_none()


async def _pending(session: AsyncSession, email: str) -> SignupVerification | None:
    rows = await session.execute(
        select(SignupVerification).where(SignupVerification.email == email)
    )
    return rows.scalar_one_or_none()


def _code_from(mailbox: RecordingEmailSender) -> str:
    """The six digits out of the only mail that was sent.

    Read from the body rather than the database, because what the person can
    actually type is the only thing that counts — a code stored correctly and
    mailed wrongly is still a signup nobody can finish.
    """
    sent = mailbox.sent
    assert len(sent) == 1, sent
    digits = [word for word in sent[0].body.split() if word.isdigit() and len(word) == 6]
    assert len(digits) == 1, sent[0].body
    return digits[0]


# --- without the emailed code (the default) ----------------------------------
#
# What `SIGNUP_REQUIRE_EMAIL_CODE` off actually does. It is the weaker shape
# and it is the default, because a deployment whose mail does not send — no
# Resend key, SMTP ports blocked — would otherwise have a signup that strands
# every caller on a code that never arrives. What it gives up is asserted here
# as plainly as what it keeps: the address is never proved, and an address in
# use is answered out loud.


async def test_the_form_alone_creates_the_account_and_the_workspace(
    api: AsyncClient, db_session: AsyncSession, signup_instant: FastAPI
) -> None:
    """201 and `created`, so the client knows to sign in rather than wait."""
    response = await api.post("/api/v1/auth/signup", json=_BODY)
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "created"

    user = await _user(db_session, _BODY["email"])
    assert user is not None
    assert user.full_name == "A Founder"

    workspace = await _workspace_named(db_session, "NewCo")
    assert workspace is not None

    rows = await db_session.execute(select(Membership).where(Membership.user_id == user.id))
    membership = rows.scalar_one()
    assert membership.workspace_id == workspace.id
    template = await db_session.get(PermissionTemplate, membership.template_id)
    assert template is not None
    assert template.name == ROOT_TEMPLATE_NAME


async def test_the_password_works_immediately_and_nothing_is_mailed(
    api: AsyncClient, signup_instant: FastAPI, mailbox: RecordingEmailSender
) -> None:
    """The whole reason for this mode: nobody waits on a mail server.

    So the mailbox staying empty is a property, not an incidental — a code
    sent here would be a code nothing can spend.
    """
    await api.post("/api/v1/auth/signup", json=_BODY)

    response = await api.post(
        "/api/v1/auth/login",
        json={"email": _BODY["email"], "password": _PASSWORD},
    )
    assert response.status_code == 200, response.text
    assert response.json()["user"]["email"] == _BODY["email"]
    assert mailbox.sent == []


async def test_no_pending_row_is_written_when_no_code_is_required(
    api: AsyncClient, db_session: AsyncSession, signup_instant: FastAPI
) -> None:
    """`signup_verifications` is the two-step path's table and nothing else's.

    A row here would be an expiring secret for an account that already exists,
    and the sweep nobody has written yet would be sweeping live signups.
    """
    await api.post("/api/v1/auth/signup", json=_BODY)
    assert await _pending(db_session, _BODY["email"]) is None


async def test_a_workspace_created_without_a_code_is_still_metered(
    api: AsyncClient, db_session: AsyncSession, signup_instant: FastAPI
) -> None:
    """The funding boundary does not depend on how the address was proved.

    AI calls run on the deployment's one shared Bolna key either way, so the
    path that creates a workspace with *less* proof of who owns it is the last
    one that should hand out unmetered calls.
    """
    await api.post("/api/v1/auth/signup", json=_BODY)

    workspace = await _workspace_named(db_session, "NewCo")
    assert workspace is not None
    rows = await db_session.execute(select(Wallet).where(Wallet.workspace_id == workspace.id))
    wallet = rows.scalar_one()
    assert wallet.balance == Decimal("0.00")
    assert wallet.rate_per_minute > Decimal("0")


async def test_an_address_in_use_is_refused_rather_than_answered_identically(
    api: AsyncClient,
    db_session: AsyncSession,
    signup_instant: FastAPI,
    hasher: PasswordHasherService,
) -> None:
    """409 `email_taken` — the oracle this mode accepts, named as such.

    The two-step path can stay silent because the caller is simply never let
    in. Here the form signs them in the moment this returns, so silence would
    mean attempting a login with a password that address never had: the person
    sees their own address fail to sign in, and learns the same thing anyway.
    """
    db_session.add(
        User(
            email=_BODY["email"],
            full_name="Already Here",
            password_hash=hasher.hash("their-own-real-password"),
        )
    )
    await db_session.commit()

    response = await api.post("/api/v1/auth/signup", json=_BODY)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "email_taken"

    # One account, one workspace: nothing was created alongside the incumbent.
    rows = await db_session.execute(
        select(func.count()).select_from(User).where(User.email == _BODY["email"])
    )
    assert rows.scalar_one() == 1
    assert await _workspace_named(db_session, "NewCo") is None


async def test_an_existing_password_is_not_replaced_without_a_code_either(
    api: AsyncClient,
    db_session: AsyncSession,
    signup_instant: FastAPI,
    hasher: PasswordHasherService,
) -> None:
    """The refusal must not be a password reset in disguise.

    Typing somebody's address into a signup form is the cheapest thing an
    attacker can do; if it overwrote their password it would be account
    takeover through the front door. Asserted on this path as well as the
    coded one, because here the refusal is the only thing standing between a
    stranger's form post and somebody else's account.
    """
    original = hasher.hash("their-own-real-password")
    db_session.add(User(email=_BODY["email"], full_name="Already Here", password_hash=original))
    await db_session.commit()

    await api.post("/api/v1/auth/signup", json=_BODY)

    user = await _user(db_session, _BODY["email"])
    assert user is not None
    assert user.password_hash == original


async def test_the_second_step_does_not_exist_when_no_code_is_required(
    api: AsyncClient, signup_instant: FastAPI
) -> None:
    """404, even with self-serve on.

    Nothing issues codes in this mode, so every call could only ever answer
    `invalid_code`. Saying the step does not exist is both true and quieter
    than inviting guesses at codes that were never minted.
    """
    response = await api.post(
        "/api/v1/auth/signup/verify",
        json={"email": _BODY["email"], "code": "123456"},
    )
    assert response.status_code == 404, response.text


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


async def test_the_second_step_is_gated_too(api: AsyncClient) -> None:
    """A deployment that turns self-serve off should not finish a signup that
    was already in flight."""
    response = await api.post(
        "/api/v1/auth/signup/verify",
        json={"email": _BODY["email"], "code": "123456"},
    )
    assert response.status_code == 404, response.text


async def test_the_flag_gates_the_endpoint_not_the_page(
    api: AsyncClient, db_session: AsyncSession
) -> None:
    """With signup off, posting the route directly still creates nothing."""
    await api.post("/api/v1/auth/signup", json=_BODY)
    assert await _pending(db_session, _BODY["email"]) is None
    assert await _user(db_session, _BODY["email"]) is None


# --- nothing exists until the code comes back --------------------------------


async def test_the_first_step_creates_no_account_and_no_workspace(
    api: AsyncClient, db_session: AsyncSession, signup_on: FastAPI, mailbox: RecordingEmailSender
) -> None:
    """The whole point of two steps.

    A user row here would be a real account — invitable, listable, countable
    against a seat limit — created by somebody who has not yet shown they can
    read mail at the address they typed.
    """
    response = await api.post("/api/v1/auth/signup", json=_BODY)
    assert response.status_code == 202, response.text

    assert await _user(db_session, _BODY["email"]) is None
    assert await _workspace_named(db_session, "NewCo") is None
    assert await _pending(db_session, _BODY["email"]) is not None


async def test_the_chosen_password_cannot_be_used_before_confirming(
    api: AsyncClient, signup_on: FastAPI, mailbox: RecordingEmailSender
) -> None:
    """The password is real, but the account is not yet."""
    await api.post("/api/v1/auth/signup", json=_BODY)

    response = await api.post(
        "/api/v1/auth/login",
        json={"email": _BODY["email"], "password": _PASSWORD},
    )
    assert response.status_code == 401, response.text


async def test_the_pending_row_holds_no_readable_secret(
    api: AsyncClient, db_session: AsyncSession, signup_on: FastAPI, mailbox: RecordingEmailSender
) -> None:
    """Neither the password nor the code is recoverable from the table.

    Six digits is a small space, so a readable code column plus one database
    dump would be every pending signup in the deployment.
    """
    await api.post("/api/v1/auth/signup", json=_BODY)
    pending = await _pending(db_session, _BODY["email"])
    assert pending is not None

    assert _PASSWORD not in pending.password_hash
    assert pending.password_hash.startswith("$argon2")

    code = _code_from(mailbox)
    assert code not in pending.code_hash
    assert len(pending.code_hash) == 64  # sha256 hex, as the token tables use


# --- confirming --------------------------------------------------------------


async def test_the_code_creates_the_account_and_a_workspace_it_owns(
    api: AsyncClient, db_session: AsyncSession, signup_on: FastAPI, mailbox: RecordingEmailSender
) -> None:
    await api.post("/api/v1/auth/signup", json=_BODY)
    code = _code_from(mailbox)

    response = await api.post(
        "/api/v1/auth/signup/verify", json={"email": _BODY["email"], "code": code}
    )
    assert response.status_code == 201, response.text

    user = await _user(db_session, _BODY["email"])
    assert user is not None
    assert user.full_name == "A Founder"

    workspace = await _workspace_named(db_session, "NewCo")
    assert workspace is not None

    rows = await db_session.execute(select(Membership).where(Membership.user_id == user.id))
    membership = rows.scalar_one()
    assert membership.workspace_id == workspace.id

    # The owner gets Root, not whatever template happened to be created first.
    template = await db_session.get(PermissionTemplate, membership.template_id)
    assert template is not None
    assert template.name == ROOT_TEMPLATE_NAME


async def test_the_password_from_the_form_is_the_one_that_signs_in(
    api: AsyncClient, signup_on: FastAPI, mailbox: RecordingEmailSender
) -> None:
    """The point of taking it on the form: no second step to choose one."""
    await api.post("/api/v1/auth/signup", json=_BODY)
    code = _code_from(mailbox)
    await api.post("/api/v1/auth/signup/verify", json={"email": _BODY["email"], "code": code})

    response = await api.post(
        "/api/v1/auth/login",
        json={"email": _BODY["email"], "password": _PASSWORD},
    )
    assert response.status_code == 200, response.text
    assert response.json()["user"]["email"] == _BODY["email"]


async def test_a_new_workspace_is_metered(
    api: AsyncClient, db_session: AsyncSession, signup_on: FastAPI, mailbox: RecordingEmailSender
) -> None:
    """Zero balance, non-zero rate — the funding boundary.

    The rate is asserted as "above zero" rather than as a number, so repricing
    does not break this and setting it to zero does. A zero-rate wallet is
    documented as a free plan, which makes it as unmetered as no wallet.
    """
    await api.post("/api/v1/auth/signup", json=_BODY)
    code = _code_from(mailbox)
    await api.post("/api/v1/auth/signup/verify", json={"email": _BODY["email"], "code": code})

    workspace = await _workspace_named(db_session, "NewCo")
    assert workspace is not None
    rows = await db_session.execute(select(Wallet).where(Wallet.workspace_id == workspace.id))
    wallet = rows.scalar_one()
    assert wallet.balance == Decimal("0.00")
    assert wallet.rate_per_minute > Decimal("0")


async def test_provisioning_is_still_unmetered_for_everybody_else(
    db_session: AsyncSession, hasher: PasswordHasherService
) -> None:
    """`metered_rate` defaults to None, so no existing caller changed.

    An operator setting up a customer decides the plan afterwards, and
    silently metering existing deployments would start refusing calls that
    work today.
    """
    fixture = await build_workspace(
        db_session, hasher, name="Unmetered Co", owner_email="owner@unmetered.example.com"
    )
    rows = await db_session.execute(
        select(Wallet).where(Wallet.workspace_id == fixture.workspace.id)
    )
    assert rows.scalar_one_or_none() is None


async def test_a_code_works_once(
    api: AsyncClient, signup_on: FastAPI, mailbox: RecordingEmailSender
) -> None:
    await api.post("/api/v1/auth/signup", json=_BODY)
    code = _code_from(mailbox)
    body = {"email": _BODY["email"], "code": code}

    assert (await api.post("/api/v1/auth/signup/verify", json=body)).status_code == 201
    replay = await api.post("/api/v1/auth/signup/verify", json=body)
    assert replay.status_code == 400, replay.text


# --- guessing ----------------------------------------------------------------


async def test_a_wrong_code_is_refused_and_counted(
    api: AsyncClient, db_session: AsyncSession, signup_on: FastAPI, mailbox: RecordingEmailSender
) -> None:
    """Counted on the row, not only in the rate limiter.

    A budget in Redis is one a guesser clears by waiting; this one belongs to
    the signup and only a fresh signup resets it.
    """
    await api.post("/api/v1/auth/signup", json=_BODY)
    code = _code_from(mailbox)
    wrong = "000000" if code != "000000" else "111111"

    response = await api.post(
        "/api/v1/auth/signup/verify", json={"email": _BODY["email"], "code": wrong}
    )
    assert response.status_code == 400, response.text

    pending = await _pending(db_session, _BODY["email"])
    assert pending is not None
    assert pending.attempts == 1


def test_the_rate_limiter_leaves_room_for_the_row_to_refuse() -> None:
    """The invariant that makes `attempts` reachable at all.

    Set the Redis budgets equal to `MAX_ATTEMPTS` and the limiter answers 429
    on the very attempt the row was about to refuse — the documented
    kill-the-signup behaviour would then never happen, and a guesser would get
    a fresh five every window instead of being stopped for good. This caught
    exactly that: both budgets were the signup limit, 5.
    """
    assert SIGNUP_VERIFY_EMAIL_BUDGET > MAX_ATTEMPTS
    assert SIGNUP_VERIFY_IP_BUDGET > SIGNUP_VERIFY_EMAIL_BUDGET


async def test_the_right_code_stops_working_after_too_many_wrong_ones(
    api: AsyncClient, signup_on: FastAPI, mailbox: RecordingEmailSender
) -> None:
    """Six digits is a million guesses, which is nothing without a cap."""
    await api.post("/api/v1/auth/signup", json=_BODY)
    code = _code_from(mailbox)
    wrong = "000000" if code != "000000" else "111111"

    for _ in range(MAX_ATTEMPTS):
        await api.post("/api/v1/auth/signup/verify", json={"email": _BODY["email"], "code": wrong})

    response = await api.post(
        "/api/v1/auth/signup/verify", json={"email": _BODY["email"], "code": code}
    )
    assert response.status_code == 400, response.text


@pytest.mark.parametrize("code", ["12345", "1234567", "abcdef", "12 345", ""])
async def test_a_malformed_code_never_reaches_the_counter(
    api: AsyncClient,
    db_session: AsyncSession,
    signup_on: FastAPI,
    mailbox: RecordingEmailSender,
    code: str,
) -> None:
    """422 on the shape, so a client bug cannot burn a real signup's tries."""
    await api.post("/api/v1/auth/signup", json=_BODY)

    response = await api.post(
        "/api/v1/auth/signup/verify", json={"email": _BODY["email"], "code": code}
    )
    assert response.status_code == 422, response.text

    pending = await _pending(db_session, _BODY["email"])
    assert pending is not None
    assert pending.attempts == 0


async def test_an_expired_code_is_refused(
    api: AsyncClient, db_session: AsyncSession, signup_on: FastAPI, mailbox: RecordingEmailSender
) -> None:
    await api.post("/api/v1/auth/signup", json=_BODY)
    code = _code_from(mailbox)

    pending = await _pending(db_session, _BODY["email"])
    assert pending is not None
    pending.expires_at = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
    await db_session.commit()

    response = await api.post(
        "/api/v1/auth/signup/verify", json={"email": _BODY["email"], "code": code}
    )
    assert response.status_code == 400, response.text


# --- signing up again --------------------------------------------------------


async def test_signing_up_again_replaces_the_code(
    api: AsyncClient, signup_on: FastAPI, mailbox: RecordingEmailSender
) -> None:
    """Which is why "send it again" needs no endpoint of its own — and why
    there is never a second live code for one address."""
    await api.post("/api/v1/auth/signup", json=_BODY)
    first = _code_from(mailbox)

    sent = mailbox.sent
    sent.clear()
    await api.post("/api/v1/auth/signup", json=_BODY)
    second = _code_from(mailbox)
    assert second != first

    stale = await api.post(
        "/api/v1/auth/signup/verify", json={"email": _BODY["email"], "code": first}
    )
    assert stale.status_code == 400, stale.text

    fresh = await api.post(
        "/api/v1/auth/signup/verify", json={"email": _BODY["email"], "code": second}
    )
    assert fresh.status_code == 201, fresh.text


async def test_signing_up_again_clears_the_attempt_count(
    api: AsyncClient, db_session: AsyncSession, signup_on: FastAPI, mailbox: RecordingEmailSender
) -> None:
    """Otherwise a mistyped code would lock somebody out of their own address
    with no way back."""
    await api.post("/api/v1/auth/signup", json=_BODY)
    await api.post("/api/v1/auth/signup/verify", json={"email": _BODY["email"], "code": "000000"})

    mailbox.sent.clear()
    await api.post("/api/v1/auth/signup", json=_BODY)

    pending = await _pending(db_session, _BODY["email"])
    assert pending is not None
    assert pending.attempts == 0


# --- the address says nothing ------------------------------------------------


async def test_an_address_with_an_account_answers_identically(
    api: AsyncClient,
    db_session: AsyncSession,
    signup_on: FastAPI,
    mailbox: RecordingEmailSender,
    hasher: PasswordHasherService,
) -> None:
    """Same status, same body, as `password-reset/request`.

    Anything else turns signup into a membership oracle: a prober works
    through a list of addresses and learns which ones are customers.
    """
    db_session.add(
        User(email=_BODY["email"], full_name="Already Here", password_hash=hasher.hash("x" * 20))
    )
    await db_session.commit()

    response = await api.post("/api/v1/auth/signup", json=_BODY)
    assert response.status_code == 202, response.text
    assert response.json()["message"] == "Check your email for the six-digit code."


async def test_an_address_with_an_account_gets_no_pending_row_and_no_code(
    api: AsyncClient,
    db_session: AsyncSession,
    signup_on: FastAPI,
    mailbox: RecordingEmailSender,
    hasher: PasswordHasherService,
) -> None:
    """The mail that does go is to the person who owns the address, telling
    them somebody tried — which is theirs to know. It carries no code."""
    db_session.add(
        User(email=_BODY["email"], full_name="Already Here", password_hash=hasher.hash("x" * 20))
    )
    await db_session.commit()

    await api.post("/api/v1/auth/signup", json=_BODY)

    assert await _pending(db_session, _BODY["email"]) is None
    sent = mailbox.sent
    assert len(sent) == 1
    assert not any(w.isdigit() and len(w) == 6 for w in sent[0].body.split())


async def test_an_existing_password_is_not_replaced(
    api: AsyncClient,
    db_session: AsyncSession,
    signup_on: FastAPI,
    mailbox: RecordingEmailSender,
    hasher: PasswordHasherService,
) -> None:
    """Signing up over somebody's address must not touch their account."""
    original = hasher.hash("their-own-real-password")
    db_session.add(User(email=_BODY["email"], full_name="Already Here", password_hash=original))
    await db_session.commit()

    await api.post("/api/v1/auth/signup", json=_BODY)

    user = await _user(db_session, _BODY["email"])
    assert user is not None
    assert user.password_hash == original


# --- never another tenant ----------------------------------------------------


@pytest.mark.parametrize("extra", ["workspace_id", "workspace_slug", "invite_code", "template_id"])
async def test_a_body_naming_a_tenant_is_refused_not_ignored(
    api: AsyncClient, signup_on: FastAPI, mailbox: RecordingEmailSender, extra: str
) -> None:
    """Ignoring it is safe today and unsafe the first time somebody wires it
    up. Both steps forbid extras, because the second is where the account is
    actually created."""
    response = await api.post(
        "/api/v1/auth/signup", json={**_BODY, extra: "00000000-0000-0000-0000-000000000000"}
    )
    assert response.status_code == 422, response.text


async def test_the_verify_step_also_refuses_extras(
    api: AsyncClient, signup_on: FastAPI, mailbox: RecordingEmailSender
) -> None:
    await api.post("/api/v1/auth/signup", json=_BODY)
    code = _code_from(mailbox)

    response = await api.post(
        "/api/v1/auth/signup/verify",
        json={"email": _BODY["email"], "code": code, "workspace_id": "x"},
    )
    assert response.status_code == 422, response.text


async def test_signup_never_joins_an_existing_workspace(
    api: AsyncClient,
    db_session: AsyncSession,
    signup_on: FastAPI,
    mailbox: RecordingEmailSender,
    hasher: PasswordHasherService,
) -> None:
    """Naming an existing workspace gets you a new one, not theirs."""
    incumbent = await build_workspace(
        db_session, hasher, name="NewCo", owner_email="incumbent@newco.example.com"
    )

    await api.post("/api/v1/auth/signup", json=_BODY)
    code = _code_from(mailbox)
    await api.post("/api/v1/auth/signup/verify", json={"email": _BODY["email"], "code": code})

    user = await _user(db_session, _BODY["email"])
    assert user is not None
    rows = await db_session.execute(select(Membership).where(Membership.user_id == user.id))
    membership = rows.scalar_one()
    assert membership.workspace_id != incumbent.workspace.id

    count = await db_session.execute(
        select(func.count()).select_from(Workspace).where(Workspace.name == "NewCo")
    )
    assert count.scalar_one() == 2


async def test_two_workspaces_may_share_a_name_but_not_a_slug(
    api: AsyncClient,
    db_session: AsyncSession,
    signup_on: FastAPI,
    mailbox: RecordingEmailSender,
    hasher: PasswordHasherService,
) -> None:
    await build_workspace(
        db_session, hasher, name="NewCo", owner_email="incumbent@newco.example.com"
    )

    await api.post("/api/v1/auth/signup", json=_BODY)
    code = _code_from(mailbox)
    await api.post("/api/v1/auth/signup/verify", json={"email": _BODY["email"], "code": code})

    rows = await db_session.execute(select(Workspace.slug).where(Workspace.name == "NewCo"))
    slugs = [row[0] for row in rows.all()]
    assert len(slugs) == len(set(slugs)) == 2


# --- the product has no vocabulary of its own --------------------------------


async def test_a_new_workspace_carries_no_industry_vocabulary(
    api: AsyncClient, db_session: AsyncSession, signup_on: FastAPI, mailbox: RecordingEmailSender
) -> None:
    """CLAUDE.md's first trap. The demo seed is a fixture, not a default, and
    nothing it invented may reach a real workspace."""
    await api.post("/api/v1/auth/signup", json=_BODY)
    code = _code_from(mailbox)
    await api.post("/api/v1/auth/signup/verify", json={"email": _BODY["email"], "code": code})

    workspace = await _workspace_named(db_session, "NewCo")
    assert workspace is not None

    rows = await db_session.execute(
        select(PermissionTemplate.name).where(PermissionTemplate.workspace_id == workspace.id)
    )
    names = " ".join(row[0] for row in rows.all()).casefold()
    for invented in ("forge", "tutor", "northwind", "admission", "interview"):
        assert invented not in names
