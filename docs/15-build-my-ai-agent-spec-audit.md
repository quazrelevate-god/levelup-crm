# Build My AI Agent — spec audit against this codebase

**Date:** 2026-12-04
**Input:** the "BUILD MY AI AGENT – AI-POWERED TELECRM CRM" brief (19 sections,
9 phases).
**Decision taken:** Build My AI Agent becomes a **workspace in this CRM**, not a
new application. Rationale below.

---

## 0. Why not build the brief as written

The brief specifies a second, simpler product: Supabase + RLS + Realtime, a
seven-table schema with `interested_course`, `preferred_call_time` and a fixed
`status` enum as **columns**, and a fixed list of banking courses.

Two problems, in order of severity:

1. **It is the mistake CLAUDE.md names first.** `interested_course`,
   `BANKING_FOUNDATION`, a hardcoded status enum — these are one customer's
   taxonomy. In this product they are rows an admin creates
   (`docs/03-configuration-model.md`). Writing them as columns or enums is
   per-customer DDL, which rule 7 forbids outright.
2. **~80% of the brief already ships here.** The Tally webhook, Bolna call
   initiation and webhooks, extraction write-back, timeline, reports, CSV
   export, field-level permissions and multi-tenant scoping all exist and are
   tested. A greenfield rebuild would reimplement them *less* safely — the
   brief's own schema has no changeset, no field-level permissions, and no
   outbox.

So: configure, don't rebuild. What follows is each spec section mapped to
reality.

---

## 1. Section-by-section map

Legend: **Exists** = shipped and tested · **Config** = no code needed, an admin
creates it · **Gap** = genuinely missing code · **Conflict** = exists but
behaves differently from the brief.

| § | Brief asks for | Status | Where / what |
|---|---|---|---|
| 2 | React+TS+Vite+Tailwind+shadcn frontend | Exists | `web/` |
| 2 | FastAPI backend, REST, webhooks, background work | Exists | `api/app`, `app/workers` |
| 2 | Supabase Postgres + RLS + Realtime | **Conflict** | Postgres 16 direct; isolation is `workspace_id` scoping (rule 1) + field projection (rule 3), not RLS. Stronger, not weaker. Realtime → polling, §6 and G4. |
| 3 | Premium SaaS UI, light default, optional dark | Exists | `web/src/features/theme` |
| 4 | Admin login, no public registration, RBAC, protected routes | Exists | `app/auth`, `app/permissions`, 5 permission templates |
| 5 | Dashboard stats, graphs, funnel, date filters | Exists | `app/services/dashboards.py`, `reports.py`, `web/src/features/reports` |
| 5 | Sidebar nav incl. **Notifications** | Exists | G1 — a header bell rather than a nav page, since it is read in passing |
| 6 | Lead table, search, filter, sort, pagination, CSV export | Exists | `routers/leads.py`, `services/exporting.py`, `features/filters` |
| 6 | Lead fields (name, age, course, preferred time, source…) | **Config** | lead field definitions — admin-created, 13 field types available |
| 6 | Lead statuses (New…Lost) | **Config** | stages + a status field; stage cardinality enforced (one initial/won/lost) |
| 6 | Live table update without refresh | Exists | G4 — 60s poll, `placeholderData` so rows swap in place |
| 7 | Tally webhook: validate, dedupe, idempotent, timestamp | Exists | `routers/tally.py` + `services/tally.py` — HMAC verified, two entry points funnelling to one boundary, always-2xx on understood deliveries, identity dedupe |
| 7 | Consent verification before storing | **Gap** | a consent field is Config; *refusing intake without it* is code. Note the call-time gate is now built (G3) — this row is about refusing at **intake**. |
| 7 | UTM / campaign source detection, "Unknown" when absent | **Config (mostly)** | Tally hidden fields map by label, so `utm_source`/`utm_medium`/`utm_campaign` lead fields capture them. Defaulting blank → `Unknown` is a small gap. |
| 7 | Notify admin on new lead | Exists | G1 — `NEW_LEAD`, to admins and the assignee, not the actor |
| 8 | Lead detail, editable fields, save | Exists | `web/src/features/leads/LeadDetail.tsx` |
| 8 | "Initiate AI Call" + confirmation + status indicators | Exists | `features/calls`, `routers/voice.py`, duplicate-press guarded |
| 8 | Check consent before calling | Exists | G3 — `voice_eligibility.py`, 403 `consent_missing` |
| 8 | Check permitted calling window | Exists | G3 — 403 `outside_calling_window`, evaluated in the workspace timezone |
| 9 | Bolna integration: initiate, store call id, status, completion webhook, summary, extractions | Exists | `integrations/bolna.py`, `services/voice_calls.py`, `docs/06-voice-integration-contract.md`, `docs/10-phase2-bolna-integration.md` |
| 10 | AI summary display | Exists | `features/calls/AiCallSummaryCard.tsx`, `routes/CallDetailPage.tsx` |
| 10 | Extraction **comparison table**, highlight mismatches, accept / edit / reject, never auto-overwrite form data, change history | Exists | G2 — the conflict is now a workspace setting. `auto_write` (the default, today's behaviour) vs `review`, which writes nothing and queues both values for a person. [`18-extraction-review.md`](18-extraction-review.md) |
| 11 | AI Calls page / call history, multiple calls per lead, error detail | Exists | `routes/CallDetailPage.tsx`, `services/voice_history.py` |
| 12 | Notification bell, unread count, dropdown, mark read, realtime | Exists | G1 + G4 — [`17-notifications.md`](17-notifications.md) |
| 13 | Campaign source analytics (per-source leads, conversion rates) | Partial | reports engine can segment by any field once UTM fields exist (Config); a `campaign` feature flag already exists (`tenancy/features.py`) |
| 14 | 7-table normalized schema | **Conflict** | this schema is richer: JSONB field values keyed by field id, changesets, outbox, actions timeline. The brief's tables map onto it without new DDL except notifications. |
| 15 | RLS, server-side authz, env secrets, webhook validation, rate limiting, audit log, retention | Mostly exists | scoping + field permissions + HMAC + `pydantic-settings` + action timeline as audit trail. Rate limiting and retention policy: unverified — treat as open. |
| 16 | Interactions: skeletons, toasts, empty/error states, responsive, keyboard | Exists | shadcn/ui throughout |
| 17 | Suggested project structure | **Conflict** | repo layout is CLAUDE.md's; the brief's structure is not adopted |
| 18 | Phases 1–9 | n/a | superseded by the gap list below |

---

## 2. What actually has to be built

Four code gaps and one configuration pass. Nothing else in the brief needs
code. **All four are built**; only C1, the configuration pass, is outstanding —
and it is not code.

### G1 — Notifications — **BUILT**
One row per recipient per event, four product kinds, bell with unread badge
and mark-read. No stored message: the sentence is rendered per reader from the
projected lead, so a notification cannot name a field its reader lacks View
on. A bulk import notifies nobody.

See [`17-notifications.md`](17-notifications.md).

### G2 — Extraction review queue — **BUILT**
A workspace setting: extraction `auto_write` (today's behaviour) vs `review`.
In `review`, a completed call queues every mapped value instead of writing any;
the queue shows what the field held when the call ended beside what the agent
heard, and accept / edit / reject opens its own `SINGLE_EDIT` changeset so one
reviewer's decision is undoable on its own. `original_value` is frozen at queue
time, so a lead edited under a pending row is reported rather than silently
overwritten. Accepting needs Edit on the field; viewing is not enough.

See [`18-extraction-review.md`](18-extraction-review.md).
`app/services/voice_review.py` · `tests/test_voice_extraction_review.py`
(48 tests) · `/extraction-reviews`, and the mode on Settings → Voice
extraction.

### G3 — Call eligibility gate — **BUILT**
Two checks before Bolna is called, both workspace config: a nominated consent
field must be truthy, and "now" in the workspace timezone must fall inside a
configured calling window. Gates the **endpoint**, not the button, and is not
configurable by the Caller template it binds.

See [`16-ai-call-eligibility.md`](16-ai-call-eligibility.md).
`app/services/voice_eligibility.py` · `tests/test_voice_call_eligibility.py`
(52 tests) · Settings → Voice extraction.

### G4 — Live updates — **BUILT**
Unread count polls every 30s, lead list every 60s, neither in a background
tab. Plus `?lead=` deep links, so a notification can open its lead.

See [`17-notifications.md`](17-notifications.md) §5.

### C1 — Workspace configuration (no code)
Create the Build My AI Agent workspace and, through the settings UI/API:
lead fields (age, interested course, preferred call time, consent, utm_source,
utm_medium, utm_campaign, utm_content), the course option set, the lead status
set as stages + a status field, call dispositions, and the Tally field labels
that must match those lead fields for the webhook to map them.

**This is customer data.** It does not go in a migration, a seed file, or an
enum. It is applied once as an idempotent ops script against the API.

---

## 3. The Tally label contract

`ops/configure-build-my-ai-agent.py` creates the lead fields. Whether a
submission actually *lands* in them depends on something the script cannot
enforce: the Tally question wording.

`TallyTranslator._field_for` (`api/app/services/tally.py`) matches in four
tiers — exact label, exact key, **unique substring containment**, then identity
by field type. Containment is a substring test on the normalised string
(lowercased, non-alphanumerics stripped). That is less forgiving than it looks:

> `"Interested Banking Course"` → `interestedbankingcourse`
> `"Interested Course"` → `interestedcourse`
>
> The first does **not** contain the second as a substring. A field labelled
> "Interested Course" would have matched nothing, and the answer would have
> arrived as a warning instead of a value.

So the field labels in the script are set to the brief's Tally question wording
verbatim, which makes every match tier 1:

| Tally question (§7 of the brief) | CRM lead field | Tier |
|---|---|---|
| Full Name | Name (built-in) | 3 — `fullname` ⊃ `name` |
| Age | Age | 1 — exact |
| Mobile Number | Phone (built-in, identity) | 4 — by type |
| Email Address | Email (built-in) | 4 — by type |
| Interested Banking Course | Interested Banking Course | 1 — exact |
| Preferred Time to Receive a Call | Preferred Time to Receive a Call | 1 — exact |
| Consent Agreement | Consent Agreement | 1 — exact |
| `utm_source` (hidden) | UTM Source | 1 — exact (`utmsource`) |
| `utm_medium` / `utm_campaign` / `utm_content` (hidden) | UTM Medium / Campaign / Content | 1 — exact |

**If the published Tally form words a question differently, change the CRM
field's label to match it** — the label is editable, the `key` is not, and
renaming the field costs nothing. Do not rely on tier 3: it refuses to guess
when two fields both match, which is the correct behaviour but means a
near-miss silently becomes a warning rather than a value.

Watch the intake log after the first live submission. An unmapped answer is
recorded there with its question text, which is the fastest way to catch a
wording drift.

---

## 4. Open questions

1. **Extraction default** — should Build My AI Agent run `review` (brief's
   demand) or `auto_write` (today's shipped behaviour)? Affects G2's default,
   not its design.
2. **Rate limiting and data retention** (§15) — claimed by the brief, not
   verified here. Needs its own pass.
3. **Calling window granularity** — one window per workspace, or per weekday?
   The brief says only "permitted calling window".
