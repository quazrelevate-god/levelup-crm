# 29 — Self-serve signup

`POST /api/v1/auth/signup`, and — only where a code is required —
`POST /api/v1/auth/signup/verify`.
**Off unless `SIGNUP_ENABLED=true`.**

This reverses a decision the product made deliberately, so §1 is the decision
rather than the design.

**One form, and sometimes a code.** The form takes a name, an address, a
company name and a password. `SIGNUP_REQUIRE_EMAIL_CODE` decides what happens
next, and §1a is that choice — it is the one setting here with a security cost
on both sides.

---

## 1. What changed, and what did not

`docs/07-runbook.md` §7 described the model as invite-only: *"There is no
registration; an account exists because somebody invited it"*, and *"There is
deliberately no endpoint for this — one that minted the first owner would be
one an attacker races you to."*

That reasoning still holds for the **first** account of a deployment, and
`app.bootstrap` keeps its guard untouched. What this adds is narrower: a person
who has never heard of the deployment can create **a workspace of their own**.

Turning it on moves the product from sales-led to self-serve. That is a
business decision with operational consequences — strangers' workspaces in the
production database, junk tenants in the operator console — which is why the
default is off and the flag lives in deployment config rather than in a
workspace's own settings.

| | Invite-only (default) | Self-serve (`SIGNUP_ENABLED=true`) |
|---|---|---|
| First account | `app.bootstrap` | `app.bootstrap` — unchanged |
| Later accounts | invited by a member | invited, **or** self-signed-up |
| `POST /auth/signup` | 404 | 201, or 202 with a code |
| `POST /auth/signup/verify` | 404 | 201 with a code, else 404 |

---

## 1a. With a code, or without one

`SIGNUP_REQUIRE_EMAIL_CODE`. **Off by default**, which is the weaker of the
two, so the reasoning is here rather than in a comment.

| | Off (default) | On |
|---|---|---|
| Steps | one | two |
| `POST /auth/signup` | **201**, `status: "created"` | **202**, `status: "accepted"` |
| `POST /auth/signup/verify` | 404 | 201 |
| Exists after the form | user, workspace, wallet | a `signup_verifications` row |
| Anything mailed | no | the code |
| Address proved | **never** | by reading the code |
| Address already in use | **409 `email_taken`** | identical 202, owner mailed |

**Why off is the default.** A code is useless if the mail does not arrive, and
§9 is the story of discovering that it does not: on Railway, SMTP ports are
blocked outright. A deployment with no `RESEND_API_KEY` and a required code has
a signup that strands every single caller on a code that will never come —
worse than no signup at all, because it looks like it works. Off, signup works
with no mail configured anywhere.

**What that costs, exactly twice.**

1. **The address is never proved.** Anybody can register one they do not own.
   This is the only place in the product where that is true: every other
   account arrives through an invitation a member sent, or a reset link
   delivered to the address itself.
2. **Signup becomes a membership oracle.** The response *has* to say that an
   address is taken, because the form signs the caller in the moment it
   returns — staying silent would mean attempting a login with a password that
   address never had, showing somebody their own address failing to sign in and
   teaching them the same fact more confusingly. So §6's promise holds only on
   the coded path, and §5 only describes it.

There is a third consequence that is not a trade so much as a gap: **a
self-signed-up person who forgets their password has no recovery path** unless
mail works, because "Forgotten your password?" is also an email. Running
without a code does not cause that, but it does mean a deployment can collect
real accounts while still having no way to let any of them back in.

**Turn it on once mail is known to deliver.** Nothing else changes: both paths
are built, both are tested, and the frontend reads which one it got from
`status` on the response rather than from a build-time flag — so there is no
second setting to keep in step and no rebuild involved.

---

## 2. Signup never joins an existing workspace

Every signup provisions a new one and makes the caller its Root member. There
is no path that takes a workspace id, slug or invite code and puts somebody
inside someone else's tenant.

`SignupRequest` sets `extra="forbid"`, so a body carrying `workspace_id`,
`workspace_slug`, `invite_code` or `template_id` is **refused with 422 rather
than having the field ignored**. Ignoring it is safe today and unsafe the first
time somebody wires one up; a parametrised test asserts each of those four.

Two workspaces may share a **name** — `_unique_slug` gives each its own slug,
because two real companies may be called the same thing. Naming an existing
workspace therefore gets you a new one, not theirs, and a test asserts the new
membership does not point at the incumbent.

To join a workspace that exists, a member invites you. That has not changed.

---

## 3. The wallet, and why this is not a thin wrapper

A self-signed-up workspace gets a wallet at a **zero balance and a non-zero
rate**. No other caller of `WorkspaceProvisioner` does.

This is a funding boundary, not a billing nicety:

- `WalletService.ensure_can_call` opens with `if wallet is None: return` —
  *"Unmetered workspaces (no wallet) are never refused."*
- `WorkspaceProvisioner` creates no wallet. Wallets are an operator action.
- `BOLNA_API_KEY` is a **single deployment-level** setting. Every workspace
  shares one Bolna account.

So open signup over unmetered provisioning is a stranger placing real phone
calls on the operator's Bolna credits. No isolation test would have caught it:
nothing crosses a tenant boundary, the money just leaves.

**`SIGNUP_WALLET_RATE_PER_MINUTE` must stay above zero.** A zero-rate wallet is
documented as a free plan — *"nothing to run out of"* — and is therefore as
unmetered as no wallet at all. The number itself is a pricing decision; only
its being non-zero is a security property. The test asserts `> 0` rather than a
value, so repricing does not break it and setting it to zero does.

`provision(metered_rate=...)` defaults to `None`, so **every existing caller
still provisions unmetered.** An operator setting up a customer decides the
plan afterwards, and silently metering existing deployments would start
refusing calls that work today.

---

## 4. The password is chosen on the form, before the address is proved

**This section describes the coded path.** Without a code there is no gap to
reason about: the form creates the account, and §1a says what that gives up.

So between the two steps there is a person who has typed a password and has
not yet shown they can read mail at the address they typed. That state is a
row in `signup_verifications`, **not** a user.

That distinction is the whole design. An unverified row in `users` would be a
real account — invitable, listable, countable against a seat limit — and
anybody could reserve an address they do not own by typing it into a form. A
pending signup is invisible to the rest of the product, and an abandoned one
leaves nothing behind.

Neither secret is stored in a readable form:

- **the password** is argon2 before it reaches the table, so the plaintext
  exists only for the length of the request that carried it. It becomes
  `users.password_hash` unchanged on verification — nothing re-hashes it, and
  nothing reads it.
- **the code** is a SHA-256, as reset and refresh tokens are. Six digits is a
  small enough space that a readable column plus one database dump would hand
  over every pending signup in the deployment at once.

**There is no `confirm_password` field on the API.** Typing a password twice
guards against a typo on the person's own keyboard, which the browser can see
and the server cannot: by the time two identical strings arrive, they say
nothing that one string did not. The check is in the form, and a second copy
of a password in a request body is a second thing to log by accident.

**Verification returns no session.** It would be convenient to hand back
tokens, and it would mean a second place that establishes a session with its
own copy of token persistence and workspace selection. The client already has
the password — it just typed it — so it signs in through `/auth/login` like
everybody else.

### Guessing

Six digits is a million possibilities, which sounds like a lot and is not.
Three things bound it:

| Bound | Where | Size | Cleared by |
|---|---|---|---|
| wrong answers kill the signup | `signup_verifications.attempts` | 5 | starting over |
| per-address budget | Redis | 20 / window | waiting out the window |
| per-IP budget | Redis | 60 / window | changing address |

**The Redis budgets must stay above `MAX_ATTEMPTS`**, and a test asserts it.
Set equal to it, the limiter answers 429 on the very attempt the row was about
to refuse: the row's counter becomes unreachable, and a guesser who should
have been stopped for good gets a fresh five every window instead. They were
both 5 when this was first written, and the test that caught it is
`test_the_rate_limiter_leaves_room_for_the_row_to_refuse`.

The row's counter is what matters: a counter in Redis is cleared by waiting,
while the one on the row kills that signup for good. Both exist because the
row's counter is reachable only after a database lookup, and a flood should be
refused before it gets there.

The code's shape is validated by the schema, so a malformed guess answers 422
and never reaches the counter — otherwise a client bug, or a script posting
junk, would burn a real person's five tries.

## 5. An address that already has an account

**With a code.** Without one it is a 409 that says so; §1a is why.

No pending row, no code, and the account is not touched — in particular its
password is not replaced. The response is identical to a successful start
(§6), so the form reveals nothing.

The owner of that address is mailed separately: *somebody tried to sign up
with this address, no account was created, sign in or reset instead.* That is
not a courtesy. The only person who learns anything is the one who already
owns the mailbox, and what they learn is that their address was typed into a
signup form — which is theirs to know.

So somebody who types an address they do not own simply never receives a code.
There is no squatting window at all, because nothing was reserved: the earlier
link-based design created the user row up front and had to reason about
re-issuing links to unclaimed accounts. Two steps removed that problem rather
than solving it.

The address is checked **twice** — at `start` and again at the moment of
creation. The steps are minutes apart, and an invitation accepted in between
would otherwise collide with the unique constraint on `users.email`.

### Signing up again

Replaces the pending row: new code, previous code dead, attempt count reset.
That is deliberately the same operation as "send me the code again", so there
is no resend endpoint and never a second live code for one address. It is also
how somebody fixes a company name they mistyped, and how somebody who fumbled
their code five times gets back in.

## 6. What the response gives away

**With a code, nothing.** Without one, that an address has an account — see
§1a, where that is accounted for as a cost rather than described here as a
property.

202 and an identical body whether signup recorded a pending row,
replaced an earlier one, or did nothing because the address already has an
account.

`password-reset/request` is identical for the same reason: anything else is a
membership oracle, and for a B2B product *"does this company use this tool"* is
itself commercially interesting. The frontend copy has to keep that promise
too — the code step is shown in all three cases, and there is deliberately no
"that address is taken" message anywhere in the UI.

---

## 7. Rate limiting

Both steps, with different budgets, because they are attacked differently. The
first step's budget is the only one that applies when no code is required, and
it is the one that matters there: without a code, every post that gets past it
provisions a whole workspace.

**`signup:ip:<ip>`** — default 5 per hour, **by IP only**. The address cannot
be a budget on this step: every signup presents a *different* one, so an email
counter would read 1 forever while one host created a thousand workspaces. And
a signup costs far more than a failed login — it provisions a workspace, its
templates, its stages, its dispositions and a wallet.

**`signup_verify:email:<address>`** and **`signup_verify:ip:<ip>`** — the
address *is* a budget here, because on this step it is not a new one each
time: it is the one being attacked, and a guesser works it over and over. The
IP budget (4× the address one) is the backstop for the same guesser spreading
across many addresses. Both are the outer bound; `attempts` on the row is the
real one (§4).

---

## 8. Where the flag is checked

**At the endpoint.** CLAUDE.md: *"Feature flags must gate endpoints, not just
navigation. A disabled feature returns 403, it doesn't merely hide a menu
item."* That applies most sharply here, because the signup page being absent
from the frontend stops nobody from posting the route.

**404 rather than 403**, though: a deployment that has not opted into
self-serve should not advertise that the capability exists.

It is a **deployment setting, not a workspace feature flag** — at signup there
is no workspace whose flags could be read, which is why `require_feature`
cannot be used.

The frontend has its own `VITE_SIGNUP_ENABLED`, read at build time, which only
decides whether `/login` shows the link and whether `/signup` renders or
redirects. Two settings to keep in step is the cost; it buys a login page that
does not offer a dead link on an invite-only deployment. **The API's flag is
the boundary; the frontend's is decoration.**

---

## 9. Getting mail delivered

A coded signup is useless if the mail does not arrive, and on a managed
platform **SMTP does not arrive**. This is why the code is off by default
(§1a), and it is still live for password resets, invitations and scheduled
reports, which have no uncoded fallback. Railway blocks outbound SMTP ports — `smtplib` fails
with `OSError: [Errno 101] Network is unreachable` while opening the socket to
`smtp.gmail.com:587`, before any password is offered. That error reads exactly
like a wrong password, and on this project it was diagnosed as one twice: once
as a missing `SMTP_PASSWORD`, once as missing IPv6 egress. Neither was it.
Enabling IPv6 egress and redeploying changed nothing, which is what ruled it
out.

So production sets `RESEND_API_KEY` and mail goes over HTTPS, which is not
blocked, because it is how everything else reaches its API. `SmtpEmailSender`
stays for self-hosting and anywhere port 587 is open; `build_sender` prefers
Resend when both are configured, on the reasoning that a deployment with both
is one where SMTP was tried and did not work.

`tests/test_email_senders.py` pins which sender a given configuration
produces, because that is the part that was repeatedly guessed at.

---

## 10. Not done

- **No domain allow-list.** A deployment that wants "anyone at @acme.com joins
  the Acme workspace" wants a different feature — that one *does* join an
  existing tenant, and would need the §2 rule relaxed under an explicit,
  per-workspace, admin-configured policy. Do not add it to this endpoint.
- **No captcha.** The IP budget is the only abuse control. A deployment facing
  real signup spam needs more.
- **No recovery without mail.** A deployment running with the code off and no
  `RESEND_API_KEY` can create accounts it cannot let back in: "Forgotten your
  password?" is an email too. An operator can set a password through the
  console; a self-signed-up founder on their own cannot.
- **Nothing sweeps expired `signup_verifications` rows.** They are inert — an
  expired code cannot be used — but they accumulate, and the table has an
  index on `expires_at` precisely so a sweep is cheap when somebody writes it.
- **No operator view of self-signed-up tenants.** They appear in the operator
  console alongside provisioned customers with nothing marking which is which.
- **Rows with `purpose = 'SIGNUP'` exist in `password_reset_tokens`** in any
  deployment that ran the earlier link-based flow. They are inert and nothing
  issues them any more.
