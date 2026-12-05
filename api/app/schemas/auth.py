"""Auth request and response schemas."""

from __future__ import annotations

import uuid

from pydantic import BaseModel, ConfigDict, EmailStr, Field

__all__ = [
    "ChangePasswordRequest",
    "LoginRequest",
    "LogoutRequest",
    "MeResponse",
    "MembershipSummary",
    "PasswordResetConfirm",
    "PasswordResetRequest",
    "RefreshRequest",
    "SignupRequest",
    "SignupResponse",
    "SignupVerifyRequest",
    "TokenResponse",
    "UserSummary",
    "WorkspaceSummary",
]

# Long enough to resist offline cracking of the argon2 hash, short enough that a
# password manager's generated passphrase fits.
MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 200


class SignupRequest(BaseModel):
    """Create a workspace of your own (docs/29).

    `extra="forbid"` is load-bearing rather than tidy. The one thing signup
    must never accept is a way to name an existing tenant — a `workspace_id`,
    a slug, an invite code — so a client that sends one is refused outright
    instead of having it quietly ignored. A field silently dropped today is a
    field somebody wires up tomorrow.

    The password is taken here, and what happens next depends on
    `SIGNUP_REQUIRE_EMAIL_CODE`: either the account is created outright, or
    nothing is created in `users` until a code mailed to the address comes
    back. The body is the same either way, so a client needs no knowledge of
    the deployment's configuration to post it — it reads `status` on the
    answer to learn which happened.

    **There is no `confirm_password`.** Typing it twice is a guard against a
    typo on the person's own keyboard, which the form can see and the server
    cannot: by the time two identical strings arrive here they tell us
    nothing, and a second copy of a password is a second thing to log by
    accident. The check belongs in the browser, and it is there.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    email: EmailStr
    full_name: str = Field(min_length=1, max_length=200)
    #: The new workspace's name. Duplicates are fine — `_unique_slug` gives it
    #: its own slug, because two real companies may share a name.
    workspace_name: str = Field(min_length=1, max_length=200)
    #: The same floor `/set-password` enforces. A self-chosen password on a
    #: brand-new workspace is no less worth protecting than a reset one.
    password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)


class SignupVerifyRequest(BaseModel):
    """The code from the email, and the address it was sent to.

    `extra="forbid"` for the same reason as above: this step is where the
    account is actually created, so a body that smuggles in a workspace or a
    permission template is refused rather than ignored.

    The code is exactly six digits. Validating the shape here means a
    malformed guess never reaches the attempt counter — otherwise a client
    bug, or a script posting junk, would burn a real signup's five tries.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    email: EmailStr
    code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")


class SignupResponse(BaseModel):
    """What happened, in the one word a client needs to act on.

    `status` is `"accepted"` when a code is on its way and the caller must
    enter it, and `"created"` when the account already exists and the caller
    can sign in. Which one a deployment gives is fixed by
    `SIGNUP_REQUIRE_EMAIL_CODE`; reading it from the response rather than from
    a build-time flag is what lets one frontend serve both.

    On the code path the body is **deliberately uninformative**: identical
    whether a code was sent, a previous one replaced, or nothing done because
    the address already has an account. Anything else makes signup an oracle
    for "is this person a customer", which `password-reset/request` refuses to
    be for the same reason. The one-step path cannot keep that promise — it
    answers 409 for an address in use, because it signs the caller in
    immediately — and that is named as a cost of turning the code off rather
    than smuggled in here.
    """

    model_config = ConfigDict(frozen=True)

    status: str
    message: str


class LoginRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    email: EmailStr
    password: str = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)


class RefreshRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    refresh_token: str = Field(min_length=1)


class LogoutRequest(RefreshRequest):
    """Logout revokes a specific token's family, so it needs the token."""


class ChangePasswordRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    current_password: str = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)
    new_password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)


class UserSummary(BaseModel):
    model_config = ConfigDict(frozen=True, from_attributes=True)

    id: uuid.UUID
    email: EmailStr
    full_name: str
    is_active: bool


class WorkspaceSummary(BaseModel):
    """Enough for the workspace picker; the full record comes from GET /workspaces/{id}."""

    model_config = ConfigDict(frozen=True, from_attributes=True)

    id: uuid.UUID
    name: str
    slug: str
    timezone: str
    currency: str
    default_country_code: str


class MembershipSummary(BaseModel):
    """A membership as the client needs it to pick a workspace and render nav."""

    model_config = ConfigDict(frozen=True, from_attributes=True)

    id: uuid.UUID
    workspace: WorkspaceSummary
    template_id: uuid.UUID
    template_name: str
    is_active: bool
    has_license: bool
    availability: str
    manager_id: uuid.UUID | None
    #: The operator, let in to help (docs/19).
    is_support: bool = False


class TokenResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    access_token: str
    refresh_token: str
    token_type: str
    expires_in: int
    user: UserSummary
    memberships: list[MembershipSummary]
    #: Sends the operator straight to the console after signing in (docs/19).
    is_platform_operator: bool = False


class MeResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    user: UserSummary
    memberships: list[MembershipSummary]
    #: The platform operator (docs/16): may create workspaces and change seats.
    is_platform_operator: bool = False


class ResolvedPermissions(BaseModel):
    """What `GET /me/permissions?workspace_id=` returns.

    M1 returns capabilities and the resolved visibility set. `field_grants`
    lands in M4 — the key is present and empty now so the frontend can be
    written against its final shape.
    """

    model_config = ConfigDict(frozen=True)

    workspace_id: uuid.UUID
    membership_id: uuid.UUID
    template_id: uuid.UUID
    template_name: str
    capabilities: dict[str, dict[str, bool]]
    visible_membership_ids: list[uuid.UUID]
    sees_all_members: bool
    field_grants: dict[str, list[str]] = Field(default_factory=dict)


class PasswordResetRequest(BaseModel):
    """Ask for a set-password link."""

    model_config = ConfigDict(extra="forbid")

    email: EmailStr


class PasswordResetConfirm(BaseModel):
    """Redeem a link and choose a password."""

    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1, max_length=200)
    new_password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)
