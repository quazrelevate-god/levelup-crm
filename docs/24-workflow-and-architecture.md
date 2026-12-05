# 14 — Workflow and architecture

What this project is made of, how it is built, and how the pieces fit. Written
as the single orientation document: a new engineer should be able to read this
one file and know where everything lives, what every dependency is for, and
what the rules of the road are.

It does **not** replace the specs. `docs/03-configuration-model.md` remains the
authoritative product spec and `CLAUDE.md` the non-negotiable architecture
rules. This document describes the system as it actually stands in the tree,
and says plainly where the tree and the spec have drifted (§10).

---

## 1. The product in one page

A **multi-tenant, fully configurable sales CRM** — a functional rebuild of
TeleCRM, sold to businesses. LevelUp Learning is client #1, not the product.

The consequence that shapes every design decision below:

> Nothing about any customer's business is hardcoded. No lead fields, no
> pipeline stages, no statuses, no call dispositions, no action types, no
> permission sets. Every one of those is created by a workspace admin through
> the settings UI at runtime.

So the codebase is not a CRM with a schema. It is a **schema engine** with a
CRM on top. Two registries live in code — 13 lead field types and 8 action
field types — and everything else a customer sees is rows in their own
workspace.

**Current state.** M0–M11 all landed: tenancy, the field engine, the pipeline,
permissions, leads and the timeline, filters, tasks and undo, assignment and
scheduling, dashboards, the intake API and event bus, hardening. Active work is
the Bolna voice-agent integration on `feat/voice-agent`.

| Measure | Value |
|---|---|
| Python in `api/app` | ~32,700 lines |
| TypeScript in `web/src` | ~16,900 lines |
| Database tables | 42 |
| Alembic revisions | 17 |
| API routers | 17 |
| Service modules | 34 |
| Backend tests | 848 test functions across 53 files |
| Playwright tests | 164 across 13 spec files |
| Specification docs | 15, including this one |

---

## 2. Technology inventory

Everything the project uses, and *why* — a dependency without a reason is a
dependency nobody can remove safely.

### 2.1 Backend runtime

| Thing | Version | What it does here |
|---|---|---|
| Python | 3.12 (`>=3.12,<3.13`) | Pinned below 3.13 — the dependency set is validated on 3.12 |
| FastAPI | ≥0.115 | HTTP layer, dependency injection, OpenAPI generation |
| Uvicorn (`[standard]`) | ≥0.32 | ASGI server |
| Pydantic v2 | ≥2.9 | Request/response schemas, validation |
| pydantic-settings | ≥2.6 | All configuration from env — no hardcoded secrets or URLs |
| SQLAlchemy 2.0 (`[asyncio]`) | ≥2.0.36 | Async ORM, the typed `Mapped[...]` style throughout |
| asyncpg | ≥0.30 | Postgres driver |
| Alembic | ≥1.14 | Migrations — one revision per milestone, never edit an applied one |
| PostgreSQL | 16 | JSONB field values, expression indexes, partial unique indexes, full-text search |
| Redis | 7 | Rate limiting, caching, `arq` queue backend |
| `arq` | ≥0.26 | Background worker — the scheduler and the outbox dispatcher |
| boto3 | ≥1.35 | S3-compatible object storage (MinIO locally) for action attachments |
| argon2-cffi | ≥23.1 | Password hashing |
| PyJWT | ≥2.10 | Access and refresh tokens (HS256) |
| httpx | ≥0.28 | Outbound HTTP: webhook delivery, the Bolna client, the KB fetch |
| openpyxl | ≥3.1.5 | XLSX import and export |
| python-multipart | ≥0.0.20 | File uploads |
| email-validator | ≥2.2 | Email field validation |
| tzdata | ≥2025.1 | Ships the IANA database — Windows has no system tzdata, and without it every workspace timezone would be rejected |
| croniter | ≥6.0 | Five-field cron evaluated **in the workspace's timezone**; hand-rolling this is how you get off-by-one-hour bugs across a DST boundary |
| structlog | ≥25.1 | Structured logs carrying request id and workspace id, so a production error is traceable to a tenant |
| sentry-sdk (`[fastapi]`) | ≥2.20 | Error reporting — optional, needs a DSN, app must start cleanly without it |
| prometheus-client | ≥0.21 | Metrics — optional, needs a scraper |

### 2.2 Frontend

| Thing | Version | What it does here |
|---|---|---|
| React | 18.3 | UI |
| TypeScript | 5.7 | `tsc --noEmit` is a merge gate; no `any` |
| Vite | 6 | Dev server and build |
| React Router | 7.1 | Routing (`web/src/routes/`) |
| TanStack Query | 5.62 | All server state. `refetchOnWindowFocus: false` app-wide — refreshes are explicit |
| TanStack Table | 8.21 | The lead grid |
| Tailwind CSS | 4.0 (`@tailwindcss/vite`) | Styling |
| shadcn/ui pattern | — | Components built locally on Radix primitives (`@radix-ui/react-slot`), not a dependency on a component library |
| lucide-react | 0.468 | Icons |
| clsx · tailwind-merge · class-variance-authority | — | Class composition for the component layer |
| tw-animate-css | 1.2 | Animation utilities |

### 2.3 Quality gates and tooling

| Thing | Scope |
|---|---|
| ruff | Lint + format, `api/` |
| mypy | **strict** on `api/app` |
| pytest · pytest-asyncio · pytest-cov | Backend tests |
| testcontainers (`[postgres]`) | Real Postgres per test session — JSONB and expression indexes do not behave the same on SQLite, so SQLite is not an option |
| httpx `AsyncClient` | In-process API tests against the real app |
| Playwright | E2E, the only web test runner (`pnpm test` → `playwright test`) |
| eslint (+ typescript-eslint, react-hooks, react-refresh) | Lint, `--max-warnings 0` |
| prettier (+ prettier-plugin-tailwindcss) | Format |
| pre-commit | Runs the above on commit |
| uv | Python dependency management |
| pnpm | 11.22, frontend dependency management |
| docker-compose | postgres, redis, minio, api, web |

### 2.4 External services

| Service | Role |
|---|---|
| **Bolna** (`api.bolna.ai`) | The AI voice agent. Outbound calls, transcription, the agent's own AI summary, structured extraction. A **graph agent**: ~17 nodes — an LLM entry, a `conversation_router`, 8 RAG retrieval nodes over 5 LanceDB vector stores, and static nodes for fixed utterances like the farewell. Agent config is edited over the Bolna API, and nested `tasks` changes require `PUT /v2/agent/{id}` with the full config — `PATCH` silently ignores them |
| **Knowledge base over HTTP** (`KB_BASE_URL`) | Markdown programme pages fetched by `ProgramContextService` to build pre-call context. Also the ingestion source for Bolna's vector stores |
| **Tally** | Public form intake. HMAC-signed webhook → lead |
| **Railway** | Hosting for the `api` and `web` services. Both deploy **from git**: project `levelup-crm`, each watching `quazrelevate-god/levelup-crm` on branch `feat/voice-agent` (root `api` / `web`), with `checkSuites` off. So `git push` on that branch deploys both to `crm-api.quazrelevate.in` and `crm.quazrelevate.in`, and the API's entrypoint runs `alembic upgrade head` against the production database as it boots |
| **MinIO / S3** | Action file attachments |
| SMTP | Scheduled reports, password setup and reset mail |

---

## 3. Repository map

```
/
├── CLAUDE.md                     the rules that must never be broken
├── README.md                     quick start
├── PROMPTS.md
├── docker-compose.yml
├── docs/                         15 specs; 03 is authoritative, 00 is the plan
├── api/
│   ├── pyproject.toml
│   ├── Dockerfile
│   ├── alembic/versions/         17 revisions, one per milestone
│   ├── app/
│   │   ├── main.py               app factory, middleware, router mounts
│   │   ├── config.py             every setting, via pydantic-settings
│   │   ├── db.py  cache.py  storage.py  observability.py  errors.py
│   │   ├── bootstrap/            first-run provisioning
│   │   ├── tenancy/              scoping.py · session.py · features.py
│   │   ├── auth/                 JWT, membership, permission resolution
│   │   ├── fields/               registry · values · operators · search
│   │   │                         · rendering · variables
│   │   ├── permissions/          projection.py · capabilities.py
│   │   ├── filters/              dsl.py · compiler.py  (filter → SQL)
│   │   ├── events/               outbox · dispatcher · envelope · intake
│   │   ├── workers/              scheduler.py · indexing.py
│   │   ├── integrations/         bolna.py
│   │   ├── models/               15 modules, 42 tables
│   │   ├── schemas/              Pydantic request/response
│   │   ├── routers/              17, deliberately thin
│   │   ├── services/             34 modules — all business logic
│   │   └── seed/                 demo workspace (a fixture, never a default)
│   └── tests/                    53 files, incl. tests/isolation/
└── web/
    ├── package.json
    ├── e2e/                      13 Playwright specs + fixtures/api.ts stub
    └── src/
        ├── api/                  typed client
        ├── components/  lib/
        ├── routes/               24 pages + router.tsx
        └── features/             13: leads, calls, voice, pipeline, fields,
                                  permissions, members, filters, reports,
                                  routing, integrations, work, auth
```

---

## 4. Architecture

### 4.1 The layering

Strict, and enforced by review: a router that contains business logic is a bug.

```
          HTTP
            │
┌───────────▼────────────────────────────────────────────────────┐
│ routers/          thin. parse, depend, delegate, return         │
│                   no queries, no business rules                 │
├────────────────────────────────────────────────────────────────┤
│ schemas/          Pydantic in and out. frozen, extra="forbid"   │
│                   on config writes                              │
├────────────────────────────────────────────────────────────────┤
│ services/         ALL business logic. 34 modules.               │
│                   own their transactions' content, not commit   │
├────────────────────────────────────────────────────────────────┤
│ the five engines  tenancy · fields · permissions ·              │
│                   changesets/timeline · events                  │
├────────────────────────────────────────────────────────────────┤
│ models/           SQLAlchemy 2.0 typed mappings                 │
├────────────────────────────────────────────────────────────────┤
│ ScopedSession     every query filtered by workspace_id          │
└───────────────────────────┬────────────────────────────────────┘
                            │
                     PostgreSQL 16
```

### 4.2 Request lifecycle

```
request
  │
  ├─ ObservabilityMiddleware        request id, workspace id, structured log
  ├─ CORS (when configured)
  │
  ├─ route match
  │     /api/v1/auth/*                        unscoped
  │     /api/v1/me/*                          unscoped
  │     /api/v1/intake/*  /tally/*  /voice/bolna/{key}
  │                                           key-authenticated, not JWT
  │     /api/v1/workspaces/{workspace_id}/*   tenant-scoped
  │
  ├─ Depends(require_workspace)  or  require_workspace_admin
  │     • decode the JWT
  │     • resolve the membership in THIS workspace  → 404 if none
  │     • resolve the permission template → capabilities + field matrix
  │     • build a ScopedSession bound to that workspace_id
  │     • compute visible_membership_ids / sees_all_members
  │
  ├─ Depends(require_feature("x"))            403 when the module is off
  │                                           (flags gate endpoints, not menus)
  │
  ├─ service call
  │     reads  → FieldProjectionService strips fields without View
  │     writes → FieldWriteFilter REJECTS fields without Edit (never drops)
  │            → ActionWriter.open_changeset(...) then mutate
  │
  ├─ commit (the router or the service entry point, once)
  └─ response
```

Two details carry most of the safety:

**`ScopedSession`.** A session-level wrapper, not a convention callers must
remember. Its `.get()` is workspace-scoped, so another tenant's id returns
`None` exactly like a missing one — a cross-workspace reference is therefore a
404 that reveals nothing, rather than a 403 that confirms the row exists.

**The isolation matrix.** `api/tests/isolation/` enumerates every
tenant-prefixed route out of `app.openapi()` and asserts each one has a
cross-workspace probe. Adding a tenant route without registering it there fails
the suite by design.

### 4.3 The five engines

**1 — Tenancy** (`app/tenancy/`). Every table holding customer data has
`workspace_id`; every query filters on it. `features.py` holds the 7
switchable modules; a flag absent from a workspace's map is **off**, so a
customer never silently gains a module because the product shipped one.

**2 — The field engine** (`app/fields/`). The heart of the product.

```
admin creates a field  ──▶  field_definitions row
                             (type from the 13-type registry, key, label,
                              options, is_hidden, is_indexed, …)
                                     │
            ┌────────────────────────┼────────────────────────┐
            ▼                        ▼                        ▼
    runtime validator        JSONB storage              runtime form
    (values.py)              lead.values[field_key]     (web builds the
    per-type coercion        NO per-customer columns     form from the
    + per-field rules        NO DDL at runtime           definitions)
                                     │
                       sorting & filtering via expression
                       indexes over a small set of
                       workspace-declared "indexed fields"
```

`DEPENDENT_DROPDOWN`, `RECURRING_DATE` and `LOCATION` are **not** scalars —
composite storage, cascade logic, filter-builder support. `variables.py`
resolves `{{field_key}}` templates **at write time**: the legacy system stored
unresolved literals as real option values and corrupted its own taxonomy, so
here it resolves or quarantines, never persists raw.

**3 — Permissions** (`app/permissions/`, `app/auth/`). A permission template
carries capabilities plus a per-field View/Edit/Import/Export matrix. Two
services, one implementation each, no exceptions:

- `FieldProjectionService` — **every** lead read passes through it. List,
  detail, export, API, webhooks.
- `FieldWriteFilter` — every lead write. A field without `Edit` is **rejected
  with an error**, never silently dropped.

This cannot be retrofitted, which is why it was built before the first lead
endpoint.

**4 — Changesets and the timeline** (`services/actions.py`, `services/undo.py`).

```
any mutation ─▶ open_changeset(source=…)    SINGLE_EDIT | BULK_EDIT | IMPORT
                      │                      DISTRIBUTION | INTAKE | AUTOMATION
                      ▼
            every action it produces carries changeset_id
                      │
      ┌───────────────┼────────────────┐
      ▼               ▼                ▼
 FIELD_CHANGE    STAGE_CHANGE     ASSIGNMENT_CHANGE   CALL_LOGGED  NOTE  …
 old + new       old + new ids    old + new ids
                 (expression indexes on both — the history
                  filters read payload->>'old_stage_id')
                      │
                      ▼
            undo reverses the batch as a unit,
            and SURFACES CONFLICTS rather than
            blindly reverting an edited lead
```

**5 — Events** (`app/events/`). Outbound events go through a **transactional
outbox** — an external webhook is never called inside a request handler. The
`arq` worker drains it. `intake.py` is the inbound side: the public lead API
and the Tally path. This outbox is also the seam the v2 voice-agent work
attaches to.

### 4.4 Cross-cutting invariants

| Rule | Where it bites |
|---|---|
| All list endpoints server-paginated, default 20 / max 100 | every collection route |
| `timestamptz` stored UTC, rendered in the **workspace's** zone | reports, scheduler, exports, timeline |
| Money is `numeric(12,2)` + a currency code, never float, never assumed INR | field values, reports |
| Phone normalisation uses the **workspace's** default country code | intake, lead match, voice dialling |
| Soft delete everywhere — config archives, leads and actions never hard-delete | all models via `mixins.py` |
| The lead list endpoint never returns actions | `routers/leads.py` |
| Errors are `HTTPException` with `detail.code` + `detail.message` | `app/errors.py` |

---

## 5. Data model map

42 tables across 15 model modules.

| Module | Holds |
|---|---|
| `workspace.py` | Workspaces, memberships, availability, preferences, API keys, feature flags, the `settings` JSONB bag |
| `user.py` | Users, credentials, sessions, password-reset tokens |
| `permission.py` | Permission templates, the per-field grant matrix |
| `field.py` | Field definitions (lead + action), field options, indexed-field registry |
| `pipeline.py` | Stages, lost reasons, call dispositions, custom action types and their fields |
| `lead.py` | Leads (`values` JSONB), actions, changesets, search vectors, expression indexes |
| `view.py` | Saved filters and views, column layouts |
| `work.py` | Tasks, labels, import/export jobs |
| `assignment.py` | Assignment rules, sales groups and weights |
| `dashboard.py` | Dashboards, reports, scheduled reports |
| `integration.py` | Outbox, webhook endpoints, intake sources |
| `voice.py` | `voice_call_executions` — one row per AI call |
| `voice_mapping.py` | Extraction mappings: Bolna's extracted keys → CRM fields |
| `enums.py` | 19 enums. **Structural only** — `StageKind` is INITIAL/ACTIVE/WON/LOST and its docstring says it plainly: *structural pipeline kinds, NOT customer statuses* |
| `mixins.py` | `workspace_id`, timestamps, soft delete |

Stage cardinality is enforced in the database: a partial unique index
(`stages_singleton_uq`) permits exactly one live INITIAL, one WON and one LOST,
with N ACTIVE between them. A second won stage is rejected, not merely
discouraged.

---

## 6. The voice-agent subsystem

The active branch. Telephony was out of scope for v1; this is the v2
differentiator landing early, and it is built as an *integration*, not as a
provider abstraction.

### 6.1 Outbound — placing a call

```
Lead panel ─ "🤖 AI Call" ─▶ POST /workspaces/{ws}/voice/calls
                                │
      voice_call_executions row (QUEUED → DISPATCHED)
                                │
      build_user_data() assembles the context Bolna receives:
        • crm_lead_context    ← LeadContextBuilder
        •                       this caller's own CRM fields, rendered for
        •                       speech. Phone/email and hidden fields excluded;
        •                       "Enquiry received" is never relabelled as an
        •                       application, enrolment or payment. ≤1500 chars
        • crm_program_context ← ProgramContextService
        •                       the programme's own KB sections, priority
        •                       ordered (identity → pricing → FAQ), ≤1800 chars.
        •                       Preloading this is what keeps a fee question off
        •                       a cold RAG node (~1.0 s from context vs ~3.9 s)
        • previous_call_summary, call_count, name, stage, assignee
                                │
                     Bolna places the call
```

### 6.2 Inbound — the post-call pipeline

Bolna delivers **twice**: the hangup (`call-disconnected`, transcript, no
summary) and then `completed` seconds later (summary + extraction). The first
production incident here was the second delivery being discarded as a
duplicate.

```
POST /api/v1/voice/bolna/{CRM_API_KEY}
  │
  1. authenticate the key            hashed CRM API key → its workspace
  2. normalise                       services/voice_postcall.py
  3. match the lead                  execution id → crm_lead_id → phone
  4. SELECT … FOR UPDATE             the execution row, so concurrent
  │                                  retries serialise
  5. non-terminal? store and answer "pending"
  6. terminal:  transcript, duration, summary onto the execution row
  7. summarise                       Bolna's own AI summary, else a safe
  │                                  fallback — summarising never fails a call
  8. ONE CALL_LOGGED action          source=AI_CALL, body=the summary
  9. last_call_summary               updated only with a REAL AI summary —
  │                                  a placeholder would pollute the next
  │                                  call's prompt
 10. extraction write-back           successful calls only, confidence-gated
 11. stage automation                §6.3
 12. completed_at set                later deliveries are duplicates…
  │
  └─ …except an UPGRADE: a delivery carrying something the stored result
     genuinely lacks (the vendor summary, extractions, a completed status)
     updates the SAME row and the SAME action in place. One call, one
     timeline entry. Every upgrade reason is additive — nothing can replace
     an AI summary with a fallback, or data with emptiness.
```

Classification is evidence-based, which matters more than it sounds:

| Derived flag | Means |
|---|---|
| `had_conversation` | there is a transcript, or talk time > 0 |
| `succeeded` | `completed`, **or** disconnected *with* a conversation |
| `failed` | a listed terminal failure **and** not succeeded |
| `terminal` | succeeded, failed, or a payload carrying a vendor summary |

A vendor `completed` with no transcript and no talk time is an accepted API
response, not proof that anybody spoke.

### 6.3 Stage automation

Uncommitted on the branch at the time of writing, and reviewed in full.

```
answered + conversation  ──▶ the workspace's configured "answered" stage
genuine failure (busy, no-answer, unreachable, silent disconnect)
                         ──▶ the configured "unanswered" stage
anything else            ──▶ nothing moves, and the reason is logged
```

Guards, in order: the two configured ids must differ; the target must exist in
this workspace, be live, and be `ACTIVE` (won and lost are decisions about the
deal, not records of a phone call); and the lead must either still be in the
workspace's `INITIAL` stage, or be the subject of a correction — a delayed
`completed` delivery overturning this automation's **own** earlier "unanswered"
verdict. A lead a person has since touched is left alone. The move reuses
`LeadService._apply_update`, so it is validated and writes a `STAGE_CHANGE`
action in its own `AUTOMATION` changeset, undoable without undoing the call log.

### 6.4 Configuration, not code

Which stages those are is **per workspace**, stored under one namespace in
`workspace.settings` and owned by `services/voice_settings.py`. Because
`settings` is an open JSONB bag, it is not made writable wholesale; instead
there is one narrow door:

| Route | Auth |
|---|---|
| `GET /settings/voice-outcome-stages` | any member |
| `PUT /settings/voice-outcome-stages` | workspace admin |
| `DELETE /settings/voice-outcome-stages` | workspace admin |

Exactly two stage ids, `extra="forbid"`, both validated against this
workspace's live active stages, every other setting preserved, nothing stored
unless wholly valid. No stage UUID appears anywhere in product code or tests.

The parallel configuration surface is `voice_mapping.py` + `voice_mappings.py`
— Bolna's extracted keys mapped to CRM fields, also rows, also per workspace.

### 6.5 Voice module inventory

| File | Role |
|---|---|
| `integrations/bolna.py` | The HTTP client — `BolnaClient`, `BolnaCallRequest`, `BolnaSettings` |
| `services/voice_calls.py` | Orchestration: trigger, webhook intake, upgrade, stage automation |
| `services/voice_postcall.py` | Payload normalisation, `NormalizedCallResult`, summarisation |
| `services/voice_context.py` | The context the agent gets, and continuity across calls |
| `services/lead_context.py` | This caller's CRM facts, rendered for speech |
| `services/program_context.py` | Programme pre-context from the KB |
| `services/voice_extraction.py` | Extraction write-back, confidence-gated |
| `services/voice_history.py` | Call history reads |
| `services/voice_settings.py` | The one settings namespace |
| `routers/voice.py` | Tenant routes + the key-authenticated Bolna webhook |
| `routers/voice_mappings.py` | Extraction mapping config |
| `web/src/features/calls`, `features/voice` | Call list, call detail, AI summary card, extraction settings |

---

## 7. Development workflow

### 7.1 The discipline

1. **One milestone at a time**, per `docs/00-milestones.md`. Do not start the
   next unprompted.
2. **Don't build ahead.** Speculative abstraction is the main failure mode on a
   system that is itself all abstraction. No provider interface "for later".
3. **When the spec is ambiguous, ask.** Don't guess silently.
4. **Commit per logical unit**, conventional commits.
5. **Never commit** `.env`, real customer data, or any real phone number or
   email.

The hardest rule to keep is the first one in §1. If you find yourself typing a
business term — `FORGE_WRITING`, `INTERVIEW_SCHEDULED`, `application_status`,
`mql` — into an enum, a migration or a seed file: stop. That is customer data,
not product code. Seeding a taxonomy is the single most common mistake here.
The demo seed builds a *fictional* workspace to exercise the engine; it is a
fixture, not a default. A new real workspace gets only 4 built-in fields, 4
stages, a default lost-reason set, 7 system call dispositions and 5 permission
templates. Nothing industry-specific.

### 7.2 Local environment

```bash
docker compose up -d
```

Brings up postgres, redis, minio, api, web. Outside Docker: `uv` for the API,
`pnpm` for the web app.

On this machine Docker Desktop fails on every start (error 1920), so the stack
comes up through `C:\Users\HP\start-crm.ps1` instead — `-NoStack` when the
containers are already running. Postgres is on **5433** locally, not 5432.

### 7.3 The gates

Both must be clean before anything lands.

```bash
cd api && uv run ruff check . && uv run mypy app && uv run pytest
```

```bash
cd web && pnpm lint && pnpm tsc --noEmit && pnpm test
```

### 7.4 Testing standards

| Requirement | Why |
|---|---|
| Every service function gets a unit test | — |
| Every endpoint gets happy-path, auth-failure **and cross-workspace-isolation** tests | the third is the one that catches the expensive bug |
| Every bug fix gets a failing regression test **first** | — |
| Real Postgres via testcontainers | JSONB and expression indexes don't behave the same on SQLite |
| Field-permission tests on every read and write path | mandatory, not optional |
| Performance tests against a 50,000-lead demo workspace | list endpoint p95 < 300 ms |

Frontend testing is Playwright only — there is no unit runner in `web/`.
`web/e2e/fixtures/api.ts` is a full API stub, so specs drive real component
behaviour without a backend; a new endpoint the UI calls needs a handler added
there, method-guarded.

Register every new tenant-scoped route in `api/tests/isolation/` in the same
change that adds it. The matrix test exists precisely because that step is easy
to forget, and it currently fails on 12 pre-existing `/voice/*` routes that were
never registered — a known, tracked gap.

### 7.5 Migrations

One Alembic revision per milestone. Never edit an applied one. **Never generate
DDL at runtime** — configuration is rows, and the field engine exists so that
adding a customer field is an INSERT, not a migration.

### 7.6 Deployment

Railway hosts `api` and `web`, deployed by CLI upload rather than from git:

Railway hosts `api` and `web`, and **both deploy from git** — not by CLI
upload, as this section claimed until 2026-12-05. Each service watches
`quazrelevate-god/levelup-crm` on branch `feat/voice-agent`, with root
directory `api` and `web` respectively.

Two consequences worth stating plainly, because neither is obvious from the
repo:

1. **There is no separate deploy step.** Pushing `feat/voice-agent` deploys
   both services at once, onto live custom domains. `checkSuites` is off, so
   Railway does not wait for CI — a red build still ships.
2. **The push migrates production.** `api/Dockerfile`'s entrypoint runs
   `alembic upgrade head` before uvicorn, so any new revision on that branch
   applies to the production database as the container boots. A migration is
   therefore deployed by the same action that deploys the code, with no
   confirmation step in between.

So treat a push to this branch as a production release. `docs/07-runbook.md` is
the operator runbook: is it up, finding one request, webhooks not arriving,
missing leads, late reports, slow fields, sign-in problems, backups, capacity,
metrics.

### 7.7 Review workflow

The pattern this project has settled into, and the one that has caught the most:

1. **Read-only investigation first** — on live integrations especially, with an
   explicit no-write constraint. Report before touching.
2. **A dry-run proposal** for anything that changes the live Bolna agent, with
   the exact before/after.
3. **Apply only after approval**, saving the pre-change config so a revert is
   byte-verifiable. Two experiments (a static acknowledgement node, a KB source
   swap) were piloted and reverted cleanly this way.
4. **Read-only code review** of the uncommitted diff before committing:
   workspace isolation, authorization, race conditions, test strength, secrets.

---

## 8. Architecture at a glance

```
┌──────────────────────────────────────────────────────────────────────┐
│  BROWSER                                                             │
│  React 18 · TS · Vite · Tailwind 4 · TanStack Query + Table          │
│  routes/ (24 pages)   features/ (13)                                 │
│  forms built AT RUNTIME from the workspace's field definitions       │
└────────────────────────────────┬─────────────────────────────────────┘
                                 │ /api/v1
┌────────────────────────────────▼─────────────────────────────────────┐
│  FastAPI                                                             │
│  ObservabilityMiddleware → request id + workspace id on every log    │
│                                                                      │
│  unscoped            /auth/*  /me/*                                  │
│  key-authenticated   /intake/*  /tally/*  /voice/bolna/{key}         │
│  tenant-scoped       /workspaces/{workspace_id}/*                    │
│                              │                                       │
│  routers (17, thin) ─▶ services (34) ─▶ models (42 tables)           │
│                              │                                       │
│      tenancy ── fields ── permissions ── changesets ── events        │
│      scoping    13 types    projection    one batch     outbox       │
│      session    + JSONB     + write       = one undo    (never call  │
│      features   + indexes   filter                      a webhook    │
│                                                         in-request)  │
└──────┬──────────────┬──────────────┬───────────────┬─────────────────┘
       │              │              │               │
┌──────▼─────┐ ┌──────▼─────┐ ┌──────▼──────┐ ┌──────▼──────────────┐
│ Postgres16 │ │  Redis 7   │ │  S3/MinIO   │ │  arq worker         │
│ JSONB      │ │ rate limit │ │ attachments │ │  scheduler (cron in │
│ expression │ │ cache      │ │             │ │  the WORKSPACE tz)  │
│ indexes    │ │ arq queue  │ │             │ │  outbox dispatcher  │
│ partial uq │ │            │ │             │ │  indexing           │
│ FTS        │ │            │ │             │ │                     │
└────────────┘ └────────────┘ └─────────────┘ └──────┬──────────────┘
                                                      │
                 ┌────────────────────────────────────┼──────────────┐
                 ▼                   ▼                ▼              ▼
          ┌────────────┐     ┌────────────┐   ┌────────────┐  ┌──────────┐
          │   Bolna    │     │  KB over   │   │   Tally    │  │   SMTP   │
          │ graph agent│◀────│   HTTP     │   │   forms    │  │          │
          │ 17 nodes   │     │ programme  │   │ HMAC-signed│  │ reports  │
          │ 8 RAG      │     │ markdown   │   │ → lead     │  │ + invites│
          │ 5 vectors  │     │ → context  │   │            │  │          │
          └─────┬──────┘     └────────────┘   └────────────┘  └──────────┘
                │ two webhooks per call: hangup, then completed
                └──▶ POST /api/v1/voice/bolna/{CRM_API_KEY}
                     normalise → match lead → lock row → summarise
                     → ONE CALL_LOGGED → extraction → stage automation
```

---

## 9. Where the rules come from

| Need to know | Read |
|---|---|
| What admins can configure | `docs/03-configuration-model.md` — **authoritative** |
| The rules that must never break | `CLAUDE.md` |
| Schema | `docs/01-data-model.md` |
| Endpoints | `docs/02-api-contract.md` |
| What to build next | `docs/00-milestones.md` |
| The TeleCRM feature audit | `docs/04-feature-coverage.md` |
| Voice integration contract (frozen sections) | `docs/06-voice-integration-contract.md` |
| Extraction mappings | `docs/12-voice-extraction-mappings.md` |
| Post-call automation | `docs/13-post-call-automation.md` |
| Operating it | `docs/07-runbook.md`, `docs/11-real-bolna-call-runbook.md` |

---

## 10. Known divergences and open items

Recorded rather than smoothed over — a workflow document that describes an
imagined tree is worse than none.

**Spec vs tree**

- `CLAUDE.md` lists **react-hook-form + zod** for runtime-built forms. Neither
  is in `web/package.json`; the runtime forms are hand-built. Either install
  them or amend the stack table.
- `CLAUDE.md` says telephony is out of scope for v1 and the voice agent is a v2
  concern not to build toward. The Bolna integration is now substantial and
  real. The spec should be updated to match what shipped.
- Both Dockerfiles still carry a "deployment images land in M11" comment that
  outlived M11.

**Open engineering items**

- 12 pre-existing `/voice/*` routes are unregistered in the isolation matrix,
  so `test_the_matrix_covers_every_workspace_scoped_route` fails. Those routes
  are scoped in practice but unproven by the suite.
- The 3 voice tables are absent from `test_database.py`'s expected-table list.
- The three `/settings/voice-outcome-stages` endpoints are not yet in
  `docs/02-api-contract.md` or the configuration model.
- Real-looking phone numbers appear in several test fixtures, against
  `CLAUDE.md`'s rule. Worth one sweep to a reserved range.
- Bolna's vector stores go cold after roughly 14–19 minutes with no supported
  warm-up endpoint, so the first retrieval after a quiet spell is slow. Mitigated
  by preloading programme context, not solved.
- 10 of the 40 KB ingestion URLs return 404 after section renames.
