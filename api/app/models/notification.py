"""In-app notifications, addressed to one membership (M11).

One row per recipient per event, not one row per event. The product has to
render an unread *count* per person, and a shared workspace-wide list cannot
carry per-person read state — so the fan-out happens at write time and
`read_at` lives on the row that belongs to the reader.

**No rendered message is stored.** The row holds the kind and the ids, and the
sentence is built when it is read. Storing "Rahul Kumar submitted the Banking
Foundation Course form" would bake one reader's field permissions into a row
that other people read, which is precisely the leak rule 3 exists to prevent:
the writer may see the course field and the reader may not. The message is
assembled per request from fields that have already passed through
`FieldProjectionService`, exactly as `VoiceCallLeadRef` already does for the
call history.

**`kind` is a product enum, not workspace configuration.** The four kinds
correspond to events the *product* raises — a lead arrived, an AI call
finished, an AI call failed, an extraction disagreed with stored data. None of
them names a customer's vocabulary, which is what keeps this consistent with
"configuration is data": `SystemActionKind` is in code for the same reason.

Notifications are internal, so they do not go through the outbox — rule 8 is
about calling somebody else's server from a request handler, and this writes a
row in the same transaction as the mutation that caused it.
"""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import DateTime, ForeignKey, Index, text
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.enums import NotificationKind
from app.models.mixins import TenantModel

notification_kind_enum = SAEnum(NotificationKind, name="notification_kind", native_enum=True)


class Notification(TenantModel):
    """One unread-able item in one member's bell."""

    __tablename__ = "notifications"
    __table_args__ = (
        # The bell's own query: this member's notifications, newest first.
        # Partial on unread because the count badge is read far more often
        # than the list, and it only ever counts unread rows.
        Index(
            "notifications_ws_recipient_created_idx",
            "workspace_id",
            "recipient_id",
            text("created_at DESC"),
        ),
        Index(
            "notifications_ws_recipient_unread_idx",
            "workspace_id",
            "recipient_id",
            postgresql_where=text("read_at IS NULL"),
        ),
    )

    #: Who this one is for. Cascades with the membership: a removed member's
    #: bell goes with them, and nothing else references these rows.
    recipient_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("memberships.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind: Mapped[NotificationKind] = mapped_column(notification_kind_enum, nullable=False)

    #: What it is about. Both nullable because not every kind has both, and
    #: both `SET NULL` because a notification outliving its subject is still
    #: readable — it just stops being a link.
    lead_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("leads.id", ondelete="SET NULL")
    )
    call_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("voice_call_executions.id", ondelete="SET NULL")
    )

    #: Non-lead facts the sentence needs, e.g. the field labels an extraction
    #: disagreed on, or a provider's failure reason. Never a lead field value:
    #: those are projected at read time from the lead itself.
    context: Mapped[dict[str, object]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )

    #: Null until read. Not a boolean, because "when" is worth having and
    #: costs the same.
    read_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
