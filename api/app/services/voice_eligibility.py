"""Whether a lead may be called right now — consent, and the calling window.

Two checks stand between an operator pressing "Initiate AI Call" and Bolna
dialling a real person. Both are workspace configuration, and both live in one
namespace inside `workspace.settings`, the same way `voice_settings.py` owns
`voice_outcome_stages`:

    workspace.settings["voice_call_eligibility"] = {
        "consent_field_id": "<uuid>",             # optional
        "window": {                                # optional
            "start": "09:00",
            "end": "20:00",
            "weekdays": [0, 1, 2, 3, 4],
        },
    }

**Absent means off.** A workspace that has configured neither key gets no gate
and every call goes through, which is today's behaviour and must stay the
default — switching on a refusal for every existing workspace because the
product shipped a feature is not an upgrade. Opting in is one PUT.

**A broken configuration fails closed.** This is the one place in the voice
path where that is the right direction. `voice_extraction.py` degrades to a
timeline note when its target field has gone, because the cost of being wrong
is a missing value. Here the cost of being wrong is an unconsented call to a
real phone number, so a `consent_field_id` pointing at a field that has been
deleted or hidden refuses the call (`consent_field_missing`) rather
than waving it through. `tenancy/features.py` makes the same choice for the
same reason: a typo should close a door, not open one.

**The window is evaluated in the workspace's timezone** (rule 10), never the
server's and never the browser's. A workspace in Asia/Kolkata calling between
09:00 and 20:00 means nine in the morning where its leads are.

No I/O in the pure functions: `read`, `write` and `clear` are dictionary
operations on an already-loaded workspace row, and `evaluate` takes the lead's
value and the current time as arguments. The one function that touches the
database, `EligibilityService.check`, does so only to resolve the configured
field id to the key `lead.values` is actually keyed by — through
`ScopedSession`, so that lookup cannot reach another workspace's field.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import uuid
import zoneinfo
from typing import Any

from app.models.field import LeadField
from app.models.lead import Lead
from app.models.workspace import Workspace
from app.tenancy.session import ScopedSession

__all__ = [
    "VOICE_CALL_ELIGIBILITY",
    "CallingWindow",
    "EligibilityConfig",
    "EligibilityDecision",
    "EligibilityService",
    "clear_eligibility",
    "read_eligibility",
    "write_eligibility",
]

#: The namespace this module owns inside `workspace.settings`. Nothing else in
#: `settings` is read or written here.
VOICE_CALL_ELIGIBILITY = "voice_call_eligibility"

#: Monday is 0, matching `datetime.date.weekday()`. Stored as integers rather
#: than names so no locale or language enters a stored value.
_ALL_WEEKDAYS: frozenset[int] = frozenset(range(7))


@dataclasses.dataclass(frozen=True, slots=True)
class CallingWindow:
    """The hours a workspace permits calls, in its own timezone.

    `start == end` is an empty window, not a 24-hour one: a workspace that
    wants no restriction removes the window instead of describing one that
    spans the whole day, and reading "09:00 to 09:00" as "always" would make
    an obvious typo mean its opposite.

    `start > end` wraps midnight (22:00 → 06:00). Unusual for a counselling
    line, but describing it is unambiguous and refusing it would be an
    arbitrary limit.
    """

    start: dt.time
    end: dt.time
    weekdays: frozenset[int] = _ALL_WEEKDAYS

    def allows_day(self, moment: dt.datetime) -> bool:
        """Whether this weekday is one the workspace calls on at all."""
        return moment.date().weekday() in self.weekdays

    def contains(self, moment: dt.datetime) -> bool:
        """Whether a workspace-local datetime falls inside this window."""
        if not self.allows_day(moment):
            return False
        now = moment.time()
        if self.start == self.end:
            return False
        if self.start < self.end:
            return self.start <= now < self.end
        # Wrapped: inside means after the start OR before the end.
        return now >= self.start or now < self.end

    def describe(self) -> str:
        return f"{self.start:%H:%M}-{self.end:%H:%M}"


@dataclasses.dataclass(frozen=True, slots=True)
class EligibilityConfig:
    """What a workspace has configured. Both parts optional, independently."""

    consent_field_id: uuid.UUID | None = None
    window: CallingWindow | None = None

    @property
    def is_empty(self) -> bool:
        return self.consent_field_id is None and self.window is None


@dataclasses.dataclass(frozen=True, slots=True)
class EligibilityDecision:
    """Allowed, or refused with a code the API can return verbatim.

    `message` is operator-facing and deliberately says nothing about the
    consent *value* — only that the gate refused. The caller may not hold
    `View` on the consent field, and a 403 body is not a way around field
    permissions (rule 3).
    """

    allowed: bool
    code: str | None = None
    message: str | None = None

    @classmethod
    def ok(cls) -> EligibilityDecision:
        return cls(allowed=True)

    @classmethod
    def refuse(cls, code: str, message: str) -> EligibilityDecision:
        return cls(allowed=False, code=code, message=message)


# --- the settings namespace ------------------------------------------------


def read_eligibility(settings: Any) -> EligibilityConfig:
    """Parse the namespace out of a settings bag.

    Tolerant, like `read_outcome_stages`: anything malformed is treated as
    absent for *that key only*, so a corrupted window does not also discard a
    perfectly good consent field. Note that tolerance here cannot open the
    gate — an unparseable `consent_field_id` becomes `None`, which means "no
    consent check configured", and that is the same answer as never having
    configured one. The endpoint is where bad input is refused, so a value can
    only get in here by being edited around the API.
    """
    raw = (settings or {}).get(VOICE_CALL_ELIGIBILITY) if isinstance(settings, dict) else None
    if not isinstance(raw, dict):
        return EligibilityConfig()
    return EligibilityConfig(
        consent_field_id=_parse_uuid(raw.get("consent_field_id")),
        window=_parse_window(raw.get("window")),
    )


def write_eligibility(settings: Any, config: EligibilityConfig) -> dict[str, Any]:
    """The settings dict with this namespace replaced, everything else kept.

    A new dict, not an in-place edit: SQLAlchemy does not reliably detect a
    mutation inside a JSONB column's existing value.
    """
    existing = dict(settings) if isinstance(settings, dict) else {}
    stored: dict[str, Any] = {}
    if config.consent_field_id is not None:
        stored["consent_field_id"] = str(config.consent_field_id)
    if config.window is not None:
        stored["window"] = {
            "start": f"{config.window.start:%H:%M}",
            "end": f"{config.window.end:%H:%M}",
            "weekdays": sorted(config.window.weekdays),
        }
    if not stored:
        existing.pop(VOICE_CALL_ELIGIBILITY, None)
        return existing
    existing[VOICE_CALL_ELIGIBILITY] = stored
    return existing


def clear_eligibility(settings: Any) -> dict[str, Any]:
    """The settings dict with this namespace removed, everything else kept."""
    existing = dict(settings) if isinstance(settings, dict) else {}
    existing.pop(VOICE_CALL_ELIGIBILITY, None)
    return existing


def _parse_uuid(value: Any) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _parse_time(value: Any) -> dt.time | None:
    if not isinstance(value, str):
        return None
    try:
        return dt.time.fromisoformat(value)
    except ValueError:
        return None


def _parse_window(raw: Any) -> CallingWindow | None:
    if not isinstance(raw, dict):
        return None
    start = _parse_time(raw.get("start"))
    end = _parse_time(raw.get("end"))
    if start is None or end is None:
        return None
    days = raw.get("weekdays")
    if isinstance(days, list):
        parsed = {int(d) for d in days if isinstance(d, int) and 0 <= d <= 6}
        weekdays = frozenset(parsed) if parsed else _ALL_WEEKDAYS
    else:
        weekdays = _ALL_WEEKDAYS
    return CallingWindow(start=start, end=end, weekdays=weekdays)


# --- the decision ----------------------------------------------------------


def workspace_now(workspace: Workspace, *, now: dt.datetime | None = None) -> dt.datetime:
    """`now` in the workspace's configured timezone.

    An unknown timezone string falls back to UTC rather than raising: this runs
    on the call path, and a bad preference must not become a 500. The window
    then simply reads in UTC, which is wrong but visible, rather than taking
    the whole endpoint down.
    """
    moment = now or dt.datetime.now(tz=dt.UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.UTC)
    try:
        zone = zoneinfo.ZoneInfo(workspace.timezone)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return moment.astimezone(dt.UTC)
    return moment.astimezone(zone)


class EligibilityService:
    """Reads one workspace's gate and applies it to one lead."""

    def __init__(self, session: ScopedSession, workspace: Workspace) -> None:
        self._session = session
        self._workspace = workspace

    async def check(self, lead: Lead, *, now: dt.datetime | None = None) -> EligibilityDecision:
        """Allowed, or the reason not. Reads nothing it does not need to.

        The window is checked before consent purely to keep the common refusal
        cheap: "it is 2am" needs no database round trip, and an operator
        clicking outside hours is the refusal that will happen most.
        """
        config = read_eligibility(self._workspace.settings)
        if config.is_empty:
            return EligibilityDecision.ok()

        if config.window is not None:
            local = workspace_now(self._workspace, now=now)
            if not config.window.contains(local):
                # Say which check failed. "Calls run 09:00-20:00, it is now
                # 12:00 there" reads as a contradiction when the real reason is
                # that today is Saturday, and an operator reading that would
                # reasonably conclude the gate is broken.
                if not config.window.allows_day(local):
                    reason = (
                        f"this workspace does not place AI calls on "
                        f"{local:%A}s ({self._workspace.timezone})"
                    )
                else:
                    reason = (
                        f"this workspace permits AI calls {config.window.describe()} "
                        f"({self._workspace.timezone}), and it is now {local:%H:%M} there"
                    )
                return EligibilityDecision.refuse(
                    "outside_calling_window", f"No AI call was placed: {reason}."
                )

        if config.consent_field_id is not None:
            return await self._check_consent(lead, config.consent_field_id)

        return EligibilityDecision.ok()

    async def _check_consent(self, lead: Lead, field_id: uuid.UUID) -> EligibilityDecision:
        # `ScopedSession.get` filters to this workspace, so a field id that
        # belongs to another tenant reads as absent — and absent fails closed.
        field = await self._session.get(LeadField, field_id)

        # Fail closed. A configured gate whose field has gone is a broken gate,
        # and a broken consent gate must not be an open one.
        # A lead field hides rather than archives (`/lead-fields/{id}/hide`);
        # there is no `is_archived` on this model.
        if field is None or field.is_hidden:
            return EligibilityDecision.refuse(
                "consent_field_missing",
                "The field this workspace uses to record calling consent is no "
                "longer available, so consent cannot be confirmed. Repoint the "
                "AI-call consent setting at a current field.",
            )

        if not _is_truthy(lead.values.get(field.key)):
            return EligibilityDecision.refuse(
                "consent_missing",
                f"This lead has not recorded consent to be contacted "
                f"({field.label}), so no AI call was placed.",
            )
        return EligibilityDecision.ok()


def _is_truthy(value: Any) -> bool:
    """Whether a stored consent value counts as given.

    A CHECKBOX field normalises to a real boolean, which is the intended
    configuration. The string cases exist because a workspace may point this
    setting at a DROPDOWN ("Yes"/"No") or a TEXT field fed by an intake form,
    and `"false"` arriving as a string must not read as consent — which is
    exactly what plain `bool(value)` would have done.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().casefold() in {"true", "yes", "y", "1", "agreed", "consented"}
    if isinstance(value, int | float):
        return value != 0
    return False
