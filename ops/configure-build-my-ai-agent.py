#!/usr/bin/env python
"""Configure the "Build My AI Agent" workspace — through the API, idempotently.

    python ops/configure-build-my-ai-agent.py \
        --api http://localhost:8000 \
        --email admin@example.com \
        --workspace-id <uuid>

Why a script and not a migration or a seed:

Every row this creates is **customer data** — one business's courses, statuses
and dispositions. CLAUDE.md names seeding a taxonomy as the #1 mistake in this
product, and rule 7 forbids per-customer DDL outright. So this does exactly
what an admin clicking through the settings UI would do: it calls the public
settings endpoints with a real token. Nothing here is a product default; point
it at a different workspace and the product is unchanged.

It is safe to re-run. Every step reads the current state first and creates only
what is absent, so a partial run (a dropped connection, a 409) is fixed by
running it again. It never deletes, never archives, and never renames anything
a human has since renamed except the three stage singletons, which it renames
only while they still carry their provisioned labels.

The password is read from the BMAA_ADMIN_PASSWORD environment variable, or
prompted for. It is never written to disk or logged.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from typing import Any

try:
    import httpx
except ImportError:  # pragma: no cover - operator-facing message
    sys.exit("httpx is required: run this inside `api/` with `uv run`.")


# --------------------------------------------------------------------------
# The configuration itself. Edit this block, not the code below it.
# --------------------------------------------------------------------------

#: Lead fields. Phone/Email/Name already arrive with provisioning (the four
#: built-ins), so they are absent here — the script skips any label that
#: already exists, so listing them would be harmless but misleading.
LEAD_FIELDS: list[dict[str, Any]] = [
    {
        "label": "Age",
        "field_type": "NUMBER",
        "field_group": "Lead details",
        "show_in_quick_add": True,
    },
    {
        "label": "Interested Banking Course",
        "field_type": "DROPDOWN",
        "field_group": "Lead details",
        "show_in_quick_add": True,
        "options": [
            "Banking Foundation Course",
            "Banking Preparation Course",
            "Banking Interview Preparation",
        ],
    },
    {
        "label": "Preferred Time to Receive a Call",
        "field_type": "DROPDOWN",
        "field_group": "Lead details",
        "options": [
            "Morning (9am-12pm)",
            "Afternoon (12pm-4pm)",
            "Evening (4pm-8pm)",
            "Anytime",
        ],
    },
    {
        "label": "Consent Agreement",
        "field_type": "CHECKBOX",
        "field_group": "Compliance",
        "description": (
            "The lead agreed to be contacted. The call-eligibility gate reads "
            "this field; a lead without it is not called. The label matches "
            "the Tally question exactly — see the label contract in "
            "docs/25-build-my-ai-agent-spec-audit.md."
        ),
    },
    {
        "label": "Current Education",
        "field_type": "TEXT",
        "field_group": "Lead details",
    },
    {
        "label": "Course Interest Level",
        "field_type": "DROPDOWN",
        "field_group": "Call outcome",
        "options": ["High", "Medium", "Low", "Not interested"],
    },
    # Campaign attribution. The Tally translator matches an answer to a lead
    # field by its *label*, so the Tally form's hidden-field names have to
    # match these labels. See "The Tally label contract" in
    # docs/25-build-my-ai-agent-spec-audit.md.
    {
        "label": "UTM Source",
        "field_type": "TEXT",
        "field_group": "Campaign",
        "description": "From the ad link. Blank means the platform is unknown.",
    },
    {"label": "UTM Medium", "field_type": "TEXT", "field_group": "Campaign"},
    {"label": "UTM Campaign", "field_type": "TEXT", "field_group": "Campaign"},
    {"label": "UTM Content", "field_type": "TEXT", "field_group": "Campaign"},
]

#: The brief lists eight "lead statuses". They are not eight stages — stage
#: cardinality allows exactly one initial, one won and one lost (CLAUDE.md).
#: So: New is the initial stage, three are active stages, Converted is won,
#: Lost is won's counterpart, and the two reasons a lead is lost become lost
#: reasons rather than stages. That is what those two values actually are.
STAGE_RENAMES: dict[str, str] = {
    "INITIAL": "New",
    "WON": "Converted",
    "LOST": "Lost",
}
ACTIVE_STAGES: list[str] = ["Contacted", "Interested", "Follow-up"]
LOST_REASONS: list[str] = ["Not Interested", "Not Reachable"]

#: Added alongside the seven system dispositions, which are left alone.
DISPOSITIONS: list[str] = [
    "Counselling done",
    "Callback requested",
    "Wrong number",
]

#: The label of the field above that records calling consent, and the hours AI
#: calls are permitted — the gate in `docs/26-ai-call-eligibility.md`. Hours are
#: read in the *workspace's* timezone, and `weekdays` is Monday-0.
#:
#: The brief says only "permitted calling window", so these hours are a
#: starting point, not a requirement. Change them here or in
#: Settings → Voice extraction. Set CALL_GATE to None to configure no gate.
CONSENT_FIELD_LABEL = "Consent Agreement"
CALL_GATE: dict[str, Any] | None = {
    "start": "09:00",
    "end": "20:00",
    "weekdays": [0, 1, 2, 3, 4, 5],  # Monday-Saturday
}


# --------------------------------------------------------------------------


class Api:
    """A thin, loud API client. Every write says what it did."""

    def __init__(self, base: str, token: str, workspace_id: str, dry_run: bool) -> None:
        self._client = httpx.Client(
            base_url=base.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=30.0,
        )
        self._ws = f"/api/v1/workspaces/{workspace_id}"
        self.dry_run = dry_run
        self.created = 0
        self.skipped = 0

    def get(self, path: str) -> Any:
        response = self._client.get(f"{self._ws}{path}")
        response.raise_for_status()
        return response.json()

    def post(self, path: str, body: dict[str, Any], *, what: str) -> Any:
        if self.dry_run:
            print(f"  would create {what}")
            self.created += 1
            return None
        response = self._client.post(f"{self._ws}{path}", json=body)
        if response.status_code >= 400:
            detail = _detail(response)
            print(f"  FAILED {what}: {response.status_code} {detail}", file=sys.stderr)
            response.raise_for_status()
        print(f"  created {what}")
        self.created += 1
        return response.json()

    def put(self, path: str, body: dict[str, Any], *, what: str) -> Any:
        if self.dry_run:
            print(f"  would set {what}")
            self.created += 1
            return None
        response = self._client.put(f"{self._ws}{path}", json=body)
        if response.status_code >= 400:
            detail = _detail(response)
            print(f"  FAILED {what}: {response.status_code} {detail}", file=sys.stderr)
            response.raise_for_status()
        print(f"  set     {what}")
        self.created += 1
        return response.json()

    def patch(self, path: str, body: dict[str, Any], *, what: str) -> Any:
        if self.dry_run:
            print(f"  would update {what}")
            return None
        response = self._client.patch(f"{self._ws}{path}", json=body)
        if response.status_code >= 400:
            detail = _detail(response)
            print(f"  FAILED {what}: {response.status_code} {detail}", file=sys.stderr)
            response.raise_for_status()
        print(f"  updated {what}")
        return response.json()

    def skip(self, what: str) -> None:
        print(f"  exists  {what}")
        self.skipped += 1

    def close(self) -> None:
        self._client.close()


def _detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:200]
    detail = payload.get("detail", payload)
    if isinstance(detail, dict):
        return f"{detail.get('code', '?')}: {detail.get('message', '')}"
    return str(detail)[:200]


def login(base: str, email: str, password: str) -> tuple[str, list[dict[str, Any]]]:
    response = httpx.post(
        f"{base.rstrip('/')}/api/v1/auth/login",
        json={"email": email, "password": password},
        timeout=30.0,
    )
    if response.status_code >= 400:
        sys.exit(f"login failed: {response.status_code} {_detail(response)}")
    payload = response.json()
    return payload["access_token"], payload.get("memberships", [])


def configure_fields(api: Api) -> dict[str, Any]:
    """Create the missing fields; return every field by casefolded label."""
    print("Lead fields")
    existing = {f["label"].casefold(): f for f in api.get("/settings/lead-fields")}
    for entry in LEAD_FIELDS:
        spec = {k: v for k, v in entry.items() if k != "options"}
        options = entry.get("options")
        label = spec["label"]
        field = existing.get(label.casefold())
        if field is None:
            field = api.post("/settings/lead-fields", spec, what=f"field {label!r}")
            if field is not None:
                existing[label.casefold()] = field
        else:
            api.skip(f"field {label!r}")
        if not options or field is None:
            continue
        configure_options(api, field, options)
    return existing


def configure_options(api: Api, field: dict[str, Any], labels: list[str]) -> None:
    path = f"/settings/lead-fields/{field['id']}/options"
    present = {o["label"].casefold() for o in api.get(path)}
    missing = [label for label in labels if label.casefold() not in present]
    if not missing:
        api.skip(f"  options for {field['label']!r} ({len(labels)})")
        return
    api.post(
        path + "/bulk",
        {"labels": missing},
        what=f"  {len(missing)} option(s) for {field['label']!r}",
    )


def configure_pipeline(api: Api) -> None:
    print("Pipeline")
    pipeline = api.get("/settings/stages")
    # Rename the three singletons, but only while they still carry the label
    # provisioning gave them — a human's rename wins over this script.
    provisioned = {"INITIAL": "New", "WON": "Won", "LOST": "Lost"}
    for kind, wanted in STAGE_RENAMES.items():
        stage = pipeline.get(kind.lower())
        if stage is None:
            print(f"  missing  {kind} stage — workspace not provisioned?", file=sys.stderr)
            continue
        if stage["label"] == wanted:
            api.skip(f"stage {wanted!r} ({kind})")
        elif stage["label"] == provisioned[kind]:
            api.patch(
                f"/settings/stages/{stage['id']}",
                {"label": wanted},
                what=f"stage {kind} → {wanted!r}",
            )
        else:
            print(f"  kept     {kind} stage as {stage['label']!r} (renamed by a human)")

    present = {s["label"].casefold() for s in pipeline.get("active", [])}
    for label in ACTIVE_STAGES:
        if label.casefold() in present:
            api.skip(f"stage {label!r} (active)")
        else:
            api.post("/settings/stages", {"label": label}, what=f"stage {label!r} (active)")

    print("Lost reasons")
    reasons = {r["label"].casefold() for r in api.get("/settings/lost-reasons")}
    for label in LOST_REASONS:
        if label.casefold() in reasons:
            api.skip(f"lost reason {label!r}")
        else:
            api.post("/settings/lost-reasons", {"label": label}, what=f"lost reason {label!r}")


def configure_dispositions(api: Api) -> None:
    print("Call dispositions")
    present = {d["label"].casefold() for d in api.get("/settings/call-dispositions")}
    for label in DISPOSITIONS:
        if label.casefold() in present:
            api.skip(f"disposition {label!r}")
        else:
            api.post("/settings/call-dispositions", {"label": label}, what=f"disposition {label!r}")


def configure_call_gate(api: Api, fields: dict[str, Any]) -> None:
    """Point the AI-call consent gate at the consent field, and set the hours.

    Never overwritten. If a gate is already configured — by a previous run or,
    more importantly, by a human in Settings — it is left exactly as it is.
    This script is not the authority on when a business may phone people.
    """
    print("AI call eligibility")
    if CALL_GATE is None and CONSENT_FIELD_LABEL is None:
        api.skip("call gate (nothing configured in this script)")
        return

    current = api.get("/voice/call-eligibility")
    if current.get("consent_field") or current.get("window"):
        api.skip("call gate (already configured — left alone)")
        return

    field = fields.get(CONSENT_FIELD_LABEL.casefold()) if CONSENT_FIELD_LABEL else None
    if CONSENT_FIELD_LABEL and field is None:
        if api.dry_run:
            # The field would have been created a moment ago; a dry run has no
            # id for it yet, which is not a problem worth reporting as one.
            print(f"  would set call gate once {CONSENT_FIELD_LABEL!r} exists")
            return
        print(f"  missing  field {CONSENT_FIELD_LABEL!r} — consent check not set", file=sys.stderr)

    body: dict[str, Any] = {
        "consent_field_id": field["id"] if field else None,
        "window": CALL_GATE,
    }
    hours = f"{CALL_GATE['start']}-{CALL_GATE['end']}" if CALL_GATE else "any hour"
    api.put("/voice/call-eligibility", body, what=f"call gate (consent + {hours})")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api", default=os.environ.get("BMAA_API", "http://localhost:8000"))
    parser.add_argument("--email", required=True)
    parser.add_argument("--workspace-id", help="Omitted: use the only membership.")
    parser.add_argument("--dry-run", action="store_true", help="Print, change nothing.")
    args = parser.parse_args(argv)

    password = os.environ.get("BMAA_ADMIN_PASSWORD") or getpass.getpass("Password: ")
    token, memberships = login(args.api, args.email, password)

    workspace_id = args.workspace_id
    if workspace_id is None:
        if len(memberships) != 1:
            labels = ", ".join(
                f"{m.get('workspace', {}).get('name', '?')}={m.get('workspace', {}).get('id', '?')}"
                for m in memberships
            )
            return _fail(f"--workspace-id is required; this account has: {labels}")
        workspace_id = memberships[0]["workspace"]["id"]

    print(f"Configuring workspace {workspace_id} at {args.api}")
    if args.dry_run:
        print("(dry run — nothing will change)\n")

    api = Api(args.api, token, workspace_id, args.dry_run)
    try:
        fields = configure_fields(api)
        configure_pipeline(api)
        configure_dispositions(api)
        configure_call_gate(api, fields)
    finally:
        api.close()

    verb = "would create" if args.dry_run else "created"
    print(f"\nDone. {verb} {api.created}, already present {api.skipped}.")
    return 0


def _fail(message: str) -> int:
    print(message, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
