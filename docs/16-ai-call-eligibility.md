# AI call eligibility — consent and the calling window

**Status:** built. `app/services/voice_eligibility.py`,
`tests/test_voice_call_eligibility.py` (52 tests), Settings → Voice extraction.

Gap G3 from [`15-build-my-ai-agent-spec-audit.md`](15-build-my-ai-agent-spec-audit.md).

---

## 1. What it is

Two optional checks between an operator pressing **Initiate AI Call** and
Bolna dialling a real person:

- **Consent** — a workspace-nominated lead field must hold a truthy value.
- **Calling window** — "now", in the *workspace's* timezone, must fall inside
  configured hours on a configured weekday.

Both are workspace configuration. Neither is on by default.

---

## 2. Where it runs, and why there

In `POST /voice/calls`, after the lead is resolved and before `calls.trigger`:

```python
decision = await EligibilityService(scope.session, scope.workspace).check(lead)
if not decision.allowed:
    raise api_error(403, decision.code or "call_not_permitted", decision.message or "")
```

The endpoint, not the button. CLAUDE.md's known trap states the rule — a
disabled feature returns 403, it does not merely hide a menu item — and here
it has teeth: a telecaller holds `calling.log_calls` and can POST this route
directly, and what is on the other side of it is somebody's phone ringing.

The gate is also not something the gated party can lift. Configuring it needs
`automations.manage_webhooks`, which the default **Caller** template does not
grant, while `calling.log_calls`, which it does grant, is what permits placing
the call. A compliance boundary the bound party can switch off is not a
boundary. `test_a_caller_cannot_read_or_change_the_gate_but_is_bound_by_it`
pins exactly that arrangement.

---

## 3. Configuration

Stored in one namespace inside `workspace.settings`, the pattern
`voice_settings.py` established for `voice_outcome_stages`. No migration: that
column is already an open JSONB bag, and a per-customer column would be the
runtime DDL rule 7 forbids.

```json
{
  "voice_call_eligibility": {
    "consent_field_id": "0f9c…",
    "window": { "start": "09:00", "end": "20:00", "weekdays": [0, 1, 2, 3, 4] }
  }
}
```

`weekdays` is Monday-0, matching `date.weekday()`. Integers, not names, so no
language enters a stored value.

### Endpoints

| Method | Path | Notes |
|---|---|---|
| GET | `/voice/call-eligibility` | Nulls for both when unconfigured. Echoes `timezone`. |
| PUT | `/voice/call-eligibility` | Both parts optional; both null removes the gate. |
| DELETE | `/voice/call-eligibility` | Removes the gate, keeps every other setting. |

All three need `automations.manage_webhooks` — the capability that already
governs the voice surface. Adding a new capability would have meant editing
all five default permission templates to ship one gate.

The GET response describes the consent *field* (`id`, `key`, `label`) and
never any lead's answer to it.

`ops/configure-build-my-ai-agent.py` sets this gate as part of its
configuration pass, pointing it at the consent field it creates. It never
overwrites a gate that is already configured — this script is not the
authority on when a business may phone people.

### Refusal codes

| Code | Status | Meaning |
|---|---|---|
| `consent_missing` | 403 | The lead's consent field is empty, false, or "no". |
| `consent_field_missing` | 403 | The configured field has been hidden or deleted. |
| `outside_calling_window` | 403 | Outside the hours, in the workspace's timezone. |
| `consent_field_hidden` | 422 | Write-time: saving this would refuse every call. |

---

## 4. The four decisions worth knowing

**Absent means off.** A workspace with neither key configured gets no gate and
places calls exactly as before. Shipping a refusal to every existing workspace
because the product grew a feature is not an upgrade; opting in is one PUT.

**A broken gate is a closed gate.** This is the one place in the voice path
that fails *closed*, and it is a deliberate inversion of how
`voice_extraction.py` behaves. There, a missing target field degrades to a
timeline note, because the cost of being wrong is a lost value. Here the cost
of being wrong is an unconsented call to a real number, so a `consent_field_id`
whose field has been hidden or deleted refuses the call. `tenancy/features.py`
makes the same choice for the same reason: a typo should close a door.

Note that a hidden field is refused at *write* time too, so the only way to
reach `consent_field_missing` is to hide or delete the field after the setting
was saved — which is precisely the case the write-time check cannot cover.

**The window is the workspace's clock.** Rule 10. 09:00–20:00 for a workspace
in `Asia/Kolkata` means nine in the morning where its leads are, not where the
server is and not where the browser is. The GET response echoes `timezone` for
that reason: the hours are meaningless without it.

**`start == end` is empty, not 24 hours.** "09:00 to 09:00" is almost certainly
a typo, and reading it as "always" would make an obvious mistake mean its
opposite. The schema refuses it at write time. `start > end` *does* wrap
midnight (22:00 → 06:00) — unusual for a counselling line, but unambiguous.

---

## 5. Truthiness

A CHECKBOX field normalises to a real boolean, which is the intended
configuration. `_is_truthy` also handles strings because a workspace may point
the setting at a DROPDOWN ("Yes"/"No") or a TEXT field fed by an intake form:

```
consent:     True, "true", "yes", "y", "1", "agreed", "consented", any non-zero number
no consent:  False, None, "", "no", 0, [], {}, and — the case that matters — "false"
```

`bool("false")` is `True`. That is the whole reason this helper exists rather
than a bare truthiness test, and `TestTruthiness` pins it.

---

## 6. What this does not do

- It does not record consent. Capturing it is intake's job; the Tally webhook
  maps a consent question onto the nominated field like any other.
- It does not gate the **inbound** or webhook paths. Bolna posting a result for
  a call that already happened is not a call being placed.
- It does not touch scheduled or automated calling, because there is none.
- It does not express per-weekday hours — one window applies to every selected
  day. Open question 3 in the audit doc; nobody has asked for more yet.
