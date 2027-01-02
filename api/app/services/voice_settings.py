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
    "SWEEP_DEFAULT_MINUTES",
    "SWEEP_MAX_MINUTES",
    "VOICE_AUTO_CALL",
    "VOICE_CONFIRM_SWEEP",
    "VOICE_IGNORE_CALLING_HOURS",
    "VOICE_OUTCOME_STAGES",
    "VOICE_RETRY_UNANSWERED",
    "clear_outcome_stages",
    "read_auto_call",
    "read_confirm_sweep",
    "read_ignore_calling_hours",
    "read_outcome_stages",
    "read_retry_unanswered",
    "write_auto_call",
    "write_confirm_sweep",
    "write_ignore_calling_hours",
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


#: Ring the leads who said they would come back to you, before the day ends.
#: `{"enabled": bool, "stage_id": str | None, "minutes_before_end": int}`
#:
#: A lead who answered "let me ask my parents" is parked in a stage of the
#: workspace's choosing and rung again a few hours later. Some of those calls
#: are not answered either, and the day runs out. This is the last pass: a
#: while before calling hours close, every lead still sitting in that stage is
#: queued once more, so nobody is left hanging overnight on a promise.
#:
#: **The stage is an id the workspace picks**, like the outcome stages above.
#: "Yet to Confirm" is this customer's word; the product has no opinion about
#: it and will not invent the stage. No stage chosen means the pass does
#: nothing, which is also what `enabled: false` means.
#:
#: `minutes_before_end` is counted back from the deployment's calling-hours
#: end in the **workspace's** timezone. With no calling hours configured there
#: is no end to count back from, and the pass stays quiet rather than guessing
#: one.
VOICE_CONFIRM_SWEEP = "voice_confirm_sweep"

#: Two hours before close: long enough that an unanswered sweep call can still
#: be retried once inside the window, short enough to be the end of the day.
SWEEP_DEFAULT_MINUTES = 120
SWEEP_MAX_MINUTES = 480


def read_confirm_sweep(settings: Any) -> tuple[bool, uuid.UUID | None, int]:
    """`(enabled, stage_id, minutes_before_end)`; tolerant of a malformed value.

    Read on the worker's path, so a settings typo disables the pass rather
    than raising and taking the whole scheduling tick with it.
    """
    raw = (settings or {}).get(VOICE_CONFIRM_SWEEP) if isinstance(settings, dict) else None
    if not isinstance(raw, dict):
        return False, None, SWEEP_DEFAULT_MINUTES
    stage: uuid.UUID | None = None
    value = raw.get("stage_id")
    if value:
        try:
            stage = uuid.UUID(str(value))
        except ValueError:
            stage = None
    try:
        span = int(str(raw.get("minutes_before_end")))
    except (TypeError, ValueError):
        span = SWEEP_DEFAULT_MINUTES
    if not 1 <= span <= SWEEP_MAX_MINUTES:
        span = SWEEP_DEFAULT_MINUTES
    return bool(raw.get("enabled")) and stage is not None, stage, span


def write_confirm_sweep(
    settings: Any,
    *,
    enabled: bool,
    stage_id: uuid.UUID | None,
    minutes_before_end: int,
) -> dict[str, Any]:
    existing = dict(settings) if isinstance(settings, dict) else {}
    existing[VOICE_CONFIRM_SWEEP] = {
        "enabled": enabled,
        "stage_id": str(stage_id) if stage_id else None,
        "minutes_before_end": minutes_before_end,
    }
    return existing


# --- the calling-hours exemption -------------------------------------------------------------

#: Set only from the operator console. A workspace admin cannot reach it: the
#: 09:00-21:00 window exists for the people being called, not for the client's
#: convenience, so the client must not be able to lift it from inside their own
#: CRM. `routers/voice._calling_hours_for` already lets the operator through on
#: an interactive call; this is the same exemption for the worker, which places
#: scheduled calls with no user at all and so has nobody to check.
VOICE_IGNORE_CALLING_HOURS = "voice_ignore_calling_hours"


def read_ignore_calling_hours(settings: Any) -> bool:
    """Whether this workspace's scheduled calls may be placed at any hour."""
    if not isinstance(settings, dict):
        return False
    return settings.get(VOICE_IGNORE_CALLING_HOURS) is True


def write_ignore_calling_hours(settings: Any, *, enabled: bool) -> dict[str, Any]:
    existing = dict(settings or {})
    if enabled:
        existing[VOICE_IGNORE_CALLING_HOURS] = True
    else:
        # Removed rather than stored as `false`, so a workspace that was never
        # exempt and one whose exemption was lifted read identically.
        existing.pop(VOICE_IGNORE_CALLING_HOURS, None)
    return existing
