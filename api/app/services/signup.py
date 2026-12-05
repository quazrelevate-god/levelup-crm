"""Self-serve signup: a stranger creates their own workspace (docs/29).

This reverses a deliberate decision. `docs/07-runbook.md` §7 described the
product as invite-only — *"There is deliberately no endpoint for this"* — and
that reasoning still holds for the **first** account of a deployment, which is
why `app.bootstrap` keeps its guard. What changes here is narrower: a person
who has never heard of this deployment can create a workspace of their own.
It is off unless `SIGNUP_ENABLED` says otherwise.

**Signup never joins an existing workspace.** Every signup provisions a new
one and makes the caller its Root member. There is no code path here that
takes a workspace name, or an id, or an invite code and puts somebody inside
somebody else's tenant — that would be a tenancy breach wearing a form, and
it is the single thing this module must never learn to do.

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

**The password is never taken here.** Signup mints a SIGNUP credential and
mails the link; the password is set through the same `/set-password` page an
invited colleague uses, by the same `CredentialService.redeem`. So the mailbox
is what proves the address, and this module handles no password at all.

**Squatting, and why a repeat signup re-sends instead of failing.** The user
row has to exist to hold the token, so an unverified account is real for up to
`SIGNUP_TTL`. Somebody can therefore type an address they do not own. Two
things keep that from mattering: the account cannot be signed into (its hash
is random and undisclosed, exactly as `app.bootstrap` leaves an owner's), and
a second signup for an address whose account was never verified **re-issues
the link** rather than answering "already registered". The real owner of the
mailbox signs up, gets the mail, and takes the account; the squatter never
held anything. The cost is a workspace named whatever the squatter typed,
which its rightful owner can rename.

**The response says nothing about the address.** Identical whether it created
an account, re-sent a link, or did nothing because a verified account already
exists. `password-reset/request` is identical for the same reason: anything
else is a membership oracle, and for a B2B product "does this company use this
tool" is itself worth knowing.
"""

from __future__ import annotations

import dataclasses
import secrets

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.passwords import PasswordHasherService
from app.config import Settings
from app.models.user import PasswordResetToken, User
from app.models.workspace import Membership
from app.services.credentials import CredentialService, IssuedResetToken, TokenPurpose
from app.services.provisioning import WorkspaceProvisioner

__all__ = ["SignupOutcome", "SignupService"]


@dataclasses.dataclass(frozen=True, slots=True)
class SignupOutcome:
    """What happened, for the caller to mail and then forget.

    `issued` is None when nothing should be sent — a verified account already
    owns this address. The router must answer the same either way, so this
    distinction never reaches the response body.
    """

    user: User
    issued: IssuedResetToken | None


class SignupService:
    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self._session = session
        self._settings = settings

    async def sign_up(self, *, email: str, full_name: str, workspace_name: str) -> SignupOutcome:
        """Create a workspace and its Root owner, or re-send an unused link.

        Commits, because provisioning spans several flushes and a half-made
        workspace is worse than none. The caller mails afterwards: sending
        inside the transaction would mean a delivered link to a workspace a
        later rollback removed.
        """
        email = email.casefold()
        credentials = CredentialService(self._session)
        existing = await credentials.find_user(email)

        if existing is not None:
            return await self._resend_or_ignore(existing, credentials)

        user = User(
            email=email,
            full_name=full_name,
            # Random and never disclosed, so the account cannot be signed into
            # until the mailbox proves itself. `app.bootstrap` leaves its owner
            # the same way, for the same reason.
            password_hash=PasswordHasherService(self._settings).hash(secrets.token_urlsafe(32)),
        )
        self._session.add(user)
        await self._session.flush()

        await WorkspaceProvisioner(self._session).provision(
            name=workspace_name,
            owner=user,
            # The one thing signup does that no other caller does. See the
            # module docstring: without it, a stranger's workspace is
            # unmetered and dials on the operator's Bolna key.
            metered_rate=self._settings.signup_wallet_rate_per_minute,
        )

        issued = await credentials.issue(user=user, purpose=TokenPurpose.SIGNUP)
        await self._session.commit()
        return SignupOutcome(user=user, issued=issued)

    async def _resend_or_ignore(self, user: User, credentials: CredentialService) -> SignupOutcome:
        """An address that already has an account.

        Re-send only if that account came from a signup nobody completed. A
        verified account — or one created by an invite, or by bootstrap — is
        left alone: re-issuing there would let anybody who knows a colleague's
        address mail them a password link on demand, which is what
        `password-reset/request` is for and is rate-limited as such.
        """
        if not await self._is_unverified_signup(user):
            return SignupOutcome(user=user, issued=None)

        issued = await credentials.issue(user=user, purpose=TokenPurpose.SIGNUP)
        await self._session.commit()
        return SignupOutcome(user=user, issued=issued)

    async def _is_unverified_signup(self, user: User) -> bool:
        """Whether this account was made by a signup and never claimed.

        Read as "has a SIGNUP token that was never spent", rather than from a
        column. A spent token is the act of verification — `redeem` sets the
        password and marks it used in one step — so the token table already
        records the answer and a new `is_verified` column would be a second
        copy of it, free to disagree.

        A user with no SIGNUP token at all was invited or bootstrapped, and is
        not this method's business.
        """
        rows = await self._session.execute(
            select(PasswordResetToken.id).where(
                PasswordResetToken.user_id == user.id,
                PasswordResetToken.purpose == TokenPurpose.SIGNUP,
                PasswordResetToken.used_at.is_(None),
            )
        )
        if rows.first() is None:
            return False

        # And still owns exactly the workspace that signup gave it. Somebody
        # who was since invited elsewhere, or who has since built a team, is a real
        # user whose unused first link is no longer a reason to re-send.
        memberships = await self._session.execute(
            select(Membership.id).where(Membership.user_id == user.id)
        )
        return len(memberships.all()) == 1
