"""The one workspace setting the voice automation reads.

`workspace.settings` is an open JSONB bag. Rather than make all of it writable
— which would let any admin put anything anywhere and give the product no way
to validate it — this module owns one namespace inside it, and both the writer
(`settings/voice-outcome-stages`) and the reader (`VoiceCallService`) go
through here. Nothing else in `settings` is touched by either.

No I/O: these are dictionary operations on an already-loaded workspace row, so
they are unit-testable without a database and the caller keeps control of the
transaction.
"""

from __future__ import annotations

import uuid
from typing import Any

__all__ = [
    "OUTCOME_ANSWERED",
    "OUTCOME_UNANSWERED",
    "RETRY_DEFAULT_ATTEMPTS",
    "RETRY_DEFAULT_MINUTES",
    "RETRY_MAX_ATTEMPTS",
    "VOICE_AUTO_CALL",
    "VOICE_OUTCOME_STAGES",
    "VOICE_RETRY_UNANSWERED",
    "clear_outcome_stages",
    "read_auto_call",
    "read_outcome_stages",
    "read_retry_unanswered",
    "write_auto_call",
    "write_outcome_stages",
    "write_retry_unanswered",
]

#: Where a workspace says which stage a finished AI call should move a lead to.
#: `workspace.settings[VOICE_OUTCOME_STAGES] = {"answered": <id>, "unanswered": <id>}`
#:
#: Stage *ids*, configured per workspace, because stage labels are the
#: customer's vocabulary and not the product's. One workspace's "Contacted" is
#: another's "Spoke to" or "Qualified", and a workspace with no equivalent of
#: either stage simply does not get the behaviour — which is what an absent
#: key means. Nothing here is hardcoded and no stage is ever created.
VOICE_OUTCOME_STAGES = "voice_outcome_stages"
OUTCOME_ANSWERED = "answered"
OUTCOME_UNANSWERED = "unanswered"


def read_outcome_stages(settings: Any) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """`(answered, unanswered)` from a workspace's settings, or `(None, None)`.

    Tolerant on purpose. A malformed mapping disables the behaviour rather than
    raising: this is read on the webhook path, and a settings typo must never
    cost a call result. The endpoint is where bad input is refused.
    """
    raw = (settings or {}).get(VOICE_OUTCOME_STAGES) if isinstance(settings, dict) else None
    if not isinstance(raw, dict):
        return None, None

    def one(key: str) -> uuid.UUID | None:
        value = raw.get(key)
        if not value:
            return None
        try:
            return uuid.UUID(str(value))
        except ValueError:
            return None

    return one(OUTCOME_ANSWERED), one(OUTCOME_UNANSWERED)


def write_outcome_stages(
    settings: Any, *, answered: uuid.UUID, unanswered: uuid.UUID
) -> dict[str, Any]:
    """The settings dict with this namespace replaced and everything else kept.

    Returns a new dict rather than mutating in place, so SQLAlchemy sees the
    JSONB column change — an in-place edit of a mutable column value is not
    reliably detected.
    """
    existing = dict(settings) if isinstance(settings, dict) else {}
    existing[VOICE_OUTCOME_STAGES] = {
        OUTCOME_ANSWERED: str(answered),
        OUTCOME_UNANSWERED: str(unanswered),
    }
    return existing


def clear_outcome_stages(settings: Any) -> dict[str, Any]:
    """The settings dict with this namespace removed and everything else kept."""
    existing = dict(settings) if isinstance(settings, dict) else {}
    existing.pop(VOICE_OUTCOME_STAGES, None)
    return existing


#: Leads the AI must never ring, as a filter rule the workspace writes —
#: "fee status is Paid", "stage is Enrolled". A safety net under every call the
#: CRM places, whoever or whatever asked for it. `{}` or absent: no exclusions.
VOICE_NEVER_CALL = "voice_never_call"


def read_never_call(settings: Any) -> dict[str, Any]:
    raw = (settings or {}).get(VOICE_NEVER_CALL) if isinstance(settings, dict) else None
    return dict(raw) if isinstance(raw, dict) else {}


def write_never_call(settings: Any, conditions: dict[str, Any]) -> dict[str, Any]:
    """The settings dict with this namespace replaced and everything else kept."""
    existing = dict(settings) if isinstance(settings, dict) else {}
    if conditions:
        existing[VOICE_NEVER_CALL] = conditions
    else:
        existing.pop(VOICE_NEVER_CALL, None)
    return existing


#: Book the AI call a lead asks for (docs/22). `{"enabled": bool, "field_key":
#: <the lead field the call's extraction writes the requested time into>}`.
#: Which field is the workspace's choice — its schema, its words. Off unless
#: switched on: nothing dials a lead on its own until someone decides it may.
VOICE_AUTO_CALLBACK = "voice_auto_callback"


def read_auto_callback(settings: Any) -> tuple[bool, str | None]:
    raw = (settings or {}).get(VOICE_AUTO_CALLBACK) if isinstance(settings, dict) else None
    if not isinstance(raw, dict):
        return False, None
    key = raw.get("field_key")
    return bool(raw.get("enabled")) and bool(key), str(key) if key else None


def write_auto_callback(settings: Any, *, enabled: bool, field_key: str | None) -> dict[str, Any]:
    existing = dict(settings) if isinstance(settings, dict) else {}
    existing[VOICE_AUTO_CALLBACK] = {"enabled": enabled, "field_key": field_key}
    return existing


#: Call new leads without anybody pressing a button (docs/30).
#: `{"enabled": bool}`. When on, the worker queues every lead sitting in the
#: workspace's **initial** stage that the AI has never rung, so a lead that
#: arrives by import, by form or by hand is called within the minute.
#:
#: Keyed on `StageKind.INITIAL` rather than a label, like the outcome stages
#: above: "New" is this customer's word and another's may be "Fresh" or
#: "Enquiry". Off unless switched on — the same rule as every other automation
#: here: nothing dials a lead on its own until someone decides it may.
VOICE_AUTO_CALL = "voice_auto_call"


def read_auto_call(settings: Any) -> bool:
    raw = (settings or {}).get(VOICE_AUTO_CALL) if isinstance(settings, dict) else None
    return bool(raw.get("enabled")) if isinstance(raw, dict) else False


def write_auto_call(settings: Any, *, enabled: bool) -> dict[str, Any]:
    existing = dict(settings) if isinstance(settings, dict) else {}
    existing[VOICE_AUTO_CALL] = {"enabled": enabled}
    return existing


#: Ring again, later, a lead the AI could not reach (docs/30).
#: `{"enabled": bool, "after_minutes": int, "max_attempts": int}`.
#:
#: Only a **failed** call earns a retry — busy, no answer, switched off. A call
#: that connected and went nowhere was answered, and ringing that person again
#: a quarter of an hour later is harassment, not follow-up. `max_attempts`
#: counts retries already booked for that lead in the last day, so a number
#: that never answers is not rung forever.
VOICE_RETRY_UNANSWERED = "voice_retry_unanswered"
RETRY_DEFAULT_MINUTES = 15
RETRY_DEFAULT_ATTEMPTS = 1
RETRY_MAX_ATTEMPTS = 5


def read_retry_unanswered(settings: Any) -> tuple[bool, int, int]:
    """`(enabled, after_minutes, max_attempts)`, with the defaults applied."""
    raw = (settings or {}).get(VOICE_RETRY_UNANSWERED) if isinstance(settings, dict) else None
    if not isinstance(raw, dict):
        return False, RETRY_DEFAULT_MINUTES, RETRY_DEFAULT_ATTEMPTS
    minutes = raw.get("after_minutes")
    attempts = raw.get("max_attempts")
    return (
        bool(raw.get("enabled")),
        int(minutes) if isinstance(minutes, int) and minutes > 0 else RETRY_DEFAULT_MINUTES,
        int(attempts) if isinstance(attempts, int) and attempts > 0 else RETRY_DEFAULT_ATTEMPTS,
    )


def write_retry_unanswered(
    settings: Any, *, enabled: bool, after_minutes: int, max_attempts: int
) -> dict[str, Any]:
    existing = dict(settings) if isinstance(settings, dict) else {}
    existing[VOICE_RETRY_UNANSWERED] = {
        "enabled": enabled,
        "after_minutes": after_minutes,
        "max_attempts": max_attempts,
    }
    return existing
