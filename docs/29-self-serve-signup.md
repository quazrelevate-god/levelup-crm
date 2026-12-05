# 29 — Self-serve signup

`POST /api/v1/auth/signup`. **Off unless `SIGNUP_ENABLED=true`.**

This reverses a decision the product made deliberately, so §1 is the decision
rather than the design.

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
| `POST /auth/signup` | 404 | 202 |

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

## 4. The password is never taken here

Signup mints a `SIGNUP` credential and mails the link. The password is chosen
on `/set-password`, through the same `CredentialService.redeem` an invited
colleague uses. The mailbox is what proves the address, and this endpoint
handles no password at all.

`SIGNUP` is its own token purpose rather than reusing `INVITE`, because the two
are not the same claim: an invite says a colleague already vouched for the
address, a signup says only that somebody typed it. It earns a shorter TTL —
**24 hours**, against `INVITE`'s 7 days and `RESET`'s hour. A purpose missing
from `_TTL_BY_PURPOSE` falls back to the hour, so a new purpose that forgets to
register expires too soon rather than lasting too long.

The three purposes also get three different emails. Telling a self-signed-up
founder that *"somebody asked to reset the password for this address"* would
read as an intrusion on the one mail whose whole job is to look trustworthy
enough to click.

---

## 5. Squatting, and why a repeat signup re-sends

The user row has to exist to hold the token, so an unverified account is real
for up to 24 hours and somebody can type an address they do not own.

Two things keep that from mattering:

1. **The account cannot be signed into.** Its hash is random and never
   disclosed, exactly as `app.bootstrap` leaves an owner's.
2. **A second signup for an unclaimed account re-issues the link** instead of
   answering "already registered". The rightful owner of the mailbox signs up,
   gets the mail, and takes the account. The squatter never held anything.

The residue is a workspace named whatever the squatter typed, which its
rightful owner can rename. That is the accepted cost of not adding a
pending-signup table.

"Unclaimed" is read as *has an unspent `SIGNUP` token, and exactly one
membership* — not from a column. A spent token **is** the act of verification,
since `redeem` sets the password and marks it used in one step, so the token
table already records the answer; an `is_verified` column would be a second
copy of it, free to disagree.

A **verified** account, or one created by an invite or by bootstrap, is left
alone. Re-issuing there would let anybody who knows a colleague's address mail
them a password link on demand — that is what `password-reset/request` is for,
and it is rate-limited as such.

---

## 6. What the response gives away

Nothing. 202 and an identical body whether signup created an account, re-sent
a link, or did nothing because the address is in use.

`password-reset/request` is identical for the same reason: anything else is a
membership oracle, and for a B2B product *"does this company use this tool"* is
itself commercially interesting. The frontend copy has to keep that promise
too — "check your email" is true in all three cases, and there is deliberately
no "that address is taken" message anywhere in the UI.

---

## 7. Rate limiting

`signup:ip:<ip>`, default **5 per hour**, via the existing `AuthRateLimiter`.

By IP only, unlike login. The email cannot be a budget here: every signup
presents a *different* address, so an email counter would read 1 forever while
one host created a thousand workspaces. And a signup costs far more than a
failed login — it provisions a workspace, its templates, its stages, its
dispositions and a wallet.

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

## 9. Not done

- **No domain allow-list.** A deployment that wants "anyone at @acme.com joins
  the Acme workspace" wants a different feature — that one *does* join an
  existing tenant, and would need the §2 rule relaxed under an explicit,
  per-workspace, admin-configured policy. Do not add it to this endpoint.
- **No captcha.** The IP budget is the only abuse control. A deployment facing
  real signup spam needs more.
- **No cleanup of abandoned signups.** A workspace whose token expired unused
  sits there. Harmless, but it accumulates, and `soft delete everywhere` means
  nothing is reclaiming it.
- **No operator view of self-signed-up tenants.** They appear in the operator
  console alongside provisioned customers with nothing marking which is which.
