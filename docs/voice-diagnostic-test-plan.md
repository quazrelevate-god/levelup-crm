# Controlled diagnostic: pre-speech latency vs answer duration

**Date:** 2026-10-10 · **Agent:** LevelUp Learning KB Test
**Status:** test plan prepared. **No call placed.** No write, no config change.

---

## 0. The feasibility finding that changes the plan

**Bolna recordings *are* genuinely channel-separated, and the measurement the
previous audit called impossible has now been made from an existing recording.**

The earlier audit reported audio-based timing as unavailable because the two
channels appeared to sum to ~145 % of call duration. **That conclusion was
wrong, and the fault was mine, not the recording's** — my envelope detector used
a noise-floor-relative threshold that over-triggered on 8 kHz / 32 kbps
telephony audio, counting comfort noise and codec artifacts as speech.

Corrected measurement on the most recent call (107 s):

| Test | Result | Reading |
|---|---|---|
| Container | MPEG audio, stereo, 32 kbps, 8 kHz | two channels encoded |
| Byte-identical channels | No | not duplicated mono |
| **Pearson correlation L↔R** | **0.0010** | **statistically independent** |
| Frames with both channels active | **3.1 %** | negligible cross-talk |
| Frames silent | 58.7 % | plausible for conversation |
| Channel totals vs telemetry | agent 30.6 s vs 29.3 s reported · caller 17.0 s vs 16.5 s | **agreement within 1.4 s and 0.5 s** |

Channel identity is therefore established by evidence, not assumption:
**R = agent, L = caller.**

**Retrieval mechanics** (needed for any future capture): each execution carries
`telephony_data.recording_url`. It is a **pre-signed S3 link and must be fetched
with NO `Authorization` header** — sending the Bearer token returns
`HTTP 400 InvalidArgument: Only one auth mechanism allowed`. Decode with ffmpeg
(present on this machine) before analysis.

Consequence: **the scripted call is no longer required to answer the primary
question.** It remains worth running for what the organic call did not test — a
deliberate mid-sentence pause.

---

## 1. Per-turn timing table — measured, not inferred

Source: existing recording of the most recent call, `call-7caec7ff74`, 107 s,
under the current configuration (endpointing 300 ms).

Delay is measured from the **last** caller fragment before the agent replies — a
question arrives in several energy runs, and the delay only begins when the
caller actually stops. Answers are coalesced across pauses up to 1200 ms.

| turn | question ends (s) | **response-start delay** | **answer duration** | question fragments |
|---|---|---|---|---|
| 1 | 9.06 | **0.76 s** | **11.82 s** | 2 |
| 2 | 29.87 | **0.81 s** | **18.63 s** | 3 |
| 3 | 54.24 | 1.65 s | 5.47 s | 2 |
| 4 | 60.79 | **4.69 s** | 1.45 s | 4 |
| 5 | 68.93 | 1.44 s | 1.81 s | 1 |
| 6 | 74.71 | 0.59 s | 0.40 s | 1 |
| 7 | 74.71 | 2.32 s | 0.18 s | 1 |
| 8 | 81.19 | 1.46 s | 1.09 s | 1 |
| 9 | 84.39 | 1.06 s | 2.95 s | 1 |
| 10 | 91.68 | 2.77 s | 0.23 s | 2 |

| | n | median | min | max |
|---|---|---|---|---|
| **Response-start delay** | 10 | **1.45 s** | 0.59 s | 4.69 s |
| **Answer duration** | 10 | 1.63 s | 0.18 s | **18.63 s** |

| Share of the 107 s call | |
|---|---|
| Caller waiting to hear anything | **17.6 s** |
| Caller listening to answers | **44.0 s** |
| Ratio answer : waiting | **2.5 ×** |

**Corroboration.** The measured 18.63 s longest answer matches telemetry's
`longest_agent_monologue_ms` = 17.53 s within 1.1 s. The measured 1.45 s median
delay sits inside the telemetry's ~1.0–2.7 s no-overlap upper bound. Two
independent sources agree, which is why these figures are reported as measured
rather than estimated.

**This resolves the open question from the previous audit:** there is **no large
unaccounted interval**. The telemetry components explain the delay. Reconciling
the median turn — ASR 50 + routing 520 + LLM first-token 339 + TTS first-audio
185 = 1,094 ms against a measured 1,450 ms — leaves roughly 350 ms of
transport and buffering, not seconds.

**Caveats.** n=10 turns from one call. Turn 4's 4.69 s is the single outlier and
its question arrived in 4 fragments, so the caller may have been speaking across
the agent's previous utterance; it should not be over-interpreted. Turns 6 and 7
share a question-end timestamp — two agent utterances after one question.
Answer-duration figures depend on the coalescing window: at 350 ms the longest
answer reads 9.36 s, at 800 ms and above it reads 18.63 s. The *longest* answer
is robust; the *median* is parameter-sensitive.

---

## 2. Diagnosis A — slow starts are routing-dominated

Of the measured 1.45 s median response-start delay, the telemetry attributes:

| Component | Current config | Share of 1,094 ms accounted |
|---|---|---|
| **Routing** | **p50 520 ms** (n=15), up to 1,208 ms on router-traversing turns | **48 %** |
| LLM first token | p50 339 ms (n=13) | 31 % |
| TTS first audio | p50 185 ms (n=7) | 17 % |
| ASR final segment | p50 51 ms (n=18) | 5 % |
| RAG | 1 query in 4 calls, 4,449 ms when it ran | rare, but dominant when present |

**Routing is the largest single controllable component of a slow start** — on
its own larger than LLM first-token, and larger than LLM + TTS + ASR on
router-traversing turns.

Supporting detail from the corpus (n=89 routing inferences): the
`answer_node → conversation_router` hop costs **0 ms with no input tokens** — it
is free, so there is no double-inference to eliminate. The billed hop carries
1,682–2,083 input tokens of which 1,536–1,920 are **cached**, and grows
569 → 655 ms as conversation history accumulates. Output is only 35–44 tokens.

**Confidence: high** on the attribution; **low** that a small config change
fixes it. Caching is already effective and the output is tiny, so the cost is
largely model inference time. That bounds the available win.

---

## 3. Diagnosis B — long answers dominate the experience

| Evidence | Value |
|---|---|
| Longest single answer, measured | **18.63 s** |
| Longest monologue, telemetry | 17.53 s · 20.80 s on a sibling call |
| Two longest answers combined | 30.4 s of the 44.0 s total answer time |
| Agent speech vs caller speech (this call) | 29.3 s vs 16.5 s — **1.8 ×** |
| Agent vs caller across all 4 current-config calls | 57 s vs 35 s — **1.6 ×** |
| `max_tokens` in the live config | **250** — permits far longer than observed |

The caller spends **2.5 × longer listening to answers than waiting for them**. An
18.6 s answer is roughly seven times the worst response-start delay in the same
call. If the complaint is that the agent "takes too long", this is the term that
matches its magnitude; a 1.45 s median start does not.

**Confidence: high** on the measurements. **Medium** that this is what the user
is reporting — it is an inference about perception, and the symptom was phrased
as delay *after speaking*. Both effects are real; this one is ~10 × larger.

---

## 4. Smallest recommended change for each — neither applied

### A. For slow starts — measure before changing

No config change is recommended yet. The honest position: routing is 520 ms of
inference on a small output with caching already working, so the smallest
*evidenced* intervention is not yet identified.

The cheapest next step is **comparative measurement, not a change**: the
recording-based method in §1 now works, so any future change can be A/B'd
against a measured baseline of median 1.45 s. Candidates worth testing in that
order — shorten router condition strings to cut uncached prefill; cap
`routing_max_tokens`; bound conversation history — each singly.

*Rollback consideration:* all three live inside `llm_config`, reachable only by
full-document PUT; the byte-exact baseline procedure in
`endpointing-restore-dry-run-2026-10-10.md` §7 applies unchanged.

### B. For long answers — one field, one line

**Append an explicit brevity constraint to `agent_information`** (single field,
7,369 chars, one PUT, byte-reversible) — for example a two-sentence cap with an
offer to expand on request.

*Why this and not `max_tokens`:* lowering `max_tokens` from 250 truncates
mid-sentence, which is a worse failure than a long answer. An instruction
shortens answers while keeping them complete.

*Why `agent_information` and not the nine node prompts:* one field instead of
nine, one diff to review, one field to restore.

*Evidence:* 18.63 s measured and 20.80 s reported answers; 30.4 s of 44.0 s
concentrated in two utterances; `max_tokens` 250 is not the binding constraint,
so the length is coming from instruction, not from a cap.

*Rollback:* restore the 7,369-char original from the saved baseline; verify the
re-read diffs to zero paths outside `agent_information`.

*Risk:* a shorter answer can omit a fee, deadline or eligibility detail. Any
such change needs the accuracy gate — fee, deadline and eligibility answers must
be re-checked for all five courses before and after.

**Recommended order: B first.** It is ~10 × the magnitude, one field, and
reversible.

---

## 5. Ready-to-run test plan

Prepared only. Nothing will be initiated without explicit confirmation.

**Script**
1. "What courses does LevelUp Learning offer?"
2. "Tell me about the Video Editing Academy." — **deliberate ~1 s pause
   mid-sentence**, then continue. This is the premature-truncation test.
3. "What is the fee for Breakthrough Filmmaking, and how does the payment
   process work?" — multi-document retrieval, likely a cold RAG turn.
4. A short follow-up about the answer just given.

**Capture, after the call ends**
1. `GET /v2/agent/{id}/executions`, take the newest execution.
2. Fetch `telephony_data.recording_url` **with no Authorization header**.
3. Decode to stereo PCM with ffmpeg.

**Validate recording quality before computing any timing** — the gate that was
missing last time:
- channel count = 2;
- Pearson correlation < 0.3 (expect ~0.001);
- both-channels-active frames < 25 % (expect ~3 %);
- per-channel totals within ~2 s of telemetry `agent_speaking_ms` /
  `user_speaking_ms`;
- channel identity assigned by that comparison, never assumed.

**If any gate fails, report audio timing as unavailable. Do not estimate it.**

**Then report per turn:** end of caller speech, response-start delay, answer
duration, answer transcript length, plus the telemetry components (ASR final,
routing, RAG with inferred node, LLM first token, TTS first audio) and the
no-overlap bound — flagging which of the requested measurements remain
structurally missing (routing/RAG/LLM/TTS start times; per-turn audio delivery).

**What the scripted call adds** beyond §1: the mid-sentence pause test, a
deliberate cold-RAG turn, and known question content so answer length can be
judged against what was asked.

---

## 6. Confirmation needed before any call

Two things, please:

1. **The destination.** Recent history shows five different numbers; I will not
   choose. Name the one to dial.
2. **That you are ready to answer and follow the four-question script**,
   including the deliberate mid-sentence pause on question 2.

No call will be placed until both are given.

---

## 7. Compliance

No production configuration change, no Bolna write, no deploy, no code change,
no commit. Requests issued: `GET /v2/agent/{id}/executions` and one unauthenticated
GET of a pre-signed recording URL. Reads of repository files and of recordings
already on disk.

One disclosure: an early inspection step printed a `telephony_data` block to the
terminal, which included the call's two phone numbers. No number appears in this
report, and subsequent probes masked or omitted them.

Scratchpad artifacts: `recording_probe.py`, `mp3_mode.py`, `turn_gaps.py`,
`turn_gaps2.py`, `probe_recording.mp3`, `probe_stereo.wav`.
