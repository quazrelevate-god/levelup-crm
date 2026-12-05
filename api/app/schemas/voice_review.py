"""Request and response models for the extraction review queue (docs/18)."""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.enums import ExtractionReviewStatus
from app.services.voice_review import AUTO_WRITE, REVIEW

__all__ = [
    "ExtractionModeRead",
    "ExtractionModeUpdate",
    "ExtractionReviewDecisionResult",
    "ExtractionReviewRead",
    "PendingReviewCount",
    "ReviewAccept",
    "ReviewReject",
]


class ExtractionModeUpdate(BaseModel):
    """Which mode this workspace runs extractions in."""

    model_config = ConfigDict(extra="forbid")

    mode: str = Field(pattern=f"^({AUTO_WRITE}|{REVIEW})$")


class ExtractionModeRead(BaseModel):
    """The mode, plus how much is waiting in it.

    `pending` rides along because the settings screen's whole question is "is
    it safe to switch this off", and the honest answer depends on whether
    anybody is still holding a queue.
    """

    mode: str
    pending: int


class ExtractionReviewRead(BaseModel):
    """One queued extraction, as a reviewer sees it.

    Both values are present because the comparison is the point. They are only
    ever sent to a caller who may `View` the field — the queue is filtered
    before it is serialised (rule 3).
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    lead_id: uuid.UUID
    call_id: uuid.UUID
    #: The Bolna disposition, verbatim: which question produced this answer.
    disposition_name: str
    target_field_key: str
    #: The field's own label, resolved for display so the UI does not have to
    #: hold a second copy of the workspace's schema.
    target_field_label: str | None = None
    extracted_value: Any = None
    #: What the field held when the call finished, not what it holds now.
    original_value: Any = None
    confidence: Decimal | None = None
    status: ExtractionReviewStatus
    accepted_value: Any = None
    rejection_reason: str | None = None
    decided_at: dt.datetime | None = None
    decided_by_id: uuid.UUID | None = None
    created_at: dt.datetime


class ReviewAccept(BaseModel):
    """Accept, optionally with a correction.

    `value` absent means "as extracted". Present means the reviewer edited it
    before agreeing, which is the third verb in accept/edit/reject. An explicit
    null is refused: blanking a field is the overwrite this mode exists to
    prevent, and a reviewer who means it can clear the field on the lead.
    """

    model_config = ConfigDict(extra="forbid")

    value: Any = None

    @model_validator(mode="after")
    def _no_explicit_null(self) -> ReviewAccept:
        if "value" in self.model_fields_set and self.value is None:
            raise ValueError("value cannot be null; omit it to accept as extracted")
        return self


class ReviewReject(BaseModel):
    """Reject, optionally saying why.

    Optional because a required reason is answered with "n" and tells nobody
    anything.
    """

    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=500)


class ExtractionReviewDecisionResult(BaseModel):
    """What the decision did.

    `stale` is the conflict report. The write still happened — the reviewer saw
    both values and said yes — but agreeing to replace "no answer" is not
    agreeing to replace somebody's later correction, so the caller is told.
    """

    review: ExtractionReviewRead
    stale: bool
    pending: int


class PendingReviewCount(BaseModel):
    """The queue badge."""

    pending: int
