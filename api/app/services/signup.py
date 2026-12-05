"""Self-serve signup: a stranger creates their own workspace (docs/29).

This reverses a deliberate decision. `docs/07-runbook.md` §7 described the
product as invite-only — *"There is deliberately no endpoint for this"* — and
that reasoning still holds for the **first** account of a deployment, which is
why `app.bootstrap` keeps its guard. What changes here is narrower: a person
who has never heard of this deployment can create a workspace of their own.
It is off unless `SIGNUP_ENABLED` says otherwise.

**One step or two, decided by `SIGNUP_REQUIRE_EMAIL_CODE`.** The form is the
same either way: a name, an address, a company and a password.

- **Off (the default) — `create`.** The account and the workspace exist as
  soon as the form is posted. Nothing is mailed and nobody waits, which is
  what a deployment whose mail does not send actually needs. The address is
  never proved, so anybody can register one they do not own, and because the
  caller is signed in immediately an address already in use has to be refused
  out loud — which makes signup an oracle for who is a customer. Both costs
  are stated where they are paid, on `create`.
- **On — `start` then `verify`.** Nothing exists in `users` until a six-digit
  code mailed to the address comes back. The mailbox is what proves the
  address — with a code the person types rather than a link they click — and
  both of the costs above disappear.

A pending signup is therefore **not** a user row. An unverified account in
`users` would be a real account — invitable, listable, countable against a
seat limit — and anybody could reserve an address they do not own by typing
it. `SignupVerification` holds that state instead, and an abandoned signup
leaves nothing the rest of the product can see.

**Signup never joins an existing workspace.** Every signup provisions a
new one and makes the caller its Root member. There is no code path here that
takes a workspace name, or an id, or an invite code and puts somebody inside
somebody else's tenant — that would be a tenancy breach wearing a form, and it
is the single thing this module must never learn to do.

**What a new workspace gets.** Whatever `WorkspaceProvisioner` gives everyone:
four built-in fields, four stages, a default lost-reason set, the system call
dispositions, five permission templates. No industry vocabulary, because the
provisioner has none to give (CLAUDE.md's first trap).

**Plus a wallet, unlike every other caller.** At a zero balance and a non-zero
rate, so AI calls answer 402 until somebody tops it up. This is the whole
reason signup is not a thin wrapper: `WalletService.ensure_can_call` returns
early when a workspace has no wallet — *"unmetered workspaces are never
refused"* — and AI calls run on the deployment's single shared Bolna key. Open
signup over unmetered provisioning is a stranger spending the operator's call
credits, which is a funding bug rather than a permissions one and would not
have shown up in any isolation test.

**Neither secret is ever stored in a readable form.** The password is argon2
before it reaches the table, so the plaintext lives only as long as the
request that carried it. The code is a SHA-256, as reset and refresh tokens
are: six digits is a small enough space that a readable column plus one
database dump is every pending signup in the deployment.

**An address that already has an account gets no pending row and no code.**
The answer to the caller is identical anyway — `start` reports nothing about
which case it took. Anything else is a membership oracle, and for a B2B
product "does this company use this tool" is itself worth knowing. The real
owner of such an address is told separately that somebody tried, which is the
notification that matters: it is their account being typed into a form.

**Guessing is bounded on the row, not only in the rate limiter.** A budget
held against an address is one a guesser clears by waiting; one held against
an IP is one they clear by moving. `attempts` belongs to the signup itself,
and only a fresh signup resets it.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import secrets

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.passwords import PasswordHasherService
from app.config import Settings
from app.errors import api_error
from app.models.user import SignupVerification, User
from app.services.provisioning import WorkspaceProvisioner

__all__ = ["CODE_TTL", "MAX_ATTEMPTS", "SignupService", "StartedSignup"]

#: Long enough to find the mail, short enough that a code left in an unattended
#: inbox stops being a key to a new workspace within the hour.
CODE_TTL = dt.timedelta(minutes=15)

#: Six digits is a million possibilities, which sounds like a lot and is not:
#: without a cap, a script walks it. Five wrong answers kill the signup, and
#: starting over means a new code and a new mail to the real address.
MAX_ATTEMPTS = 5


def _hash_code(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def _new_code() -> str:
    """Six digits from the CSPRNG, leading zeros kept.

    `secrets`, not `random`: this is a credential, and a predictable one is a
    workspace anybody can take. Zero-padded rather than ranged from 100000, so
    every code is equally likely and `000123` is a real code rather than an
    impossible one.
    """
    return f"{secrets.randbelow(1_000_000):06d}"


@dataclasses.dataclass(frozen=True, slots=True)
class StartedSignup:
    """What the router needs to send, and nothing it could leak.

    `code` is None when there is nothing to send — the address already has an
    account. The router answers the same either way, so this distinction never
    reaches the response body.
    """

    email: str
    full_name: str
    code: str | None
    expires_at: dt.datetime | None
    #: True when the address already belongs to a real account. The router
    #: tells *that* person somebody tried, which is theirs to know; the caller
    #: filling in the form is told nothing.
    address_in_use: bool = False


class SignupService:
    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self._session = session
        self._settings = settings

    async def start(
        self,
        *,
        email: str,
        full_name: str,
        workspace_name: str,
        password: str,
        now: dt.datetime | None = None,
    ) -> StartedSignup:
        """Record a pending signup and return the code to mail.

        Creates no user and no workspace: both wait for `verify`. Commits,
        because the caller mails afterwards and a code delivered for a row a
        later rollback removed is a code that can never work.
        """
        moment = now or dt.datetime.now(dt.UTC)
        email = email.casefold()

        if await self._address_has_account(email):
            return StartedSignup(
                email=email,
                full_name=full_name,
                code=None,
                expires_at=None,
                address_in_use=True,
            )

        code = _new_code()
        expires_at = moment + CODE_TTL
        # Hashed here rather than on verification: it means the plaintext the
        # request carried is not held anywhere until the code comes back, and
        # the row is already the argon2 that `User.password_hash` will be.
        password_hash = PasswordHasherService(self._settings).hash(password)

        existing = await self._pending_for(email)
        if existing is None:
            self._session.add(
                SignupVerification(
                    email=email,
                    full_name=full_name,
                    workspace_name=workspace_name,
                    password_hash=password_hash,
                    code_hash=_hash_code(code),
                    expires_at=expires_at,
                )
            )
        else:
            # Signing up again *is* "send it again", and it is also "I typed my
            # company wrong". Replacing the row invalidates the previous code
            # and resets the attempt count in one step, so there is never a
            # second live code for one address.
            existing.full_name = full_name
            existing.workspace_name = workspace_name
            existing.password_hash = password_hash
            existing.code_hash = _hash_code(code)
            existing.expires_at = expires_at
            existing.attempts = 0
            existing.consumed_at = None

        await self._session.commit()
        return StartedSignup(email=email, full_name=full_name, code=code, expires_at=expires_at)

    async def create(
        self,
        *,
        email: str,
        full_name: str,
        workspace_name: str,
        password: str,
    ) -> User:
        """Create the account and the workspace from the form alone.

        The path taken when `SIGNUP_REQUIRE_EMAIL_CODE` is off: no pending
        row, no code, nothing mailed, nobody waiting. The password on the form
        is the account's password from this moment.

        **The address is not proved, and this is the one place in the product
        that is true.** Everybody else arrives through an invitation somebody
        with an account sent, or through a reset link delivered to the address
        itself. Here the only evidence that the person owns what they typed is
        that they typed it, so a deployment running this way has accounts whose
        addresses may belong to somebody else entirely. That is what the flag
        buys back.

        **Refuses an address that already has an account, out loud.** The
        two-step path can stay silent about it because the real owner is mailed
        instead and the caller is simply never let in. Here there is no mail
        and the form signs the caller in the moment this returns — so staying
        silent would mean trying to sign in with a password that address never
        had, and showing somebody their own address as a failed login. The cost
        is that signup then answers "yes" to *is this address a customer*, for
        anybody who asks one address at a time. It is the plainer half of the
        same trade: with a code, neither this nor the unproved address holds.
        """
        email = email.casefold()

        if await self._address_has_account(email):
            raise api_error(
                409,
                "email_taken",
                "That email address already has an account. Sign in instead, "
                "or use 'Forgotten your password?' on the sign-in page.",
            )

        user = User(
            email=email,
            full_name=full_name,
            password_hash=PasswordHasherService(self._settings).hash(password),
        )
        self._session.add(user)
        await self._session.flush()

        await WorkspaceProvisioner(self._session).provision(
            name=workspace_name,
            owner=user,
            # Metered for the same reason as the verified path, and the reason
            # has nothing to do with how the address was proved: AI calls run
            # on the deployment's one shared Bolna key, and an unmetered
            # workspace spends the operator's credits.
            metered_rate=self._settings.signup_wallet_rate_per_minute,
        )

        await self._session.commit()
        return user

    async def verify(self, *, email: str, code: str, now: dt.datetime | None = None) -> User:
        """Spend a code, create the account and provision the workspace.

        Every failure answers the same way. Distinguishing "wrong code" from
        "expired" from "no such signup" would tell somebody working through a
        list of addresses which ones had a signup in flight.
        """
        moment = now or dt.datetime.now(dt.UTC)
        email = email.casefold()

        pending = await self._pending_for(email)
        if (
            pending is None
            or pending.consumed_at is not None
            or pending.expires_at <= moment
            or pending.attempts >= MAX_ATTEMPTS
        ):
            raise self._rejected()

        if not secrets.compare_digest(pending.code_hash, _hash_code(code)):
            # Counted before the raise, and committed: a wrong guess that
            # rolled back with the error would be a free guess.
            pending.attempts += 1
            await self._session.commit()
            raise self._rejected()

        # Re-checked at the moment of creation, not only at `start`. The two
        # steps are minutes apart, and an invitation the person accepted in
        # between would otherwise collide with the unique address here.
        if await self._address_has_account(email):
            pending.consumed_at = moment
            await self._session.commit()
            raise self._rejected()

        user = User(
            email=email,
            full_name=pending.full_name,
            # Chosen on the form, hashed at `start`, carried through unread.
            password_hash=pending.password_hash,
        )
        self._session.add(user)
        await self._session.flush()

        await WorkspaceProvisioner(self._session).provision(
            name=pending.workspace_name,
            owner=user,
            # The one thing signup does that no other caller does. See the
            # module docstring: without it, a stranger's workspace is
            # unmetered and dials on the operator's Bolna key.
            metered_rate=self._settings.signup_wallet_rate_per_minute,
        )

        pending.consumed_at = moment
        await self._session.commit()
        return user

    def _rejected(self) -> Exception:
        """One answer for every way a code can fail to work."""
        return api_error(
            400,
            "invalid_code",
            "That code is not valid. It may have expired or already been used — "
            "start again to get a new one.",
        )

    async def _pending_for(self, email: str) -> SignupVerification | None:
        rows = await self._session.execute(
            select(SignupVerification).where(SignupVerification.email == email)
        )
        return rows.scalar_one_or_none()

    async def _address_has_account(self, email: str) -> bool:
        rows = await self._session.execute(select(User.id).where(User.email == email))
        return rows.first() is not None
