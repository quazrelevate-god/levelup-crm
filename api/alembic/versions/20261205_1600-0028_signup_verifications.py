"""Pending self-serve signups (docs/29).

Revision ID: 0028_signup_verifications
Revises: 0027_extraction_reviews

One new table, holding the gap between "somebody filled in the signup form"
and "somebody proved they can read mail at that address". Nothing existing is
altered, and a deployment with `SIGNUP_ENABLED` false never writes a row.

The table is deliberately **not** a flag on `users`. An unverified row in
`users` would be a real account — invitable, listable, countable against a
seat limit — and would let anybody reserve an address they do not own by
typing it into a form. Keeping the pending state in its own table means an
abandoned signup leaves nothing behind that the rest of the product can see.

`email` is CITEXT and unique, which is load-bearing twice over: it matches how
`users.email` compares, so a pending `Alice@` and an existing `alice@` are the
same address; and one row per address is what makes "send the code again" need
no endpoint — submitting the form again replaces the row, which invalidates
the previous code and resets `attempts` in one step.

Neither secret is stored in a readable form. `password_hash` is argon2, the
same value that becomes `users.password_hash` on verification. `code_hash` is
the SHA-256 of a six-digit code, as reset and refresh tokens are hashed: six
digits is a space small enough that a readable column plus one database dump
would hand over every pending signup at once.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0028_signup_verifications"
down_revision = "0027_extraction_reviews"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "signup_verifications",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("email", postgresql.CITEXT(), nullable=False, unique=True),
        sa.Column("full_name", sa.String(200), nullable=False),
        sa.Column("workspace_name", sa.String(200), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("code_hash", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        # Counted on the row, not only in the rate limiter: a budget held in
        # Redis against an address is one a guesser clears by waiting, and one
        # held against an IP is one they clear by moving. This one belongs to
        # the signup itself and only a fresh signup resets it.
        sa.Column("attempts", sa.SmallInteger(), nullable=False, server_default=sa.text("0")),
        # Kept after use, so a replayed code answers "already spent" internally
        # rather than looking like a code that never existed.
        sa.Column("consumed_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    # For the sweep of expired rows. There is no workspace_id to lead with:
    # this table predates the workspace it will create, which is the one place
    # in the product where that is true.
    op.create_index("ix_signup_verifications_expiry", "signup_verifications", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_signup_verifications_expiry", table_name="signup_verifications")
    op.drop_table("signup_verifications")
