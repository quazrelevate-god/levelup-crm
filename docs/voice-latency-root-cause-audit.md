# Voice latency root-cause audit

**Date:** 2026-10-10 · **Agent:** LevelUp Learning KB Test
**Symptom under investigation:** the AI takes too long to respond after the user
finishes speaking, on almost every question.
**Mode:** investigation only. GET requests and on-disk recordings. No writes, no
calls, no configuration change.

---

## 0. The one-line answer

**The end-to-end delay the symptom describes cannot be measured with the
telemetry that exists.** Bolna records *durations*, never *timestamps*, so there
is no origin from which to compute "end of user speech → first audio". The one
field named `time_to_first_audio` is call-level connect time (159–214 ms), not
per turn.

What the data *can* prove:

1. **Routing is the largest measured component of the pre-speech path** —
   p50 520 ms, and ~1.0–1.2 s on any turn that traverses the router. Larger than
   LLM first-token and TTS first-audio combined. *High confidence.*
2. **Transcript finalization is not the median bottleneck** — p50 48–51 ms
   across 93 turns. *High confidence.*
3. **RAG cannot explain "almost every question"** — only 1 retrieval occurred
   across the 4 calls under the current configuration. *High confidence.*
4. **The agent speaks for up to 20.8 s in a single turn.** That is an order of
   magnitude larger than any pre-speech component and is the strongest candidate
   for what "too long" actually describes. *Medium confidence — the numbers are
   firm, the attribution to user perception is a hypothesis.*
5. **Summed components give an upper bound of ~1–2.7 s on a normal turn**, below
   the subjective complaint. Either an interval exists that nothing records, or
   the perception includes waiting out the agent's previous answer. *Unresolved.*

---

## 1. Corpus

| | |
|---|---|
| Executions returned by the API | 20 |
| With per-turn routing + LLM telemetry | 18 |
| **Placed after the endpointing 300 ms change (08:11:40Z)** | **4** |
| Call selected for the detailed table | `call-7caec7ff74`, 8 turns, 107 s |

Call identifiers are truncated SHA-256 labels. No caller number, transcript text
or agent credential appears in this report.

**The symptom post-dates the endpointing fix.** Four calls were made between
08:17 and 08:24 today, after `endpointing` was restored to 300 ms and verified.
So the complaint is about the current configuration, and endpointing is already
at its intended value.

---

## 2. Telemetry schema — what exists and what does not

`latency_data` top level: `transcriber`, `llm`, `routing`, `synthesizer`, `rag`,
`interruption_stats`, `region`, `stream_id`, `time_to_first_audio`.

CRM side (`voice_call_executions`): `dispatched_at`, `webhook_received_at`,
`completed_at`, `duration_seconds` — **call-level only, nothing per turn.** The
CRM contributes nothing to turn-level diagnosis.

| Requested measurement | Status | Field / note |
|---|---|---|
| End of user speech / endpoint detection | **MISSING** | no absolute timestamp anywhere in the API |
| Final transcript availability | **PARTIAL** | `transcriber.turns[].turn_latency[].audio_to_text_latency` — a per-segment duration, not a transcript-ready moment |
| Routing start | **MISSING** | not recorded |
| Routing completion | AVAILABLE | `routing.turns[].latency_ms` (duration only) |
| RAG start | **MISSING** | not recorded |
| RAG completion | AVAILABLE | `rag.turns[].query_time` (duration only) |
| RAG node name per query | **MISSING** | `rag.turns[]` carries `turn` only; the node must be inferred by position against `node_flow` |
| LLM request start | **MISSING** | not recorded |
| LLM first token | AVAILABLE | `llm.turns[].time_to_first_token`, relative to an unstated origin |
| TTS start | **MISSING** | not recorded |
| TTS first audio | AVAILABLE | `synthesizer.turns[].time_to_first_token`, relative to an unstated origin |
| First audio delivered to caller | **MISSING per turn** | `time_to_first_audio` is one call-level value (connect time) |
| Errors / retries / timeouts | AVAILABLE, all empty | `error_message: None`, `retry_count: 0`, `workflow_retries: None`, `processing_status: None` |
| Per-utterance transcript timestamps | **MISSING** | the transcript is plain text, 2,262 chars, no clock |
| `post_processing_phases` | **EMPTY** | present in the schema, unpopulated |

**Semantics caveat on the one ASR field.** `audio_to_text_latency` is undocumented.
Its median is 48 ms, which is far too small to include an endpointing wait of
300–500 ms, so it evidently measures per-segment transcription only and **does
not** represent "time from end of speech to final transcript". The requested
measurement is therefore effectively missing, not merely approximated.

---

## 3. Per-turn timing table — `call-7caec7ff74`

Durations in ms. `bound` = the sum assuming **zero overlap**; it is an upper
bound, not a measured end-to-end delay (see §4). `AIspeaks` is
`synthesizer.time_to_last_token` — how long the agent's audio ran.

| turn | ASR final | routing | RAG | LLM ttft | TTS ttft | **bound** | AIspeaks | node(s) |
|---|---|---|---|---|---|---|---|---|
| 1 | 54 | 597 | — | 308 | 7 | **966** | 1,978 | `greet_and_confirm` |
| 2 | 1,441 | 638 | — | 481 | 185 | **2,745** | 1,726 | `progress_check` |
| 3 | 848 | 1,208 | — | 325 | 154 | **2,535** | **17,683** | `conversation_router` → `answer_program_context` |
| 4 | 63 | 716 | — | — | — | 779 | — | `answer_program_context` |
| 5 | 64 | 760 | — | 282 | — | 1,106 | — | `conversation_router` → `answer_program_context` |
| 6 | 36 | — | — | 322 | — | 358 | — | — |
| 7 | 38 | — | — | 662 | — | 700 | — | — |
| 8 | 41 | — | — | 339 | — | 380 | — | — |

This call performed **no retrieval at all** (`rag: null`) — it routed to
`answer_program_context`, the preloaded-context node. Its delays cannot be RAG.

The single worst turn observed under the current configuration, from
`call-50590dedd6`:

| turn | ASR final | routing | RAG | LLM ttft | TTS ttft | **bound** | AIspeaks | node(s) |
|---|---|---|---|---|---|---|---|---|
| 4 | 53 | 993 | **4,449** | 861 | 307 | **6,662** | 2,309 | `conversation_router` → `answer_program_identity` |

**Data caveats.** Turns 4, 6, 7 and 8 have no TTS entry and turns 6–8 no routing
entry, so those rows are incomplete rather than fast. Turn numbering has gaps
across calls. Rows where `routing.latency_ms` is 0 are the free
`answer_node → conversation_router` hop, not a measurement.

---

## 4. Sequential vs overlapping — why nothing was added up

Every value is a duration relative to an origin the API does not state. With no
start timestamps, **overlap cannot be measured**. Three consequences:

- A sum is an upper bound assuming full serialisation. The real figure is lower
  by however much runs concurrently.
- The pipeline is plausibly partly concurrent — TTS can begin on the first LLM
  tokens rather than after the last, and a TTS first-token of 7 ms on turn 1 is
  only explicable as streaming overlap.
- Therefore the `bound` column is the honest ceiling, and the true end-to-end
  delay is **unmeasured**, not estimated.

**Ground-truth attempt, failed.** Three call recordings are on disk
(`L/R`, `L2/R2`, `L3/R3`; the last two from 2026-10-07, when endpointing was
already 300). Per-channel speech-run analysis gives:

| recording | channel L speech | channel R speech | duration |
|---|---|---|---|
| L/R | 125.0 s | 90.6 s | 150.2 s |
| L2/R2 | 44.8 s | 27.6 s | 47.2 s |
| L3/R3 | 44.9 s | 25.0 s | 48.4 s |

The two channels sum to **143 %, 153 % and 145 %** of call duration. The
channels are not cleanly separated — there is cross-talk — so speech cannot be
attributed to a speaker, every caller→agent transition is flagged as
overlapping, and **zero clean transitions** survive. No usable gap measurement
could be extracted.

This also means any earlier estimate of "unattributed post-speech silence"
derived from these recordings should be treated as unreliable.

---

## 5. Component aggregates

Current configuration (endpointing 300): 4 calls, 229 s of conversation.
Prior configuration (≤500): 16 calls, 1,133 s.

| Component | endpointing ≤500 | endpointing 300 (now) |
|---|---|---|
| ASR final segment | n=75, p50 **49**, p95 882, max 2,032 | n=18, p50 **51**, p95 848, max 1,441 |
| ASR all segments | n=233, p50 42, p95 225, max 2,032 | n=58, p50 48, p95 **64**, max 1,441 |
| **Routing** | n=74, p50 **582**, p95 820, max 1,890 | n=15, p50 **520**, p95 716, max 760 |
| RAG | n=11, p50 3,786, p95 4,687 | **n=1**, raw 4,449 |
| LLM first token | n=47, p50 338, p95 579, max 757 | n=13, p50 339, p95 662, max 861 |
| TTS first audio | n=49, p50 166, p95 416, max 745 | n=7, p50 185, p95 434 |
| **TTS last token (speech length)** | n=49, p50 1,937, p95 9,074, max 9,723 | n=7, p50 1,978, p95 **17,683** |

p50/p95 are reported only where n ≥ 5. The post-change RAG sample (n=1) and TTS
samples (n=7) are too small for distribution claims and are shown raw.

**The endpointing change produced no measurable improvement in the recorded ASR
metric** — p50 moved 49 → 51 ms. This is expected given §2: the metric does not
appear to include the endpointing wait, so a 200 ms saving there would be
invisible to this telemetry. It is **not** evidence the change had no effect; it
is evidence the instrument cannot see it.

### Agent speech volume

| | calls | agent speaking | user speaking | agent interrupted user | longest monologue |
|---|---|---|---|---|---|
| pre | 14 | 128 s | 166 s | **0** | p50 5,275 ms, max 9,533 ms |
| post | 4 | 57 s | 35 s | **0** | raw: **20,795**, **17,532**, 2,599, 762 ms |

Post-change the agent spoke **57 s against the user's 35 s**, with two monologues
of 17.5 s and 20.8 s. The agent has never cut a caller off in either era, so the
endpointing reduction has caused no premature turn endings in 18 calls.

---

## 6. Fast vs slow RAG

12 retrieval events across the corpus: 4 fast (<1,000 ms), 8 slow (≥1,000 ms),
nothing in between — the bimodality holds.

| band | nodes involved |
|---|---|
| slow | `answer_program_context` ×3, `answer_program_identity` ×3, `answer_escalation_triggers` ×1, `answer_questions_answers` ×1 |
| fast | `answer_program_identity` ×2, `answer_questions_answers` ×1, `answer_pricing_cohorts` ×1 |

**`answer_program_identity` and `answer_questions_answers` appear in both
bands.** That rules out "those nodes are simply slow" and is consistent with the
per-node warm-up hypothesis from the earlier report — the same node is fast when
recently queried and slow otherwise.

**No recorded event distinguishes the slow queries.** `error_message`,
`workflow_retries`, `retry_history` and `processing_status` are empty on every
call, and `retry_count` is 0. No timeout, retry or initialization event is
exposed. Node attribution is positional against `node_flow` and therefore
approximate.

---

## 7. Findings, evidence and confidence

| # | Finding | Evidence | Confidence |
|---|---|---|---|
| F1 | The requested end-to-end delay is unmeasurable with existing data | 8 of 13 requested measurements missing; no absolute timestamps; recordings have cross-talk | **Certain** |
| F2 | Routing is the largest measured component of the pre-speech path | p50 520–582 ms over n=89; exceeds LLM ttft (339) + TTS ttft (185) combined; ~1.0–1.2 s on router-traversing turns | **High** |
| F3 | Transcript finalization is not the median bottleneck | p50 48–51 ms over n=93 | **High** |
| F4 | RAG cannot explain "almost every question" | 1 retrieval across 4 current-config calls; most turns route to the preloaded-context node | **High** |
| F5 | Cold retrieval is the worst single spike when it happens | 4,449 ms observed; bimodal 170–199 vs 3,742–4,687 | **High** |
| F6 | Cold retrieval is per-node, not per-call or idle-driven | nodes in both bands; no idle correlation (earlier report) | **Medium-high** |
| F7 | Agent utterance length dominates everything measured | monologues to 20.8 s; agent speech 57 s vs user 35 s | **High** on the numbers, **Medium** on it being what the user perceives |
| F8 | The endpointing fix caused no premature turn endings | `agent_interrupted_user_count` = 0 across 18 calls, 1,362 s | **Medium** — small, internal sample; the counter may not detect early finalization |
| F9 | A per-turn delay of ~1–2.7 s is the ceiling on normal turns | `bound` column, 4 current-config calls | **Medium** — an upper bound, and TTS/routing rows are incomplete on several turns |
| F10 | An interval may exist that nothing records | measured ceiling (~1–2.7 s) is below the reported subjective delay | **Low** — the subjective figure is not rigorously established |

---

## 8. The largest proven source of delay

**Proven:** routing, at p50 520 ms and up to 1.2 s per turn, is the largest
measured contributor to the time before the agent starts speaking, on turns
without retrieval — which is now most turns. When retrieval does run cold it
dwarfs everything at ~4.4 s, but it is rare under the current routing.

**Hypothesis, not proven:** what the user experiences as "too long to respond"
is dominated not by the pre-speech path but by **the agent talking for 17–21 s**,
which makes the conversation feel unresponsive regardless of how quickly the
first syllable arrives. The pre-speech ceiling of ~1–2.7 s is not obviously
"too long"; a 20.8 s monologue plainly is.

These two are separable by one measurement, which does not yet exist.

---

## 9. Minimum additional instrumentation required

The decisive missing quantity is a single number per turn: **wall-clock from the
caller's last speech sample to the first agent audio sample.** Bolna does not
expose it and the existing recordings cannot yield it.

Minimum viable options, cheapest first:

1. **One controlled call recorded with verified channel separation.** Capture
   two genuinely separate channels and validate separation before analysing —
   each channel's speech density must be well under 50 % and the two must sum to
   roughly 100 %, not 145 %. The existing `audio_gaps.py` then produces a
   per-turn measured gap directly. This alone settles F9 vs F7.
2. **Scripted turn content.** Fixed questions with deliberate 1 s mid-sentence
   pauses, so early finalization (F8) and the response gap are both observable
   in the same recording.
3. **Correlate that call's telemetry against the measured gaps** — the
   difference between the measured gap and the `bound` for the same turn is the
   unaccounted interval of F10, quantified for the first time.
4. **Only if 1–3 leave it unresolved:** ask Bolna for absolute per-event
   timestamps, or for `post_processing_phases` to be populated. Out of our
   control, so not a first step.

---

## 10. The single best next diagnostic action

**Place one controlled call, recorded as two cleanly separated channels, with a
scripted set of questions and deliberate mid-sentence pauses — then verify
channel separation before analysing.**

It is one call. It produces the only measurement currently missing, it
simultaneously tests the premature-turn-ending risk from the endpointing change,
and it discriminates between the two live explanations: a ~1–2.7 s pre-speech
path (fix routing) versus a 17–21 s monologue (cap answer length). Every other
avenue reuses data already shown to be insufficient.

---

## 11. Confirmation

No production change and no call were made during this audit. Only
`GET /v2/agent/{id}/executions` was issued, plus reads of repository files and
of recordings already on disk. No Bolna write of any kind, no CRM code or
configuration touched, no deploy, no commit. No credential, phone number or
caller detail appears in this report.

Analysis scripts are scratchpad-only: `turn_audit.py`, `turn_audit2.py`,
`audio_gaps.py`.
