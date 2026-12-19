"""Application configuration.

Everything is read from the environment through pydantic-settings. There are no
hardcoded URLs or secrets, and no business configuration here: a workspace's
country code, timezone, currency and taxonomy are database rows, not env vars.
"""

from __future__ import annotations

import json
from decimal import Decimal
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

Environment = Literal["local", "test", "staging", "production"]


class Settings(BaseSettings):
    """Runtime settings, sourced from environment variables or a local `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- Runtime -----------------------------------------------------------
    environment: Environment = "local"
    debug: bool = False
    log_level: str = "INFO"

    project_name: str = "Configurable CRM API"
    version: str = "0.1.0"
    api_v1_prefix: str = "/api/v1"

    cors_origins: list[str] = Field(default_factory=list)

    # --- Postgres ----------------------------------------------------------
    # Async DSN, e.g. postgresql+asyncpg://user:pass@host:5432/db
    database_url: str
    database_echo: bool = False
    database_pool_size: int = 10
    database_max_overflow: int = 10
    database_pool_timeout_seconds: int = 10

    # --- Redis -------------------------------------------------------------
    redis_url: str

    # --- Object storage (S3-compatible; MinIO locally) ---------------------
    s3_endpoint_url: str
    s3_access_key_id: str
    s3_secret_access_key: str
    s3_bucket: str
    s3_region: str = "us-east-1"
    #: `path` or `virtual`. MinIO needs `path` — it does not serve virtual-host
    #: style buckets on a bare endpoint — so that stays the default and the
    #: local stack is unaffected. A managed provider may require the other:
    #: Railway's buckets report `urlStyle: virtual-host`, and production sets
    #: this to `virtual`. Hardcoding it cost an outage once; it is config now.
    s3_addressing_style: Literal["path", "virtual"] = "path"

    # --- Auth --------------------------------------------------------------
    # No default: a deployment without an explicitly configured signing key
    # must fail to boot rather than sign tokens with something guessable.
    jwt_secret_key: str
    jwt_algorithm: str = "HS256"
    access_token_ttl_minutes: int = 30
    refresh_token_ttl_days: int = 30

    # Argon2id parameters. Defaults follow the OWASP "second recommended"
    # configuration (46 MiB, t=1, p=1); raise memory_cost on bigger hosts.
    argon2_time_cost: int = 1
    argon2_memory_cost_kib: int = 47104
    argon2_parallelism: int = 1

    # Login rate limiting, enforced in Redis on two keys: the submitted email
    # and the client IP. Either tripping refuses the attempt.
    login_rate_limit_attempts: int = 10
    login_rate_limit_window_seconds: int = 300

    # Refresh rate limiting (02-api-contract.md: "/auth/refresh — Rotates.
    # Rate-limited."). Two budgets, because the two keys guard different things
    # and a single number cannot serve both:
    #
    # - Per token: a refresh token is legitimately presented exactly once, so
    #   any repeat is a client stuck in a loop or a stolen token being replayed.
    #   A tight budget costs a well-behaved client nothing.
    # - Per IP: a DoS backstop only. It must stay generous because an office
    #   behind one NAT address shares it — at a 30-minute access-token life,
    #   120 per 5 minutes still covers several hundred concurrent sessions.
    refresh_rate_limit_attempts: int = 10
    refresh_rate_limit_ip_attempts: int = 120
    refresh_rate_limit_window_seconds: int = 300

    # --- Health ------------------------------------------------------------
    health_check_timeout_seconds: float = 5.0

    #: Where the set-password link points. Not derived from the request host:
    #: a link built from an attacker-supplied Host header is a password-reset
    #: link that arrives in the right inbox and points at the wrong site.
    app_base_url: str = "http://localhost:5173"

    # --- Observability (M11) -----------------------------------------------
    #: Unset means Sentry is off. Neither reporting nor metrics may become a
    #: reason the API will not start — an observability dependency that can take
    #: the product down has inverted its own purpose.
    sentry_dsn: str | None = None
    sentry_traces_sample_rate: float = 0.0
    #: `/metrics` is unauthenticated by design, so it must not be reachable from
    #: the internet. Off unless a deployment turns it on and puts it behind
    #: something.
    metrics_enabled: bool = False

    # --- Outbound email (M8) -----------------------------------------------
    # Scheduled reports and recurring-date greetings both need a transport.
    # With no host configured the sender is a no-op that records what it would
    # have sent: local development must not be able to mail a real customer,
    # and a test suite that silently needed an SMTP server would be worse.
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_use_tls: bool = True
    smtp_from_address: str = "no-reply@example.invalid"
    smtp_timeout_seconds: float = 15.0
    #: Set this and mail goes out over HTTPS through Resend instead of SMTP,
    #: which is the only thing that works on a platform that blocks outbound
    #: SMTP ports (Railway does). Takes precedence over `smtp_host`: if both
    #: are set, SMTP is the one that was tried and failed.
    resend_api_key: str | None = None

    # --- Bolna voice integration (Phase 2) ---------------------------------
    # A deployment credential, so it lives here rather than in a workspace row:
    # `api_keys` is for machine callers authenticating *into* the CRM, which is
    # the opposite direction. Unset means the voice endpoints answer 422
    # `voice_not_configured` rather than failing to boot — a deployment that
    # does not use voice must not be required to hold a Bolna key.
    bolna_api_key: str | None = None
    bolna_base_url: str = "https://api.bolna.ai"
    #: The agent a call is placed through. Overridable per call by the trigger.
    bolna_agent_id: str | None = None
    bolna_request_timeout_seconds: float = 15.0
    #: Which Bolna disposition carries the call summary, if the agent uses one.
    #: Deliberately unset: a disposition name is the *customer's* vocabulary
    #: (CLAUDE.md, "Known traps"), so the product cannot ship a guess at it.
    #: Unset means the receiver reads the payload's own `summary` key.
    bolna_summary_disposition: str | None = None
    #: Bolna's agent config accepts a bare `webhook_url` and nothing else — no
    #: custom headers, no signing secret. So the completion webhook authenticates
    #: with a CRM API key carried in the URL path. These two knobs harden that as
    #: far as the vendor allows.
    #:
    #: Bolna delivers webhooks from one documented source IP. Set this and any
    #: other source is refused before the key is even looked at. Empty means the
    #: check is off, which is correct behind a proxy that rewrites the peer
    #: address and wrong on a directly exposed host.
    bolna_webhook_allowed_ips: Annotated[list[str], NoDecode] = Field(default_factory=list)
    #: Emails of the platform operator — whoever sells this deployment (docs/16).
    #: Only they may create workspaces, change a workspace's seat limit or switch
    #: its paid feature modules. Comma-separated or a JSON list; empty means
    #: nobody can, which is the safe default.
    platform_operator_emails: Annotated[list[str], NoDecode] = Field(default_factory=list)
    #: Match an incoming call to a lead by its phone number when the payload
    #: carries no `crm_lead_id` and the CRM did not place the call. Required for
    #: inbound calls and for any call started from Bolna's own dashboard.
    bolna_match_by_phone: bool = True
    #: Create a lead when a call's number matches nothing. **Off by default**:
    #: an unmatched post-call webhook is refused with a logged reference rather
    #: than inventing a customer record. Only honoured when the workspace's
    #: identity field is its phone field; goes through the one create path.
    bolna_create_missing_leads: bool = False
    #: When AI calls may be placed, as `HH:MM-HH:MM` in each **workspace's own
    #: timezone** (rule 10). India's telemarketing rules allow commercial calls
    #: between 09:00 and 21:00, so that is the default. A call requested outside
    #: the window is refused before anything is written or sent. Empty disables
    #: the check, which only a test suite should do.
    voice_calling_hours: str = "09:00-21:00"
    #: How many queued AI calls may be going at once, across every company —
    #: they share one Bolna account (docs/23). A bulk AI call queues the rest;
    #: the worker starts the next as each one ends. Bolna refuses calls over
    #: the account's own concurrency limit (10 on the current plan), so this
    #: must not exceed it.
    voice_max_parallel_calls: int = Field(default=10, ge=1, le=50)
    #: What a client pays per calling number per 30 days, in the workspace's
    #: currency, charged from the wallet (docs/16). About $10 against Bolna's $5.
    #: Applies to new requests; a number already rented keeps its price.
    voice_number_monthly_price: Decimal = Decimal("850.00")
    #: A company whose wallet is below this shows as "low balance" in the
    #: operator console (docs/19). In the company's own currency.
    operator_low_balance: Decimal = Decimal("500.00")
    #: Hosts a call recording may be fetched from (docs/20). Bolna serves the
    #: link and redirects to its S3 storage, which is allowed separately.
    voice_recording_hosts: tuple[str, ...] = ("api.bolna.ai",)
    #: This API's public address, for webhooks the CRM registers itself (Calendly).
    #: Unset: read from the request, through the proxy's X-Forwarded headers.
    public_api_url: str | None = None

    #: Base URL of the LevelUp Learning knowledge base, e.g.
    #: https://kb-production.up.railway.app. When set, the voice trigger reads
    #: the KB's own search index and passes a compact, customer-facing summary
    #: of the lead's programme to the agent as `crm_program_context`. Unset
    #: means no context is sent and calls behave exactly as before — the CRM
    #: never stores programme facts either way.
    kb_base_url: str | None = None

    # --- Tally form intake -------------------------------------------------
    #: Tally's optional webhook signing secret. Unset means the signature is
    #: not checked, which is the correct default: the API key is the actual
    #: credential, and requiring a secret nobody has configured would refuse
    #: every real submission. Set it and `POST /intake/tally` additionally
    #: verifies `tally-signature` over the raw request body.
    tally_signing_secret: str | None = None

    # --- AI-call wallet (docs/14) ------------------------------------------
    #: Whether a low balance actually stops an AI call. **On**, which is the
    #: product's position: calls cost the operator real money on a single
    #: shared Bolna key, and a workspace that cannot pay should not dial.
    #:
    #: Off, `ensure_can_call` never refuses. Everything else about metering is
    #: untouched — the rate stands, calls are still charged, the ledger and
    #: the usage totals still move — so the balance simply runs negative and
    #: turning this back on needs no reconciliation, only a top-up.
    #:
    #: It exists because the gate can be unopenable: only a platform operator
    #: may credit a wallet, and a deployment still being tested may have no
    #: operator to hand. **Put it back on before real customers call.**
    wallet_enforce_balance: bool = True

    # --- Self-serve signup (docs/29) ---------------------------------------
    #: Whether `POST /auth/signup` exists at all. **Off by default, and that
    #: is a product decision rather than caution.** This deployment's model is
    #: invite-only (`docs/07-runbook.md` §7); switching this on moves it to
    #: self-serve, where anybody with an email address can create a workspace.
    #:
    #: Deployment-level, not a workspace feature flag, because at signup there
    #: is no workspace yet to read a flag from. It gates the endpoint — a
    #: disabled signup is a 403, never merely a hidden button.
    signup_enabled: bool = False

    #: Whether signup proves the address with an emailed code before creating
    #: anything. **Off**, which is the weaker of the two and is deliberate.
    #:
    #: On, signup is two steps: a pending row, a six-digit code, and the
    #: account exists only once the code comes back. That proves the person
    #: can read mail at the address they typed, and it is the only thing that
    #: does.
    #:
    #: Off, the form creates the account outright. Nobody waits for mail, and
    #: a deployment whose mail does not send — no `RESEND_API_KEY`, SMTP ports
    #: blocked — still has a working signup instead of one that strands every
    #: caller on a code that never arrives. The costs are real and there are
    #: two: **an address is never proved**, so anybody can register one they
    #: do not own; and because the response must then tell the caller that an
    #: address is taken (otherwise the form asks them to sign in with a
    #: password that was never set), signup becomes an oracle for which
    #: addresses have accounts. With a code, neither is true.
    #:
    #: Turn it on once mail is known to deliver. Nothing else needs changing:
    #: both paths are built and tested.
    signup_require_email_code: bool = False

    #: The per-minute AI-call rate a self-signed-up workspace's wallet starts
    #: on, at a zero balance.
    #:
    #: It must stay **non-zero**, and that is a security property rather than
    #: a pricing one. `WalletService.ensure_can_call` refuses only when a
    #: minute costs more than the balance, so a zero rate — like no wallet at
    #: all — is unmetered, and an unmetered workspace dials freely on this
    #: deployment's single shared Bolna key. The number itself is a pricing
    #: decision; only its being above zero keeps a stranger from spending the
    #: operator's call credits.
    signup_wallet_rate_per_minute: Decimal = Decimal("5.00")

    #: Signups allowed per IP per window. Low on purpose: a legitimate person
    #: signs up once, and each attempt provisions a whole workspace.
    signup_rate_limit_ip_attempts: int = 5
    signup_rate_limit_window_seconds: int = 3600

    # --- Scheduler (M8) ----------------------------------------------------
    #: How often the cron tick runs. A schedule is due if its cron matched at
    #: any point since the last tick, so this is a resolution knob rather than
    #: a correctness one.
    scheduler_tick_seconds: int = 60
    #: A schedule that has not run in this long is caught up once, not once per
    #: missed occurrence — nobody wants 300 backdated reports after an outage.
    scheduler_max_catchup_hours: int = 24
    #: An outbox event older than this is marked DEAD instead of sent (docs/21):
    #: after an outage with no worker, a flood of days-old webhooks is worse
    #: than none. An operator can still redrive any of them by hand.
    outbox_max_age_hours: int = 48

    @field_validator("bolna_webhook_allowed_ips", mode="before")
    @classmethod
    def _parse_allowed_ips(cls, value: object) -> object:
        """Let an empty value mean "off", which is what the key documents.

        `NoDecode` is what makes this reachable. Without it pydantic-settings
        JSON-decodes the field inside the dotenv source, and `KEY=` is not valid
        JSON — so it raised a `SettingsError` there, before any validator ran,
        and a stock `cp .env.example .env` took down the API and the worker. A
        non-empty value is still JSON, exactly as before.
        """
        if not isinstance(value, str):
            return value
        text = value.strip()
        return json.loads(text) if text else []

    @field_validator("platform_operator_emails", mode="before")
    @classmethod
    def _parse_operator_emails(cls, value: object) -> object:
        """`a@x.com,b@y.com`, a JSON list, or empty for nobody."""
        if not isinstance(value, str):
            return value
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            return json.loads(text)
        return [part.strip() for part in text.split(",") if part.strip()]

    @field_validator("voice_calling_hours")
    @classmethod
    def _check_calling_hours(cls, value: str) -> str:
        """`HH:MM-HH:MM` or empty. A typo fails at boot, not on a lead's phone."""
        from app.services.voice_hours import parse_calling_hours

        parse_calling_hours(value)  # raises ValueError with the reason
        return value.strip()

    @field_validator("database_url")
    @classmethod
    def _require_async_driver(cls, value: str) -> str:
        """The engine is async; a sync DSN would fail confusingly at first query."""
        if not value.startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL must use the postgresql+asyncpg:// driver")
        return value

    @field_validator("jwt_secret_key")
    @classmethod
    def _require_strong_secret(cls, value: str) -> str:
        """A short signing key is a forgeable signing key."""
        if len(value) < 32:
            raise ValueError("JWT_SECRET_KEY must be at least 32 characters")
        return value

    @property
    def is_local(self) -> bool:
        return self.environment in ("local", "test")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached settings accessor. Call `get_settings.cache_clear()` in tests."""
    # Required values are supplied by the environment, not by call sites.
    return Settings()
