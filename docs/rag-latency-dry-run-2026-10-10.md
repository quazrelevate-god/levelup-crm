# RAG latency optimization — dry-run report

**Date:** 2026-10-10 · **Scope:** read-only investigation, no changes applied
**Agent:** `c6f87fbb-…` ("LevelUp Learning KB Test"), `updated_at 2026-10-09T15:14:58`
**Status:** candidates prepared, **not applied**. No live Bolna writes. No commits, pushes or deploys.

---

## 0. Headline

**The proposed optimization targets the wrong variable.**

Reducing `similarity_top_k` from 10 to 5 (or 3) cannot remove the ~3.7 s cold
retrieval cost, because **a warm query at the same `top_k=10` completes in
170–199 ms**. The ~3.6 s delta is a fixed per-node initialization cost, not a
function of how many chunks are returned. Tuning `top_k` would change the warm
190 ms path and the answer prompt size; it would leave 95 % of the problem
untouched.

Two things were also falsified or newly discovered along the way:

1. **The "cold start is idle-driven" hypothesis is false.** 3.8 min of idle
   produced a 170 ms query; 0.2 min of idle produced a 3742 ms query.
2. **`endpointing` has regressed to 500 ms on the live agent** — it was 300 ms
   through 2026-10-07. That is +200 ms on *every* turn of *every* call, and it
   is a one-field fix. It is the largest verified, actionable latency item
   found in this investigation.

---

## 1. Root-cause findings

### 1.1 Verified facts

**V1 — The configuration does not live in this repository.**
`grep -rniE "similarity_top_k|score_threshold|rerank|vector_id|lancedb|knowledgebase"
api/app/ --include=*.py` returns **zero matches**. The CRM sends `user_data` and
receives webhooks; it has no retrieval code and no retrieval settings. The
source of truth is the live Bolna agent config plus Bolna's knowledge-base
records.

**V2 — Retrieval topology.** 8 RAG nodes, provider `lancedb`, reranker
**disabled** (`enabled: false`, configured `candidate_count 20 / final_count 5`,
inert while disabled). Each node references **5 distinct vector stores**, and no
store is shared between nodes — **40 distinct vector stores in total.**

> Corrects an earlier figure used in this project's notes: "5 LanceDB vector
> stores" is wrong. It is 5 per node across 8 nodes.

**V3 — Each node is one KB section across all five courses.**

| Node | Stores | KB section (× 5 courses) |
|---|---|---|
| `answer_program_identity` | 5 | `01-program-identity` |
| `answer_questions_answers` | 5 | `02-questions-answers` |
| `answer_persona_positioning` | 5 | `03-persona-positioning` |
| `answer_escalation_triggers` | 5 | `04-escalation-triggers` |
| `answer_abandoned_lead_script` | 5 | `05-abandoned-lead-script` |
| `answer_objection_handling` | 5 | `06-objection-handling` |
| `answer_pricing_cohorts` | 5 | `07-pricing-and-cohorts` |
| `answer_voice_agent_example` | 5 | `08-voice-agent-example` |

All 40 referenced stores are sourced from the **GitHub Pages** host. The Railway
KB rollback is confirmed complete at the agent level.

**V4 — `similarity_top_k` is configured in three places, with three different
values.** This is the single most important configuration finding:

| Location | Value |
|---|---|
| `nodes[].rag_config.similarity_top_k` | `null` |
| `nodes[].rag_config.vector_store.provider_config.similarity_top_k` | **10** |
| Bolna KB record, `similarity_top_k` (all 46 records) | **15** |

`nodes[].rag_config.provider_config` carries only `vector_ids` — no `top_k`, no
threshold. **Which value the runtime honours is not determined by inspection.**
`score_threshold: 0.1` appears only at the node `vector_store.provider_config`
level, consistently across all 8 nodes.

**V5 — Chunking.** All 46 KB records: `chunk_size 512`, `overlapping 20`,
`status processed`. Units for `chunk_size` (tokens vs characters) are not stated
by the API.

**V6 — Latency distribution** (n = 20 executions, 2026-10-07 → 2026-10-10;
`latency_data` is returned inline by `GET /v2/agent/{id}/executions`):

| Measure | n | p50 | p95 | min | max |
|---|---|---|---|---|---|
| RAG `query_time` | 13 | 3786 ms | 4113 ms | 170 ms | 4687 ms |
| Routing inference | 85 | 587 ms | 919 ms | 0 ms | 1890 ms |
| LLM time-to-first-token | 55 | 338 ms | 536 ms | 286 ms | 757 ms |

The RAG distribution is **strictly bimodal**: 4 samples at 170–199 ms, 9 samples
at 3742–4687 ms, and **nothing in between**. A p50 is therefore a poor summary —
the right description is "fast mode or slow mode".

**V7 — The idle-correlation hypothesis is falsified.** Gap since the previous
call ended, against the first RAG query of the call:

| Idle before call | First RAG query |
|---|---|
| 0.2 min | 3742 ms |
| 0.8 min | 3786 ms |
| 1.1 min | 4687 ms |
| 2.8 min | 3746 ms |
| **3.8 min** | **170 ms** |
| 284.9 min | 4113 ms |
| 650.7 min | 3885 ms |

The *longest* idle gap among the sub-5-minute cases produced the *fastest*
query. Idle time does not predict retrieval latency.

**V8 — `top_k` cannot be the cause of the 3.6 s.** Every sample — fast and slow
— ran under the same configuration (`top_k` 10/15, threshold 0.1, reranker off).
Warm queries at that configuration return in 170–199 ms. Whatever consumes the
other ~3.6 s is therefore independent of retrieval breadth.

**V9 — `endpointing` has regressed on the live agent.** Traced across every
saved configuration snapshot:

| Snapshot | endpointing | buffer_size | speed |
|---|---|---|---|
| `agent_backup_prelatency_…0929` | 500 | 40 | 0.9 |
| `agent_latency_after` → `kbp_rolledback` (6 snapshots, to 10-07 21:10) | **300** | 20 | 1.0 |
| **live, `updated_at 2026-10-09T15:14:58`** | **500** | 20 | 1.0 |

`buffer_size` and `speed` held; `endpointing` did not. The change happened on
2026-10-09, after this project's last agent write (2026-10-07 21:10), so it
originated outside this workstream — most likely a dashboard edit or an
unrelated PUT. Transcriber is Deepgram `nova-3`; synthesizer is Sarvam.

**Consequence:** the 190 ms/3862 ms figures in the task brief were measured when
endpointing was 300. The live agent is now 200 ms slower per turn than the
configuration those measurements describe.

**V10 — Orphaned knowledge-base records.** 46 KB records exist; 40 are
referenced. The 6 unreferenced ones are the 5 Railway `07-pricing-and-cohorts`
stores created during the reverted KB pilot, plus one unrelated PDF
(`roverland_voyage_rag_kb (1).pdf`) that appears to belong to another project.
Nothing was deleted, per the original pilot instruction.

**V11 — Bolna's KB usage metadata is unreliable.** All 46 records report
`is_used_by_agents: false` and `agent_count: 0`, while 40 of them are
demonstrably referenced by this agent's node configuration. Do not use those
fields to decide what is safe to delete.

### 1.2 Best-supported hypothesis (not proven)

**H1 — Warm-up is per *node* (per vector-store set), and survives across calls
for at least ~5 minutes.**

Pairing each call's RAG query times against the answer nodes in its
`node_flow`:

| Call (UTC) | RAG queries | Distinct answer nodes in flow |
|---|---|---|
| 10-07 15:37 | 3742, 3794 | 2 different nodes → both slow |
| 10-07 15:42 | 170 | same node as 4.9 min earlier → fast |
| 10-08 13:24 | 4687, **195** | same node twice → second fast |
| 10-09 15:10 | 3786, **199** | same node twice → second fast |
| 10-09 15:15 | 3746, 197 | (attribution ambiguous) |
| 10-10 02:08 | 3885 | node not queried for 653 min → slow |
| 10-10 06:55 | 4113, 4038, 3983 | 3 different nodes → all slow |

Every sample is consistent with "a node queried recently is fast; any other node
is slow", and **inconsistent with both** "the first query of a call is slow" (the
10-07 15:42 call's only query was fast) and "idle time predicts latency" (V7).

**Attribution caveat:** `latency_data.rag` carries `turn` numbers but not the
node name, so queries were paired positionally against `node_flow`. In two calls
the answer-node count exceeded the RAG-query count, so those pairings are
approximate. The aggregate conclusion does not depend on them; the per-row node
labels do.

**H2 — The ~3.6 s is per-node initialization, plausibly proportional to the 5
stores a node must open.** Untestable without changing configuration.

### 1.3 Not established

| Question | Status |
|---|---|
| **Does a higher `score_threshold` mean stricter filtering?** | **UNVERIFIED — blocks Candidate B.** No Bolna documentation for `rag_config` was found. Comparable systems differ in direction: LangChain's LanceDB `score_threshold` filters on a 0–1 *similarity* (higher = stricter), while ElevenLabs exposes a *maximum vector distance* (higher = looser). If Bolna's field is a distance, raising it would **loosen** retrieval — the opposite of intent. |
| Which of the three `similarity_top_k` values is effective | Unresolved (V4) |
| What the 3.6 s consists of (network, embedding, index open, model load) | Not decomposable — Bolna reports a single `query_time` |
| Whether `chunk_size 512` is tokens or characters | Not stated by the API |
| Number of chunks actually retrieved per query | **Not observable** via the API — see §4 |

---

## 2. Exact locations and source of truth

| Setting | Location | Current value |
|---|---|---|
| `similarity_top_k` (effective?) | live agent → `tasks[0].tools_config.llm_agent.llm_config.nodes[].rag_config.vector_store.provider_config.similarity_top_k` | 10 |
| `similarity_top_k` (outer) | same path, `.rag_config.similarity_top_k` | `null` |
| `similarity_top_k` (KB) | `GET /knowledgebase/all` → per record | 15 |
| `score_threshold` | `…rag_config.vector_store.provider_config.score_threshold` | 0.1 |
| `reranker` | `…provider_config.reranker.enabled` | `false` |
| `vector_ids` | `…provider_config.vector_ids` (and mirrored in `rag_config.provider_config`) | 5 per node, 40 total |
| `chunk_size` / `overlapping` | KB record, fixed at ingestion | 512 / 20 |
| `endpointing` | `tasks[0].tools_config.transcriber.endpointing` | **500** (was 300) |

**Writes to any of the agent paths require `PUT /v2/agent/{id}` with the full
`agent_config`.** `PATCH` silently ignores nested `tasks` changes — established
earlier in this project and unchanged.

`chunk_size` and `overlapping` are properties of the ingested store. Changing
them is not a config edit; it requires re-ingestion, which would create new
`vector_id`s and a new agent reference set.

---

## 3. Candidate configurations (prepared, not applied)

Per node, at `rag_config.vector_store.provider_config`:

| | `similarity_top_k` | `score_threshold` | Addresses the 3.6 s? | Blocked? |
|---|---|---|---|---|
| **Baseline** | 10 | 0.1 | — | — |
| **Candidate A** | 5 | 0.1 | **No** (V8) | no |
| **Candidate B** | 5 | stricter value TBD | **No** (V8) | **Yes** — threshold direction unverified (§1.3) |
| **Candidate C** | 3 | 0.1 | **No** (V8) | no; highest accuracy risk (§5) |

Each candidate changes one variable relative to the baseline except B, which
changes two and is therefore not independently measurable — flagged as the
brief requires.

**No value for Candidate B's threshold is proposed.** Proposing one before the
score semantics are established would be a guess with a 50 % chance of doing the
opposite of what is intended.

---

## 4. Test results

**No test was executed. No candidate was applied.**

Testing cannot be performed safely or independently, for four separate reasons:

1. **No isolated harness exists.** Retrieval runs entirely inside Bolna. There is
   no local retrieval code (V1), so there is nothing to run offline against the
   same stores.
2. **No evaluation dataset exists.** Searched: no KB eval fixtures, no golden
   question set, no retrieval tests anywhere in `api/tests/` or `web/e2e/`.
3. **The key metrics are unobservable.** `latency_data.rag` exposes only
   `query_time`. The number of retrieved chunks, their identity, and their
   relevance are not returned by the API — so "number of retrieved chunks",
   "relevance of retrieved chunks" and "missing facts" from the Phase 3 metric
   list cannot be measured through any read-only interface. Judging them would
   require inferring from answer text, which is a proxy, not a measurement.
4. **Any test requires a production write.** There is one agent. Measuring a
   candidate means `PUT`-ing it live and placing real calls — which is precisely
   what the hard constraints forbid.

### Proposed test plan, for approval

*Prerequisite:* resolve the two blockers first — threshold semantics (§1.3) and
which `top_k` is effective (V4). Until then a measured difference cannot be
attributed to the setting that was changed.

1. **Clone the agent** (`POST /v2/agent` with the current config under a test
   name) so no candidate is ever applied to the production agent. Verify the
   clone references the same 40 `vector_id`s.
2. **Warm/cold control.** Because warmth is per node (H1), every measurement
   must state the node and the time since that node was last queried. A cold
   measurement requires a node untouched for > 1 h; a warm one, a repeat within
   ~5 min.
3. **Question set**, each tagged with its expected source section and course:
   course identity; standard pricing; assisted pricing; application fee;
   payment deadline; admissions and eligibility; schedule and delivery; a
   question spanning two sections; a question with no KB answer; and a
   paraphrased/ambiguous question.
4. **Per run, record:** node, warm/cold, `query_time`, routing `latency_ms`, LLM
   TTFT, synthesizer TTFT, the answer text, and a manual correctness judgement
   against the KB source. Chunk counts remain unavailable — note this rather
   than estimating.
5. **Repetition.** ≥5 cold and ≥5 warm samples per candidate per question class.
   Given the bimodal distribution (V6), report the two modes and the proportion
   in each, not a mean.
6. **Accuracy gate.** Any candidate that changes a fee, deadline or eligibility
   answer for any course fails outright, regardless of latency gain.

---

## 5. Accuracy regressions and risks

**R1 — `top_k` is shared across five competing course documents (high).** Each
node's 5 stores are the *same section for five different courses*. A pricing
query hits five course pricing documents at once. At `top_k=10` that is ~2
chunks per course; at `top_k=5`, ~1; at `top_k=3`, fewer than one. A fee question
could easily retrieve only the wrong courses' fee chunks. Candidate C is the
most exposed, Candidate A materially exposed.

Evidence this is a live failure mode: a pricing line for one course was
previously misread in this project because the fee sat deep in a truncated
chunk. With `chunk_size 512` and pricing documents carrying fee, deadlines and
cohort dates together, the correct fact is frequently not in the first chunk.

**R2 — Multi-document questions degrade first.** Anything needing identity +
pricing, or eligibility + schedule, needs breadth across sections. Reducing
`top_k` reduces exactly that headroom.

**R3 — Raising the threshold in the wrong direction (critical, if B is applied
blind).** If `score_threshold` is a distance bound, raising it admits *less*
relevant chunks — a silent accuracy regression with no latency benefit.

**R4 — Unknown-programme leads carry all the risk.** `crm_program_context`
already preloads the lead's own programme, pricing included, so for leads with a
known programme the retrieval path is largely bypassed. Leads with no programme
on record, and off-programme questions, fall through to RAG — and they are the
population a `top_k` reduction would hurt.

**R5 — Nothing mitigates R1 at the retrieval layer.** The reranker is disabled;
there is no per-course filter on the vector stores; the node cannot be told
which course the caller is asking about.

---

## 6. Recommendation

**Do not apply Candidate A, B or C as a latency fix.** They do not address the
measured root cause (V8), and A and C carry a real accuracy risk (R1) in
exchange for no cold-path gain.

Ranked by verified value, for separate approval:

**1. Restore `endpointing` 500 → 300 (recommended first).** A verified
regression (V9), +200 ms on every turn of every call, one field, instantly
reversible, no accuracy implication. This is the only change in this
investigation that is both measured and low-risk.

**2. Reduce the number of cold-start *events*, not the cost of each.** Since
warmth is per node (H1), a call touching three RAG nodes pays ~3.7 s three
times — the 10-10 06:55 call spent ~12.1 s in retrieval across three nodes.
Levers: extend preloaded context to the remaining high-frequency intents so
fewer nodes are reached; or consolidate the 8 nodes / 5-stores-per-node topology
so fewer distinct store sets need warming. Both are graph changes and need their
own dry run.

**3. Resolve the two configuration unknowns** (V4, §1.3) before touching
retrieval parameters at all. Until then no `top_k` or threshold change is
measurable or safe.

**4. Only then consider `top_k`,** and for its real benefit — smaller answer
prompts, hence lower LLM TTFT (p50 338 ms) — not for the cold path. Pair it with
the accuracy gate in §4.6.

Also worth a separate decision: the 6 orphaned KB records (V10). Harmless but
untracked, and `is_used_by_agents` cannot be trusted to confirm that (V11).

---

## 7. Rollback instructions

**Nothing was changed, so no rollback is required.** For whenever a candidate is
approved:

1. **Before any write**, save the live config:
   `GET /v2/agent/{id}` → `rag_pre_<timestamp>.json`.
2. **Apply** with `PUT /v2/agent/{id}` and the complete `agent_config`
   (`PATCH` silently drops nested `tasks` edits).
3. **Verify** by re-reading and diffing against the saved baseline — only the
   intended fields should differ.
4. **Roll back** by `PUT`-ing the saved baseline verbatim, then re-reading and
   confirming the result is byte-identical to it. This is the procedure already
   used successfully for the `ack_pricing` and KB-source pilots.

A usable baseline from this session: `rag_live_20261010.json` (71,003 bytes,
captured 2026-10-10 from `updated_at 2026-10-09T15:14:58`). Note it already
contains the `endpointing: 500` regression, so it is a rollback target for
retrieval work, **not** a model of the intended latency configuration.

---

## 8. Files inspected and changed

**Inspected, read-only — repository**

- `api/app/` (full grep for retrieval settings — no matches)
- `api/app/config.py`, `api/app/integrations/bolna.py`
- `api/app/services/program_context.py`, `lead_context.py`, `voice_calls.py`
- `api/tests/`, `web/e2e/` (searched for retrieval eval assets — none found)
- `.env` — read for credentials only; **no secret value was printed, logged or
  written to any file**

**Inspected, read-only — Bolna API (GET only)**

- `GET /v2/agent/{id}` → saved `rag_live_20261010.json`
- `GET /v2/agent/{id}/executions` → 20 executions with inline `latency_data`
- `GET /knowledgebase/all` → saved `kb_live_20261010.json` (46 records)
- `GET /v2/executions/{id}` → **404, endpoint does not exist**; `latency_data`
  comes from the list response instead

**Inspected — prior snapshots** (scratchpad): `agent_backup_prelatency_…`,
`agent_latency_after`, `ack_pre`, `ack_post`, `rev_post`, `kbp_pre`,
`kbp_rolledback`, `ex_latest`, `lat_exec`, `lat2_list`, `kb_all`

**Created** (scratchpad analysis artifacts, no production effect):
`rag_probe.py`, `rag_samples.py`, `rag_attrib.py`, `rag_live_20261010.json`,
`kb_live_20261010.json`, `rag_samples.json`, `rag_samples.log`

**Created** (repository): this report.

**Changed:** no repository source file, no test, no live Bolna configuration, no
environment variable, no secret. No commit, push or deploy.
