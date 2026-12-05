# Voice latency optimization plan

**Date:** 2026-10-10 · **Agent:** LevelUp Learning KB Test
**Goal:** fastest possible first audio for greetings, goodbyes and questions
answerable from preloaded context, without losing accuracy or flow.
**Status:** investigation complete, **nothing applied.** No call placed, no
Bolna write, no file edited, no commit.

---

## 0. The finding that matters most

**Routing cost is a function of a node's edge count, and one node is paying for
a decision whose outcome is already determined.**

Measured across 18 calls, grouped by the branching factor of the node being
left:

| Source node | edges | distinct targets | mean routing cost | n |
|---|---|---|---|---|
| `reschedule`, `answer_program_identity`, `answer_questions_answers`, `answer_escalation_triggers`, `answer_objection_handling` | **1** | 1 | **0 ms** | 12 |
| **`answer_program_context`** | **3** | **1** | **261 ms** | **11** |
| `handle_change`, `close_next_step` | 2 | 2 | 580–598 ms | 9 |
| `greet_and_confirm`, `progress_check` | 5 | 5 | 579–604 ms | 31 |
| `conversation_router` | 12 | 12 | **720 ms** | 26 |

A node with exactly one edge transitions for **free** — no routing inference at
all. `answer_program_identity` has one edge with a *non-empty* condition and
still costs 0 ms, so it is the **edge count**, not the condition text, that
triggers the model call.

`answer_program_context` — the preloaded-context node, the exact fast path this
work is about — has **three edges that all point to the same single target**
(`conversation_router`). It pays **261 ms per visit** for a choice that cannot
change the destination. It was visited 9 times in 18 calls.

That is the cheapest, safest, highest-confidence win available.

---

## 1. Greeting and goodbye execution paths

### Greeting — already optimal, no change recommended

The call-opening greeting is **not** in the graph. It is
`agent_welcome_message` at agent level, 84 chars, spoken after
`welcome_message_delay: 100 ms`.

| | |
|---|---|
| Model calls | **0** |
| Routing inferences | **0** |
| Retrieval | none |
| Measured first audio | **159–214 ms** (`time_to_first_audio`, n=4) |

There is nothing to optimise here. The only lever is `welcome_message_delay`
100 → 0 ms, which is a deliberate pacing choice, not latency waste.

**The caller's *reply* to the greeting is a different path** and is model-driven:

```
caller speaks → ASR (51 ms)
             → routing  greet_and_confirm → progress_check   593 ms  (n=14)
             → progress_check LLM, node_type "llm", 1193-char prompt
                                            first token 308–481 ms
             → TTS first audio              7–185 ms
```

2 model calls. Telemetry bound ~966–1,095 ms; audio-measured delay on turn 1 of
the reference call: **0.76 s**.

`greet_and_confirm` has 5 edges (`handle_change`, `progress_check`,
`reschedule`, `goodbye_static`, `conversation_router`), which is why it costs a
full inference. That fan-out is doing real work — those are genuinely different
outcomes — so it is not waste.

### Goodbye — already deterministic, no LLM

`goodbye_static` is `node_type: "static"` with
`static_message.en = "Thanks {name}. Have a great day. Bye!"`, 0 edges, empty
prompt.

```
caller says goodbye → ASR (51 ms)
                    → routing  conversation_router → goodbye_static  671 ms (n=4)
                    → static TTS first audio                        ~100 ms
                      (no LLM call — measured TTS TTFT 97–102 ms previously)
```

1 model call — the routing decision only. Estimated ~820 ms total, the fastest
response path in the system. Reached in **6 of 18** flows.

**No change recommended.** The remaining 671 ms is the cost of *deciding* the
caller is leaving, and that decision is genuinely needed — hard-wiring it would
end calls prematurely, which is explicitly out of bounds. `reschedule →
goodbye_static` already runs at **0 ms** because `reschedule` has one edge, which
confirms the static node itself adds no model latency.

---

## 2. Preloaded context vs retrieval — current behaviour

Two distinct answer paths exist, and the preloaded one already carries
comparable traffic:

| | Preloaded | Retrieval |
|---|---|---|
| Node | `answer_program_context` | 8 × `answer_*` RAG nodes |
| Context source | `crm_program_context` + `crm_lead_context`, built by the CRM at trigger time | LanceDB, 5 vector stores per node, 40 total |
| Flows reaching it | **8 of 18** | **7 of 18** |
| Visits | 9 | 7 (`program_identity`) + 5 (others) |
| Retrieval cost | **none** | 170–199 ms warm, **3,742–4,687 ms** cold |
| Node prompt | 3,395 chars (largest in the graph) | 449–1,699 chars |

`answer_program_context` has three hand-off conditions back to the router, all
targeting `conversation_router`:

1. "No programme context was preloaded for this call"
2. "The caller has asked more than one thing on this node"
3. "The preloaded programme context does not contain enough information to
   answer the caller's…"

**Condition 3 is the safety valve that preserves accuracy** — when the preloaded
context is insufficient, control returns to the router, which can then select a
retrieval node. That mechanism must survive any change.

Three router edges were **never taken in 18 calls**:
`answer_persona_positioning`, `answer_abandoned_lead_script`,
`answer_voice_agent_example` — 874 chars of condition text, plus 15 vector
stores, evaluated on every routing decision. `fallback` was also never reached.

---

## 3. Per-path trace with model calls and measured latency

Steady state (after the first router entry). Routing figures are measured means;
ASR/LLM/TTS are corpus medians under the current configuration.

| Path | Model calls | Retrieval | Measured / estimated first audio |
|---|---|---|---|
| **A. Greeting (call opens)** | 0 | — | **159–214 ms** (measured) |
| **B. Reply to greeting** | 2 (route 593 + LLM) | — | ~1,095 ms bound; **0.76 s** measured |
| **C. Goodbye** | **1** (route 671) | — | ~820 ms estimated |
| **D. General question from preloaded context** | 2 (route 612 + LLM 339) | none | ~1,187 ms bound; **median 1.45 s** measured |
| **E. Question needing retrieval** | 2 (route 746 + LLM 861) | 1 | **6,662 ms** on the one observed cold turn |
| **F. Follow-up on the same node** | 2 (self-loop route 261–598 + LLM) | reuses | ~0.6–1.4 s |

Composition of the median preloaded-context turn (path D), summing to 1,187 ms
against a measured 1.45 s — the ~260 ms residue is transport and buffering:

| Stage | ms | Share |
|---|---|---|
| ASR final segment | 51 | 4 % |
| Free return hop `answer_* → router` | 0 | 0 % |
| **Routing `router → answer_program_context`** | **612** | **52 %** |
| LLM first token | 339 | 29 % |
| TTS first audio | 185 | 16 % |

Across the reference 107 s call, routing accounted for roughly **6.7 s of the
17.6 s the caller spent waiting** — about 38 %.

The first router entry of a call costs **two** billed inferences
(`progress_check → conversation_router` 619 ms, then
`conversation_router → answer_X` 612 ms); afterwards the return hop is free and
each turn pays one.

---

## 4. Causes of avoidable latency, with evidence

| # | Cause | Evidence | Avoidable? | Confidence |
|---|---|---|---|---|
| C1 | `answer_program_context` pays 261 ms for a 3-edge choice with **1 distinct target** | 1-edge nodes measured at 0 ms (n=12); this node 261 ms (n=11) | **Yes** | **High** |
| C2 | Router's 12-way fan-out costs 720 ms; 3 edges never used | visit counts 0 for three nodes across 18 calls; cost rises with edge count | Partly | Medium |
| C3 | Self-loop routing: deciding to *stay* on a node costs a full inference | `handle_change→handle_change` 611 ms ×7, `answer_program_context→answer_program_context` 598 ms ×4, `greet_and_confirm→greet_and_confirm` 470 ms ×3 | Unknown — may be inherent to Bolna | Low |
| C4 | Cold retrieval 3,742–4,687 ms vs 170–199 ms warm | 12 samples, strictly bimodal; same node appears in both bands | Mitigated, not fixed | High |
| C5 | Answer length up to **18.63 s** measured / 20.8 s reported | caller listened 44.0 s vs waited 17.6 s — **2.5×** | Yes | High |
| C6 | Routing prompt grows with history, 569 → 655 ms | input tokens 1,682 → 2,083, cached 1,536 → 1,920 | Partly | Medium |
| C7 | ASR, LLM TTFT, TTS TTFT | 51 / 339 / 185 ms — at or near provider floors | **No** | High |

Already correct and not to be touched: `optimize_latency: true`,
`endpointing: 300`, `buffer_size: 20`, `speed: 1.0`, streaming enabled on both
transcriber and synthesizer, `goodbye_static` as a static node, the
preloaded-context node existing at all.

---

## 5. Prioritized plan

| Rank | Change | Expected gain | Confidence | Risk | Effort |
|---|---|---|---|---|---|
| **1** | Collapse `answer_program_context`'s 3 edges to 1 | **~261 ms per visit** on the preloaded fast path | **High** | **Low** | 1 field |
| **2** | Brevity constraint in `agent_information` | 18.6 s → target ≤6 s answers | High on length, Medium on perception | Medium (accuracy) | 1 field |
| 3 | Remove the 3 unused router edges | ~50–150 ms on every router hop | Medium-low | Medium | 3 edges + 3 nodes |
| 4 | Investigate self-loop routing (C3) | up to ~600 ms on follow-ups | Unknown | n/a — investigation | read-only |
| 5 | Extend preloaded context to more intents | avoids 3.7–4.7 s cold retrieval | Medium | Medium | code + prompt |
| 6 | `welcome_message_delay` 100 → 0 | 100 ms, once per call | High | Low | 1 field |

**Rationale for the order.** #1 is the only change that is simultaneously
high-confidence, low-risk and single-field. #2 is ~10× larger in magnitude but
carries accuracy risk, so it needs the gate below. #3 onwards are speculative or
larger.

---

## 6. Exact proposed changes — none applied

### Change 1 — collapse the redundant fan-out (recommended first)

**Path:** `tasks[0].tools_config.llm_agent.llm_config.nodes[id=answer_program_context].edges`

**Before** — 3 edges, all `to_node_id: conversation_router`:
```
[0] cond "No programme context was preloaded for this call"
[1] cond "The caller has asked more than one thing on this node"
[2] cond "The preloaded programme context does not contain enough information…"
```

**After** — 1 edge, same target:
```
[0] to_node_id: conversation_router, condition: ""
```

**Critical accuracy preservation.** Those three conditions are also the node's
instruction about *when to hand back*. Removing them from `edges` must not
remove the behaviour, so the three circumstances move into the node's own
`prompt` (3,395 chars) as an explicit hand-back instruction — the node is told
to return to the router when context is missing, insufficient, or the caller
asked several things. **Condition 3 is the accuracy safety valve and must be
preserved verbatim in meaning.**

This makes it a two-field change (`edges` + `prompt`) on one node, still a single
PUT.

**Open question that must be resolved first (read-only):** whether Bolna uses
edge conditions for anything beyond destination selection. If conditions also
gate *when* the node yields, collapsing them changes behaviour even with the
prompt updated. Evidence that it is safe: `answer_program_identity` has one edge
with a non-empty condition and transitions at 0 ms, so a single edge is taken
unconditionally regardless of its text. **This should be confirmed with Bolna
support before applying.**

### Change 2 — answer length

**Path:** `…llm_config.agent_information` (7,369 chars)

Append one explicit instruction: answer in at most two or three sentences,
offer to expand rather than pre-empting. **Do not lower `max_tokens`** from 250
— it is not the binding constraint (observed answers are well under it) and
lowering it truncates mid-sentence.

### Change 3 — remove unused router edges

Remove edges 3, 5, 8 (`answer_persona_positioning`,
`answer_abandoned_lead_script`, `answer_voice_agent_example`) and optionally the
nodes. Reduces the router to 9 edges and the condition text from 5,025 to 4,151
chars.

**Caveat:** "never visited in 18 internal test calls" is not "never needed".
Those intents would fall through to `fallback`. Recommend deferring until there
is production traffic evidence.

---

## 7. Regression tests

The CRM side has real test coverage; the Bolna graph does not, so verification
is measurement plus a scripted call.

**Repo tests (for Change 5 only, if the preloaded context is extended)**
- `api/tests/test_program_context.py` and `test_lead_context.py` already cover
  context construction; extend with the new sections, asserting the
  1,800/1,500-char ceilings still hold and no customer field name is hardcoded.
- The existing source-naming tests that previously caught real example keys must
  stay green.

**Graph verification (Changes 1–3, 6)** — the established procedure:
1. `GET` and save the byte-exact baseline before any write.
2. Apply by full-document `PUT`; verify the re-read diffs in **exactly** the
   intended paths.
3. Structural assertions: node count, 8 `rag_config` blocks, router edge count,
   `agent_information` length, `buffer_size` 20, `speed` 1.0,
   `endpointing` 300.
4. One scripted call; pull `latency_data` and confirm
   `answer_program_context → conversation_router` now reports **0 ms** (the
   direct test of Change 1).
5. Recording-based measurement, which now works: fetch
   `telephony_data.recording_url` **with no Authorization header**, decode,
   validate channel separation (correlation < 0.3, both-active < 25 %, totals
   within ~2 s of telemetry), then compare response-start delay against the
   **measured baseline of median 1.45 s** and answer duration against 18.63 s.

**Accuracy gate — mandatory for Change 2, and for Change 1 because it edits the
hand-back instruction.** Before and after, ask for each of the five courses:
fee, payment schedule, deadline, eligibility, duration and delivery mode. Any
changed or lost fact fails the change outright, regardless of latency gain.
`answer_program_context` must still hand back to the router when the preloaded
context is insufficient — verify with a question deliberately outside the
preloaded sections.

---

## 8. Rollback

Identical for every change, and already exercised twice on this agent:

1. Save the verbatim `GET` body before the write (raw bytes, not re-serialized).
2. Roll back by `PUT`-ing that baseline unmodified.
3. Re-read and confirm zero differing paths outside the volatile server fields.

A rollback script with a drift guard already exists
(`endpointing_rollback.py` — refuses to run if live has changed beyond the
expected field). The same shape applies per change.

**Concurrency warning, unchanged:** the API exposes no `ETag`, no
`Last-Modified` and no version id, so a full-document PUT is last-writer-wins.
This agent has a demonstrated outside editor — `endpointing` was reset from 300
to 500 on 2026-10-09 by something outside this workstream. Re-GET and compare
`updated_at` immediately before every write.

---

## 9. Expected benefits and uncertainties

| Change | Expected benefit | Uncertainty |
|---|---|---|
| 1. Collapse fan-out | ~261 ms per visit to the preloaded node; ~18 % of the 1.45 s median turn | Whether edge conditions have non-routing semantics. Mitigated by moving them into the prompt; **confirm with Bolna before applying** |
| 2. Brevity | 18.6 s → ≤6 s answers; the caller's 44.0 s of listening is the largest single quantity measured | Shorter answers may omit a fee or deadline. Perception benefit is inferred, not measured |
| 3. Unused edges | ~50–150 ms, extrapolated from the edge-count trend (1→0, 3→261, 12→720 ms) | Not a measured relationship; caching may absorb most of it. Intents could regress to `fallback` |
| 4. Self-loops | up to ~600 ms on follow-ups | May be inherent to Bolna's per-turn edge evaluation and not configurable at all |
| 5. More preloaded context | avoids 3.7–4.7 s cold retrieval on more turns | Risks answering from stale or insufficient context — the accuracy valve matters most here |
| 6. Welcome delay | 100 ms, once per call | Deliberate pacing; may feel abrupt |

**What will not improve:** ASR (51 ms), LLM first token (339 ms) and TTS first
audio (185 ms) are at or near provider floors and are not worth effort. The
router's own decision cost (~720 ms) is largely irreducible — prefill is already
well cached (1,536–1,920 of 1,682–2,083 tokens) and the output is only 35–44
tokens.

**Honest ceiling.** Changes 1, 3 and 6 together target roughly 400–500 ms of a
1,450 ms median — a real but modest improvement. The measurement that dominates
the caller's experience is Change 2: they spend **2.5× longer listening to
answers than waiting for them**.

---

## 10. Compliance

Read-only throughout. No call placed, no Bolna write, no PUT/PATCH/POST/DELETE,
no file edited outside this new report, no deploy, no commit. Evidence came from
the already-saved current configuration, the already-saved 20-execution corpus,
and repository files. No credential, phone number or signed recording URL
appears here.

Scratchpad artifact: `graph_trace.py`.
