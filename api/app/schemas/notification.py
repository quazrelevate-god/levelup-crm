"""Request/response models for the notification endpoints (M11).

`message` is built per request and is not a stored column — see
`app/services/notifications.py` for why. The lead reference carries only the
headline a reader is allowed to see, so a notification cannot name a field the
reader lacks View on.
"""

from __future__ import annotations

import datetime as dt
import uuid

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "NotificationMarkRead",
    "NotificationRead",
    "UnreadCountRead",
]


class NotificationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: str
    #: Assembled server-side from this reader's projected view of the lead.
    message: str
    #: The lead's headline field, or null when the lead is gone or no longer
    #: visible to this reader. The notification is still listed either way.
    lead_headline: str | None
    lead_id: uuid.UUID | None
    call_id: uuid.UUID | None
    read_at: dt.datetime | None
    created_at: dt.datetime


class NotificationMarkRead(BaseModel):
    """Some, or — with `all` — every unread one."""

    notification_ids: list[uuid.UUID] = Field(default_factory=list, max_length=200)
    all: bool = False


class UnreadCountRead(BaseModel):
    """The badge. Its own endpoint because it is polled far more than the list."""

    unread: int
