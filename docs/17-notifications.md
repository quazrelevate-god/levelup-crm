# In-app notifications, and live refresh

**Status:** built. Gaps G1 and G4 from
[`15-build-my-ai-agent-spec-audit.md`](15-build-my-ai-agent-spec-audit.md).

`app/models/notification.py` · `app/services/notifications.py` ·
`app/routers/notifications.py` · `alembic .../0017_notifications` ·
`tests/test_notifications.py` (32 tests) · `web/src/features/notifications/`

---

## 1. The four kinds

| Kind | Raised when | Where from |
|---|---|---|
| `NEW_LEAD` | A lead arrives from an intake form, or a member adds one by hand | `ActionWriter.record_created` |
| `AI_CALL_COMPLETED` | A Bolna call reaches a terminal success | `VoiceCallService.handle_execution` |
| `AI_CALL_FAILED` | A Bolna call reaches a terminal failure | same |
| `EXTRACTION_MISMATCH` | A completed call produced values the CRM declined to write | same |

These are a Postgres enum, and `test_no_enum_in_the_database_encodes_business_taxonomy`
had to be told about it. That is the right friction: the justification is that
all four name events *the product* raises. A customer does not invent them and
cannot rename them, and what any of them says about a lead is assembled from
that workspace's own fields at read time.

---

## 2. Why there is no `message` column

This is the design decision the rest follows from.

A stored sentence carries the **writer's** field permissions to every later
reader. The member whose action produced a notification may hold View on the
course field; the member reading it may not. Rendering once, at write time,
would bake the first one's view into a row the second one reads — exactly the
leak rule 3 exists to prevent.

So the row holds ids, and `render()` builds the sentence per request from
`LeadService.project(lead)`, which is already View-filtered. The projection
*is* the filter; this module never has to remember to apply one.

Three consequences worth knowing:

- The same row reads differently to two members, and that is correct.
- `context` never holds a lead field **value**. It holds provider facts (a
  call's status) and counts.
- A notification whose lead has been deleted, or has moved to an assignee this
  reader cannot see, still appears — it just stops naming anybody. Dropping it
  instead would leave an unread count that could never be cleared.

### The mismatch notification counts rather than names

`EXTRACTION_MISMATCH` says "3 extracted values were not applied automatically",
never which ones. The signal behind it is `ExtractionOutcome.noted` — values
Bolna produced that the CRM declined to write — and those are keyed by
*disposition name*, not by field key, so they cannot be filtered against the
reader's projected values the way a field key could. Naming them would be a
new leak surface for no gain: verifying anything means opening the call, and
that page already projects per reader.

---

## 3. Fan-out

One row per recipient per event. Per-person read state has nowhere else to
live, and the badge is a per-person count.

Recipients are the lead's assignee plus every member whose template grants
`leads.admin_access` — people who already see every lead, so a notification
tells them nothing their lead list would not. **The actor is excluded:** nobody
needs telling about what they just did. The one exception is the voice webhook,
where there is no actor (Bolna is not a member), so the member who pressed
"Initiate AI Call" does hear the outcome — which is the entire point.

### A bulk import notifies nobody

`NEW_LEAD` fires only for `INTAKE` and `SINGLE_EDIT` changesets. A 50,000-row
import would otherwise write a notification per lead per admin — a million
rows, and a bell that is useless precisely when the workspace is busiest. The
import job already reports an import, and it is the right place to.

The fan-out targets are loaded once per changeset, in `open_changeset`, because
`ActionWriter._append` is not a coroutine. That is the same shape `_publish`
already uses for outbound events, and the reason both are unforgettable rather
than something every call site has to remember.

Notifications are written in the caller's transaction and never flushed
separately. A rolled-back edit must not leave somebody notified about it.

---

## 4. Endpoints

| Method | Path | Notes |
|---|---|---|
| GET | `/notifications` | This member's, newest first, server-paginated |
| GET | `/notifications/unread-count` | The badge |
| POST | `/notifications/mark-read` | `{notification_ids}` or `{all: true}` |

No capability gates these. A notification is addressed to one member and
contains only what that member may already see, so "may I read my own bell"
has no useful answer but yes. There is also no parameter naming a recipient —
every route means *the caller's own* — so there is no notification endpoint
that can be pointed at somebody else's bell.

Another member's id in `mark-read` is a silent no-op, not a 404: the update is
scoped to this membership, so naming a foreign id changes nothing, and
answering 404 would confirm the id exists. Neither ids nor `all` is a 422
(`nothing_to_mark`) — a request that would do nothing is a mistake, not a
success.

`mark-read` returns the resulting unread count, so the badge needs no second
request.

---

## 5. Live refresh (G4)

Polling, not a websocket.

| What | Interval | Why |
|---|---|---|
| Unread count | 30s | A `count(*)` over a partial index. Nearly free. |
| Lead list | 60s | Filters and projects a page of leads — the expensive one. |
| Notification list | on open | Not fetched until the dropdown opens. |

Neither poll runs in a background tab (`refetchIntervalInBackground: false`),
so a forgotten tab costs nothing until somebody looks at it.

A websocket would add a second protocol, reconnection handling and server-side
fan-out, and buy nothing a 30-second poll does not already give an admin
console of this size. `AiCallSummaryCard` reached the same conclusion for the
same reason (commit `a2183a4`).

`placeholderData` on the lead search is what makes the list poll invisible: a
refetch swaps rows in place instead of flashing an empty table every minute.

### `?lead=` deep links

A notification has to be able to open its lead, and the lead detail is a panel
beside the list rather than a route of its own. `LeadsPage` now seeds its
selection from `?lead=<id>`, the same way it already seeds its quick filters
from `?stage_id=`. Only the initial value comes from the URL — clicking a row
afterwards does not push history, because a detail panel is a selection, not a
page.

---

## 6. What this does not do

- No email or push delivery. In-app only; outbound anything goes through the
  outbox (rule 8), and nobody has asked for it.
- No per-member preferences for which kinds they receive. One more table and a
  settings screen when somebody wants it; the recipient rule above is not
  configurable today.
- No retention or archival. Notifications accumulate. The partial index keeps
  the badge fast regardless, but a workspace running for years will want a
  sweep eventually.
