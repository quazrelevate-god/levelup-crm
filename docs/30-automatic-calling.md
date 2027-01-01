# 30 — Calling new leads automatically, and ringing back the ones who missed

Two automations, one switch, in the lead list's toolbar, beside **AI call**. Off until somebody turns
them on: nothing in this CRM dials a person on its own until a person decides
it may.

## The switch

**Call new leads automatically.** Every minute the worker queues each lead
sitting in the workspace's **initial** stage that has never had an AI call
scheduled, and `place_due_calls` (docs/23) dials them at the account's
concurrency limit. A lead that arrives by import, by Tally form or by hand is
called within the minute, with nobody pressing anything.

Keyed on `StageKind.INITIAL`, never on a label: "New" is this customer's word
and another's is "Fresh" or "Enquiry". A workspace with no initial stage gets
nothing, which is what an absent stage should mean.

### Queued once, not once a minute

A lead qualifies only if it has **no `voice_scheduled_calls` row at all** — in
any state, from any source. That is what makes the pass idempotent. A lead
stays in the initial stage until a call moves it, so without the guard the
worker would add a fresh row on every pass and flood the calling account in an
hour.

It is also why:

- a lead with no phone, or one the never-AI-call rule covers, is queued once,
  refused once by `VoiceCallService.trigger` with the reason on its timeline,
  and never looked at again;
- a lead already waiting for a callback keeps that call;
- a lead that was called before and has somehow returned to the initial stage
  is not called a second time. Queuing is deliberately once-only; the bulk
  button (docs/23) is there for anything a person wants to call again.

### Nothing is placed by the switch

Turning it on writes `PENDING` rows and returns. Ten concurrent calls is the
account's limit, and `place_due_calls` applies it to everything due alike —
so switching this on with 2,000 leads in New cannot flood Bolna, and the
request does not hang while it tries.

## Ringing back a missed call

**Only a failed call earns a retry** — busy, no answer, switched off, the
statuses in `TERMINAL_FAILURE_STATUSES`. A call that connected and went
nowhere was *answered*, and dialling that person again a quarter of an hour
later is harassment, not follow-up. The line is evidence of a conversation,
not the status string, which is the same line `_outcome_target` draws for the
stage move.

`max_attempts` (1 by default, 5 at most) counts the retries already booked for
that lead **in the last day**, cancelled ones included — the attempt was made.
A number nobody picks up is dropped after a try or two today and is a fresh
lead again tomorrow if somebody queues it.

Outside calling hours the retry lands when hours open, like every other
scheduled call: `ScheduledCallService.schedule` clamps them all.

## Where it lives

| | |
|---|---|
| `GET/PUT /settings/voice-auto-call` | the switch, the retry, and how many leads are waiting |
| `voice_auto_call`, `voice_retry_unanswered` | the two `workspace.settings` namespaces (`app/services/voice_settings.py`) |
| `enqueue_auto_calls` | the pass that queues (`app/services/scheduled_call_runner.py`) |
| `VoiceCallService._retry_unanswered` | the retry, booked as the call is logged |
| `source` | `AUTO` and `RETRY` join CALLBACK, WORKFLOW, MANUAL and BULK |

Both endpoints need workspace admin. The toolbar switch is hidden from
everybody else rather than shown and refused.

## What is not built

- No per-rule targeting: it is the initial stage or nothing. A workspace that
  wants "only leads from this source" should use a workflow.
- No pause window beyond the workspace's calling hours.
- The retry reuses the same agent and the same prompt as the first call. It
  does not know it is a second attempt, and does not say so.
