# Dry run — restore `endpointing` 500 → 300 ms

**Agent:** `c6f87fbb-4ee0-4ee8-8b3d-0145da1ce521` · "LevelUp Learning KB Test"
**Prepared:** 2026-10-10, baseline GET at `08:05:01Z`
**Status:** prepared, **nothing sent.** GET only. No PUT/PATCH/POST/DELETE.
**Basis:** finding V9 of [`rag-latency-dry-run-2026-10-10.md`](rag-latency-dry-run-2026-10-10.md)

---

## 1. Verified live state

| Check | Result |
|---|---|
| Agent id matches the report | `c6f87fbb-…` ✓ |
| Agent name | LevelUp Learning KB Test |
| `tasks` count | 1 |
| Transcriber | Deepgram `nova-3` |
| **`endpointing`** | **500** — the regressed value |
| `buffer_size` | 20 — already correct, must not change |
| `speed` | 1.0 — already correct, must not change |
| `updated_at` | `2026-10-09T15:14:58.067410` |
| Nodes / retrieval nodes | 17 / 8 |

The live document is exactly as finding V9 describes. Nothing has moved since
that investigation.

---

## 2. The diff

Single field, proved by recursive leaf-diff of the candidate against the live
response (volatile server fields excluded):

```
paths differing between live and candidate: 1
  .tasks[0].tools_config.transcriber.endpointing

  BEFORE  500
  AFTER   300
```

Asserted untouched, compared field-for-field rather than by inspection:

| Section | Result |
|---|---|
| All 17 nodes (count and content) | identical |
| Every `rag_config` (8 retrieval nodes) | identical |
| `agent_information` (7369 chars) | identical |
| `routing_instructions` | identical |
| Welcome message | identical |
| Synthesizer, whole section (`buffer_size`, `speed`, voice, volume) | identical |
| Transcriber, every field except `endpointing` | identical |
| `webhook_url` | identical |
| `task_config` | identical |

---

## 3. Can one field be updated alone?

**No. A full `agent_config` payload is required.**

- `PATCH /v2/agent/{id}` **silently ignores nested `tasks` changes** — established
  earlier in this project when a nested edit returned success and changed
  nothing. `endpointing` lives at `tasks[0].tools_config.transcriber`, i.e.
  inside the ignored subtree. *Not re-tested today: confirming it would require
  a write.*
- `PUT /v2/agent/{id}` with the full document is the route used successfully for
  every prior edit to this agent.

Payload prepared in that proven shape — `ep_body.json`, 57,226 bytes:

```
{ "agent_config": { …the full candidate document, 18 keys… },
  "agent_prompts": <carried through verbatim from the GET> }
```

Server-owned keys omitted from `agent_config`, as in every prior successful
edit: `id`, `created_at`, `updated_at`, `created_by`, `agent_status`,
`creation_source`, `parent_agent_id`, `source_agent_id`, `restricted`,
`ingest_lookup_key`, `agent_prompts`.

### Concurrency — a real residual risk

**The API offers no conditional-request mechanism.** The GET returned no
`ETag`, no `Last-Modified`, and the agent document carries no
`agent_version_id`. There is no `If-Match` to make the write conditional, so a
full-document PUT is **last-writer-wins**.

This is not theoretical: `endpointing` itself changed from 300 to 500 on
2026-10-09, after this project's last write on 2026-10-07 — so something or
someone else edits this agent.

Best available mitigation, since the API supports nothing stronger:

1. Re-GET immediately before the PUT.
2. Abort unless `updated_at` is still `2026-10-09T15:14:58.067410`.
3. Abort unless the re-GET differs from the saved baseline in zero paths.
4. Only then send, narrowing the race to the seconds between check and write.

If `updated_at` has moved, the correct action is to stop and re-prepare against
the new document — never to send this payload, which would silently revert
whatever changed.

---

## 4. Expected benefit

`endpointing` is the silence Deepgram waits for before finalizing a user
utterance. Lowering it 500 → 300 removes **up to 200 ms from the finalization
wait on every user turn** — the most frequently paid latency in the system, at
roughly 5–9 turns per call.

For scale, against the measured warm-turn budget of ~1.3 s to first audio, 200 ms
is ~15 %. Unlike the cold-RAG cost, which is paid 1–3 times per call, this is
paid on every turn.

**Honest bound:** the saving is up to 200 ms of *finalization wait*, not
guaranteed to be 200 ms end-to-end. Observed final-segment transcriber latencies
(1224 ms, 1468 ms) exceed `endpointing` alone, so other transcriber work also
contributes and is unaffected by this change.

No other behaviour changes. Retrieval, routing, prompts, nodes and the webhook
are untouched.

---

## 5. Risks

**R1 — Premature turn endings (the headline risk).** A shorter silence
threshold can finalize a caller's utterance during a mid-sentence pause, so the
agent answers a half-question or talks over the caller.

*Evidence, from 18 executions spanning both settings:*

| Setting | Calls | Talk time | `agent_interrupted_user_count` |
|---|---|---|---|
| **300 ms** (2026-10-07 → 10-09 15:09) | 13 | 830 s | **0** |
| 500 ms (2026-10-09 15:15 → 10-10) | 5 | 479 s | **0** |

The agent never cut a caller off in either era, including ~14 minutes of talk
time at the proposed value. On available evidence the risk did not materialize.

*Three caveats, because this evidence is weaker than it looks:*
- n=13 calls / 830 s is small, and these are internal test calls. Real callers
  hesitate differently, and accent, background noise and thinking pauses all
  push toward earlier false finalization.
- `agent_interrupted_user_count` is Bolna's own undocumented metric. The failure
  mode of concern — the transcriber finalizing early and the turn simply ending
  — would surface as a **truncated user transcript**, which this counter may not
  register as an interruption at all.
- `user_interrupted_agent_count` is proportionally *higher* at 500 ms
  (1.46/100 s) than at 300 ms (1.20/100 s), which tracks longer agent monologues
  rather than endpointing. It is not evidence for either direction.

**R2 — Concurrent overwrite.** §3. A full-document PUT with no `If-Match`, on an
agent with a demonstrated outside editor.

**R3 — Payload-shape risk.** The PUT replaces the whole document. A malformed or
truncated payload could damage nodes or retrieval configuration. Mitigated by
the field-for-field assertions in §2 and by the verbatim byte-level baseline in
§7 — the same procedure that reverted the `ack_pricing` and KB-source pilots
byte-identically.

**R4 — This does not address the cold-RAG 3.7 s.** It is a separate, smaller,
per-turn win. Expectations should be set accordingly.

---

## 6. Validation steps after a write

1. **Immediate** — re-GET and diff against the saved baseline. The only
   differing paths must be `endpointing` plus the volatile server fields
   (`updated_at`, `agent_status`). Anything else means roll back at once.
2. **Structural** — assert 17 nodes, 8 `rag_config` blocks, 12 router edges,
   `agent_information` at 7369 chars, `buffer_size` 20, `speed` 1.0.
3. **One live call** — the usual controlled single call, listening specifically
   for the agent cutting in during a deliberate mid-sentence pause.
4. **Telemetry** — pull that execution and compare against the table in §5:
   `agent_interrupted_user_count` must stay 0, and the final-segment
   `audio_to_text_latency` values should trend down.
5. **Transcript check** — read the transcript for utterances truncated
   mid-sentence. This is the metric that actually detects R1, and it is a manual
   read because no counter exposes it.
6. **Decision** — if any utterance was clipped, roll back and leave endpointing
   at 500; the 200 ms is not worth a clipped question.

---

## 7. Rollback

**Nothing has changed, so no rollback is currently required.**

The verbatim GET body is preserved byte-for-byte at
`ep_pre_raw_20261010T080501Z.json` (55,562 bytes) — the raw response, not a
re-serialized copy.

To roll back after a write:

1. `PUT /v2/agent/{id}` with `{"agent_config": <baseline minus the 11
   server-owned keys>, "agent_prompts": <baseline agent_prompts>}`.
2. Re-GET and diff against the baseline — expect zero differing paths outside
   the volatile server fields.
3. Confirm `endpointing` reads 500 again.

This is the procedure already used twice on this agent to revert a pilot to a
byte-identical state.

---

## 8. Artifacts

Scratchpad only — no repository source file and no live configuration was
touched:

| File | Role |
|---|---|
| `endpointing_restore.py` | the dry run; GET only, has no `--write` implementation |
| `ep_pre_raw_20261010T080501Z.json` | verbatim baseline for rollback (55,562 bytes) |
| `ep_candidate.json` | the full candidate document |
| `ep_body.json` | the prepared PUT payload (57,226 bytes) |

Repository: this document only.

---

## 9. Applied — 2026-10-10 08:11:40Z

Approved and executed. All six pre-write checks passed: fresh GET was
**byte-identical** to the baseline (0 differing paths, raw bytes equal),
`updated_at` matched the approved token exactly, and the candidate — rebuilt
from the fresh document — differed in exactly one path.

| | |
|---|---|
| `PUT /v2/agent/{id}` | **200** — `{"agent_id":"c6f87fbb-…","state":"updated"}` |
| Live `endpointing` after | **300** (confirmed by re-GET) |
| `updated_at` after | `2026-10-10T08:11:40.430096` |
| Unexpected differences vs baseline | **0** |
| Structural checks | 17 nodes · 8 `rag_config` · 12 router edges · `agent_information` 7369 chars · `buffer_size` 20 · `speed` 1.0 — all pass |

Artifacts: `ep_put_response_20261010T081136Z.json`,
`ep_post_raw_20261010T081136Z.json`, `ep_body_final.json`.

**Steps 11–12 (controlled test call) are not done.** The call needs a person on
the line speaking with deliberate mid-sentence pauses — that is the only way to
test for premature turn endings — and recent call history shows five different
destination numbers, so no destination was assumed. Awaiting a confirmed
destination and someone ready to answer.

Rollback is one command:

```bash
python -I endpointing_rollback.py . "D:/voiceagentcrm/.env" --write
```

It refuses to run if the live document has drifted beyond the `endpointing`
field, so it cannot silently discard someone else's later change.
