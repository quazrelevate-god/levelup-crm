# 31 — The leads who said they would come back to you

A lead who answers "let me ask my parents" is neither interested nor lost. The
CRM parks them in a stage the workspace nominates, rings them again a few
hours later, and — if the day is running out and they still have not said yes
— rings them once more before calling hours close.

Three mechanisms, none of which invent a stage or a taxonomy.

## 1 · Where the decision comes from

Not from reading the summary. The agent's closing question ("shall we book
the counselling tomorrow?") is answered by a **disposition**, which returns a
value, not prose. That value is written to a workspace field by the existing
extraction mapping (docs/28), and a workflow (docs/18) branches on the field:

| The lead said | Field value | Where they go |
|---|---|---|
| a time, and agreed | `booked` | the Interested stage |
| they will confirm later | `will_confirm` | the waiting stage, plus a call in 3 hours |
| no | `refused` | the Lost stage |
| nothing — the call ended first | `not_asked` | nowhere; left where they are |

Reading the free-text summary instead would mean guessing over a model's
prose, and being wrong sends somebody to Lost who never refused anything.

## 2 · The call three hours later

A **Wait** block followed by an **AI call** block, in an ordinary workflow.
Waits are persisted (`resume_at` on the run), so a worker restart does not
drop them, and the AI call is queued like any other — it obeys calling hours,
the wallet gate and the concurrency limit.

The call carries `crm_call_purpose: followup` and `crm_last_call_summary`, so
the agent opens where the last conversation stopped rather than introducing
itself again.

## 3 · The pass before the day ends

`voice_confirm_sweep` in the workspace's settings:

```json
{"enabled": true, "stage_id": "<stage>", "minutes_before_end": 120}
```

Two hours (by default) before the deployment's calling hours close, counted in
the **workspace's** timezone, every lead still sitting in that stage is queued
once more.

- **Once per lead per local day.** The worker ticks every minute and the window
  is hours wide, so the guard is "no `SWEEP` row for this lead since local
  midnight". A marker on the workspace would make a lead added at five o'clock
  wait until tomorrow.
- **A lead already waiting for any call is skipped** — it is about to be rung
  anyway.
- **No calling hours configured, no pass.** There is no end to count back from,
  and guessing one would ring somebody at an hour nobody agreed to.

| Endpoint | What it does |
|---|---|
| `GET /settings/voice-confirm-sweep` | the setting, plus how many leads sit in that stage |
| `PUT /settings/voice-confirm-sweep` | switch it on, choose the stage and the offset |

Both need workspace admin. The stage is checked against this workspace: an id
from elsewhere would leave the pass queueing nothing, which looks exactly like
a quiet evening.

## What is not built

- **No cap on deferrals.** A lead who says "not yet" every day is rung every
  day. The intended rule is three, and it needs a counter the sweep can read.
- **Nothing reads the booked time.** `booked` moves the lead; the time itself
  is in the disposition's text and nothing puts it in a calendar.
- **No one-week ceiling in the CRM.** The agent is told to refuse a date more
  than a week out; the CRM does not check what came back.
