# Extraction review

**Status:** built. Gap G2 from
[`15-build-my-ai-agent-spec-audit.md`](15-build-my-ai-agent-spec-audit.md).

`app/models/voice_review.py` · `app/services/voice_review.py` ·
`app/routers/voice_review.py` · `app/schemas/voice_review.py` ·
`alembic .../0018_extraction_reviews` ·
`tests/test_voice_extraction_review.py` (48 tests) ·
`tests/isolation/test_cross_workspace_voice.py` ·
`web/src/features/voice/reviewApi.ts`, `ExtractionReviewCard.tsx`,
`ExtractionModeCard.tsx` · `web/src/routes/ExtractionReviewPage.tsx` ·
`web/e2e/extraction-review.spec.ts` (9 tests)

---

## 1. The conflict this resolves

The brief says: *"Never automatically overwrite original form data with AI
extractions."* This product does exactly that — `voice_extraction.py` writes a
mapped extraction straight into its lead field as soon as a call finishes,
provided it clears that mapping's confidence threshold.

Both are defensible. Auto-write is why the integration is worth having: a
hundred calls a day do not get hand-copied. Review is why a workspace whose
fields drive money would ever switch the integration on at all.

So neither is hardcoded. It is a workspace setting, like everything else about
a customer's business.

| Mode | A finished call |
|---|---|
| `auto_write` (default) | writes above-threshold values to fields; notes the rest on the timeline |
| `review` | writes nothing to a field; queues every mapped value for a person |

`auto_write` is the default because it is what every existing workspace already
does, and a new setting must not change behaviour for anyone who has not chosen
it.

## 2. Where the setting lives

`workspace.settings["voice_extraction_mode"]`, owned by
`services/voice_review.py` — the same pattern as `voice_outcome_stages` and
`voice_call_eligibility`. One module owns one namespace in the open JSONB bag,
so there is no migration for configuration and no enum naming a mode in the
database. The reader is deliberately tolerant: anything unrecognised, missing
or the wrong type reads as `auto_write`, because a workspace with a corrupted
settings bag must still be able to take calls. The *writer* is strict and
raises on an unknown mode.

## 3. What review mode does **not** change

The confidence threshold is the only gate review mode removes. Every hard
refusal still refuses, in both modes:

- the lead identity field is never written and never queued
- the configured call-summary disposition is never a field write
- a value that fails the field type's validation is refused
- an empty value never overwrites a stored one
- a disposition with no mapping is a timeline note, not a queue row
- a value identical to what the field already holds is not queued

The threshold is bypassed on purpose. In review mode a person decides, so a
0.10-confidence value is exactly the case worth showing them; silently
discarding it would make the queue less useful than the timeline it replaced.

`apply()` **fails closed**: if the mode says `review` but the queue
collaborators were not wired in, it writes nothing rather than falling back to
auto-write. A misconfiguration must not quietly overwrite a lead.

## 4. The row

`voice_extraction_reviews` holds **both** values:

| Column | Why |
|---|---|
| `extracted_value` | what the agent heard |
| `original_value` | what the field held **when the call ended** |
| `accepted_value` | what the reviewer actually agreed to, if they edited it |
| `confidence` | nullable — Bolna does not always report one |
| `status`, `decided_at`, `decided_by_id`, `rejection_reason` | the decision |

`original_value` is frozen at queue time, not read at display time. That is the
one subtle decision here. If the lead is edited while the row sits in the
queue, showing today's value would quietly redefine what the reviewer is
agreeing to — they would see "A → B" having already been told "C → B". Freezing
it also gives the server a way to detect exactly that: an accept whose stored
value no longer matches `original_value` comes back with `stale: true`, and the
UI says the accepted value replaced a newer one. The write still happens — the
reviewer's decision stands — but they are told, and the timeline has both
entries.

A decision is final. A decided row cannot be decided again (409
`already_decided`), because the second decision would be a lead edit wearing a
queue row's clothes. Undoing one is an ordinary changeset undo.

## 5. Permissions

Rows hold field values, so they are read through the projection service like
anything else (rule 3). This is cleaner than the notification case: every row
names its `target_field_key`, so the filter is exact — a row for a field the
reader lacks View on is dropped from the queue entirely, not redacted.

Accepting additionally requires `Edit` on that field. It is checked twice: by
name in the router (403 `field_not_editable`, so the reviewer gets a sentence
rather than a silent drop) and again by `FieldWriteFilter` on the write itself.
Viewing is not enough to accept — there is a test by that name. Rejecting needs
only `leads.add_or_update`, since it writes no field value.

Managing the **mode** needs `automations.manage_webhooks`, like the mappings it
governs. Working the **queue** does not: see §7.

## 6. The decision is a changeset

Accept and reject each open their own `SINGLE_EDIT` changeset — not the call's
`AUTOMATION` one. A person decided this, after the automation had already
declined to; attributing it to the robot would make the timeline lie, and would
bundle an undo of one reviewer's decision with the whole call's effects.

## 7. The queue is not in Settings

`/extraction-reviews`, in the workspace nav, not behind the Settings door.
Reaching the voice settings screens needs `automations.manage_webhooks`. The
person who should work this queue is whoever knows what the caller actually
said — often a telecaller, who holds no such grant. Putting the queue in
Settings would make it unreachable for exactly the person it exists for.

It sits last in that nav group because in `auto_write` mode — the default — it
is always empty.

## 8. How a reviewer finds out

The existing `EXTRACTION_MISMATCH` notification now fires on queued values as
well as unapplied ones, and its rendered sentence reports both counts
separately: *"3 extracted values are awaiting review, 1 value was not applied
automatically."* The two mean different things and a single number would hide
the actionable one. The bell's link carries `?call=`, so following it opens
that call's rows rather than the whole backlog.

The settings card shows the pending count beside the switch, because the real
question an admin has when changing the mode is not *which mode* but *is
anybody still holding a queue*. Switching back to `auto_write` leaves queued
rows alone — neither applied nor discarded — and the card says so.
