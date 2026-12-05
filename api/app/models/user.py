"""Users and refresh tokens.

Users are global to the deployment. Permissions attach to a `Membership` in a
workspace, never to a user — the same person can be an Admin in one workspace
and a Caller in another.

Refresh tokens are stored server-side so rotation can invalidate the previous
token in a family. Access tokens stay stateless JWTs; only refresh state hits
the database.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import CITEXT, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.mixins import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.workspace import Membership


class User(Base, TimestampMixin):
    """A person who can sign in.

    `email` is `citext`: authenticating one casing and duplicating another is a
    classic account-takeover-adjacent bug. `password_hash` holds an argon2id
    encoded string, which carries its own parameters — nothing else to store.
    """

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    email: Mapped[str] = mapped_column(CITEXT(), nullable=False, unique=True)
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )

    memberships: Mapped[list[Membership]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )


class RefreshToken(Base):
    """One refresh token in a rotation family.

    A family is the chain of tokens descending from a single login. Presenting
    an already-rotated token means the token leaked and is being replayed, so
    the whole family is revoked rather than just that row. Only the SHA-256 of
    the token is stored.
    """

    __tablename__ = "refresh_tokens"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    family_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    issued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Set on rotation or logout. Rows are never deleted — the history is what
    # makes replay detection possible.
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PasswordResetToken(Base):
    """A single-use credential for setting a password (M11).

    Two flows share this table, because they are the same act — proving control
    of an address and choosing a password:

    - **an invitation**, which is how every account in this product is created;
      invite-only means there is no other route in
    - **a forgotten password**

    They differ only in how long the token lives. An invite has to survive a
    weekend in somebody's inbox; a reset the person just asked for does not, and
    a long window on an unrequested email is a long window for a leaked mailbox.

    Only the SHA-256 is stored, exactly as refresh tokens are. A reset token is
    a bearer credential for the account — a readable copy in the database would
    let anyone with a database dump become any user.
    """

    __tablename__ = "password_reset_tokens"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    #: INVITE or RESET — only the lifetime differs, but the audit answer to
    #: "how did this account come to exist" should not have to be inferred.
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)
    issued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: Single use. Set on redemption; the row is kept because "this token was
    #: already spent" is a different answer from "no such token", and only the
    #: first is evidence of a replay.
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_password_reset_active", "user_id", "expires_at"),)


class SignupVerification(Base, TimestampMixin):
    """A signup waiting on its emailed code (docs/29).

    Self-serve signup takes a password on the form and proves the address with
    a one-time code, so between the two steps there is a person who has chosen
    a password but has not yet shown they can read mail sent to the address
    they typed. This row is that in-between state, and it is deliberately not
    a `User`: an unverified account in `users` would be a real account — it
    could be invited, listed, counted against a seat limit, and it would let
    anybody reserve an address they do not own simply by typing it.

    **The password is already hashed here.** It is argon2, the same hash that
    will become `User.password_hash` on verification, so the plaintext exists
    only for the length of the request that carried it. Nothing in this table
    is reversible.

    **The code is stored as a SHA-256**, exactly as reset tokens and refresh
    tokens are. Six digits is a small space — a readable column plus a database
    dump would be every pending signup in the deployment.

    One row per address, which is what makes "send me the code again" need no
    endpoint of its own: signing up a second time replaces the row, invalidates
    the previous code, and resets the attempt count.
    """

    __tablename__ = "signup_verifications"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    #: CITEXT, so a second signup as Alice@ replaces the row made by alice@
    #: rather than sitting beside it with a code of its own.
    email: Mapped[str] = mapped_column(CITEXT, nullable=False, unique=True)
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    #: What the workspace will be called. Held rather than created, because a
    #: workspace that exists before anyone proved the address is a workspace
    #: a stranger can squat with a name they do not own.
    workspace_name: Mapped[str] = mapped_column(String(200), nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    code_hash: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: Six digits is a million guesses, which is nothing. Attempts are counted
    #: on the row rather than only in the rate limiter, so the budget survives
    #: a guesser who changes address and cannot be lifted by waiting.
    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("0"))
    #: Set when the account is created. The row is kept so a replayed code is
    #: distinguishable from one that never existed.
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_signup_verifications_expiry", "expires_at"),)
