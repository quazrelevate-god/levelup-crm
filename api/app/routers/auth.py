"""Auth endpoints.

Thin: credential checks, the licence and activity gates, and token lifecycle all
live in `app.services.auth`. What this file owns is the HTTP shape — status
codes, the rate-limit header, and the fact that `/auth/*` and `/me/*` sit
outside the workspace prefix.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import (
    CurrentUser,
    get_auth_rate_limiter,
    get_current_user,
    get_password_hasher,
    get_token_service,
)
from app.auth.operator import is_operator_email, is_platform_operator
from app.auth.passwords import PasswordHasherService
from app.auth.rate_limit import AuthRateLimiter, RateLimitExceededError
from app.auth.tokens import TokenService
from app.dependencies import get_session
from app.errors import api_error, not_found
from app.models import Membership, User
from app.schemas.auth import (
    ChangePasswordRequest,
    LoginRequest,
    LogoutRequest,
    MembershipSummary,
    MeResponse,
    PasswordResetConfirm,
    PasswordResetRequest,
    RefreshRequest,
    ResolvedPermissions,
    SignupRequest,
    SignupResponse,
    SignupVerifyRequest,
    TokenResponse,
    UserSummary,
)
from app.services.auth import AuthService
from app.services.credentials import CredentialService, IssuedResetToken, TokenPurpose
from app.services.email import Outgoing, build_sender
from app.services.signup import SignupService, StartedSignup
from app.tenancy.scoping import resolve_visible_membership_ids

logger = logging.getLogger(__name__)

router = APIRouter(tags=["auth"])


def _auth_service(
    session: Annotated[AsyncSession, Depends(get_session)],
    tokens: Annotated[TokenService, Depends(get_token_service)],
    hasher: Annotated[PasswordHasherService, Depends(get_password_hasher)],
) -> AuthService:
    return AuthService(session, tokens=tokens, hasher=hasher)


def _membership_summaries(memberships: list[Membership]) -> list[MembershipSummary]:
    return [
        MembershipSummary(
            id=membership.id,
            workspace=membership.workspace,
            template_id=membership.template_id,
            template_name=membership.template.name,
            is_active=membership.is_active,
            has_license=membership.has_license,
            availability=membership.availability.value,
            manager_id=membership.manager_id,
            is_support=membership.is_support,
        )
        for membership in memberships
    ]


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.post(
    "/auth/signup",
    response_model=SignupResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Create a workspace of your own",
)
async def signup(
    payload: SignupRequest,
    request: Request,
    response: Response,
    limiter: Annotated[AuthRateLimiter, Depends(get_auth_rate_limiter)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SignupResponse:
    """Self-serve signup (docs/29). Off unless `SIGNUP_ENABLED` is set.

    **The flag is checked here, in the endpoint.** CLAUDE.md is explicit that
    a disabled feature returns 403 rather than hiding a menu item, and that
    applies most sharply to this one: the signup page being absent from the
    frontend stops nobody from posting this route directly. 404 rather than
    403, though — a deployment that has not opted into self-serve should not
    advertise that the capability exists at all.

    It is a deployment setting rather than a workspace feature flag because
    there is no workspace yet whose flags could be read. That is the whole
    reason `require_feature` cannot be used here.

    **Two shapes, chosen by `SIGNUP_REQUIRE_EMAIL_CODE`.** The request body is
    identical; what differs is what exists afterwards, and the caller can tell
    from `status` rather than from configuration it cannot see:

    - code required: **202**, `status: "accepted"` — a pending row, a code in
      the post, nothing in `users`. The body is the same whether the address
      was new, already had a pending signup, or already has an account.
    - code not required (the default): **201**, `status: "created"` — the
      account and the workspace exist, and the client can sign straight in
      with the password it has just taken. An address already in use is
      refused with 409 here, because the alternative is signing somebody in
      with a password their address never had. See `SignupService.create` for
      what that costs.

    The status code is set on the response rather than declared on the route:
    one path creates and the other accepts, and answering 202 for a workspace
    that already exists would be a lie to every client that reads it.
    """
    settings = request.app.state.settings
    if not settings.signup_enabled:
        # The bare default, so the body is the same "Resource not found" every
        # other 404 in the product gives. A message naming signup would undo
        # the point of answering 404 rather than 403.
        raise not_found()

    try:
        await limiter.check_signup(client_ip=_client_ip(request))
    except RateLimitExceededError as exc:
        raise api_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "rate_limited",
            "Too many signups from this address. Try again later.",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc

    service = SignupService(session, settings)
    email = str(payload.email)
    full_name = payload.full_name.strip()
    workspace_name = payload.workspace_name.strip()

    if not settings.signup_require_email_code:
        await service.create(
            email=email,
            full_name=full_name,
            workspace_name=workspace_name,
            password=payload.password,
        )
        response.status_code = status.HTTP_201_CREATED
        return SignupResponse(
            status="created",
            message="Your workspace is ready.",
        )

    started = await service.start(
        email=email,
        full_name=full_name,
        workspace_name=workspace_name,
        password=payload.password,
    )

    # After the commit, never inside it: a code delivered for a row that a
    # rollback removed is a code that can never work.
    await send_signup_code(request, started=started)

    return SignupResponse(
        status="accepted",
        message="Check your email for the six-digit code.",
    )


@router.post(
    "/auth/signup/verify",
    response_model=SignupResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Confirm the emailed code and create the workspace",
)
async def verify_signup(
    payload: SignupVerifyRequest,
    request: Request,
    limiter: Annotated[AuthRateLimiter, Depends(get_auth_rate_limiter)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SignupResponse:
    """Second half of signup (docs/29): the code proves the address.

    Gated on the same flag, and for the same reason — a deployment that turned
    self-serve off between the two steps should not finish a signup that is
    already in flight.

    **Also 404 when `SIGNUP_REQUIRE_EMAIL_CODE` is off**, because then there
    are no codes: `/auth/signup` creates the account outright and writes no
    pending row, so every call here could only ever answer `invalid_code`. A
    404 says the step does not exist on this deployment, which is true, rather
    than inviting guesses at codes nothing issues. A deployment that turns the
    flag off with signups in flight strands those pending rows — they expire
    inert, and their owners sign up again in one step.

    **Returns no session.** It would be convenient to hand back tokens here,
    and it would mean a second place that establishes a session, with its own
    copy of workspace selection and token persistence. The client already has
    the password — it just typed it — so it signs in through `/auth/login`
    like everybody else, and there stays exactly one way into the product.
    """
    settings = request.app.state.settings
    if not settings.signup_enabled or not settings.signup_require_email_code:
        raise not_found()

    email = str(payload.email)
    try:
        # Both budgets: the address stops somebody grinding one signup's codes,
        # and the IP stops them spreading the same grind over many addresses.
        await limiter.check_signup_verify(email=email, client_ip=_client_ip(request))
    except RateLimitExceededError as exc:
        raise api_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "rate_limited",
            "Too many attempts. Try again later.",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc

    await SignupService(session, settings).verify(email=email, code=payload.code)

    return SignupResponse(
        status="created",
        message="Your workspace is ready. Sign in to open it.",
    )


@router.post(
    "/auth/login",
    response_model=TokenResponse,
    summary="Exchange credentials for a token pair",
)
async def login(
    payload: LoginRequest,
    request: Request,
    service: Annotated[AuthService, Depends(_auth_service)],
    limiter: Annotated[AuthRateLimiter, Depends(get_auth_rate_limiter)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TokenResponse:
    email = str(payload.email)
    client_ip = _client_ip(request)

    try:
        await limiter.check_login(email=email, client_ip=client_ip)
    except RateLimitExceededError as exc:
        raise api_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "rate_limited",
            "Too many login attempts. Try again shortly.",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc

    user = await service.authenticate(email=email, password=payload.password)
    memberships = await service.load_memberships(user)
    # Only reached with valid credentials, so `no_license` and `member_inactive`
    # cannot be used to probe which addresses are real.
    service.assert_can_access_any_workspace(memberships)

    pair = await service.issue_tokens(user)
    await session.commit()
    await limiter.reset_login(email=email, client_ip=client_ip)

    return TokenResponse(
        access_token=pair.access_token,
        refresh_token=pair.refresh_token,
        token_type=pair.token_type,
        expires_in=pair.expires_in_seconds,
        user=UserSummary.model_validate(user),
        memberships=_membership_summaries(memberships),
        is_platform_operator=is_operator_email(request.app.state.settings, user.email),
    )


@router.post(
    "/auth/refresh",
    response_model=TokenResponse,
    summary="Rotate a refresh token",
)
async def refresh(
    payload: RefreshRequest,
    request: Request,
    service: Annotated[AuthService, Depends(_auth_service)],
    limiter: Annotated[AuthRateLimiter, Depends(get_auth_rate_limiter)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TokenResponse:
    # Checked before the token is looked up, so a client that is over budget
    # cannot use the endpoint to probe which token values exist.
    try:
        await limiter.check_refresh(
            refresh_token=payload.refresh_token,
            client_ip=_client_ip(request),
        )
    except RateLimitExceededError as exc:
        raise api_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "rate_limited",
            "Too many refresh attempts. Try again shortly.",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc

    user, pair = await service.rotate(payload.refresh_token)
    memberships = await service.load_memberships(user)
    await session.commit()

    return TokenResponse(
        access_token=pair.access_token,
        refresh_token=pair.refresh_token,
        token_type=pair.token_type,
        expires_in=pair.expires_in_seconds,
        user=UserSummary.model_validate(user),
        memberships=_membership_summaries(memberships),
        is_platform_operator=is_operator_email(request.app.state.settings, user.email),
    )


@router.post(
    "/auth/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke the presented refresh token's family",
)
async def logout(
    payload: LogoutRequest,
    service: Annotated[AuthService, Depends(_auth_service)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    # Deliberately does not report whether the token was already invalid:
    # logging out is idempotent and should not be a token-validity oracle.
    await service.logout(payload.refresh_token)
    await session.commit()


@router.post(
    "/auth/change-password",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Change the caller's password and end every other session",
)
async def change_password(
    payload: ChangePasswordRequest,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    service: Annotated[AuthService, Depends(_auth_service)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    await service.change_password(
        current_user,
        current=payload.current_password,
        replacement=payload.new_password,
    )
    await session.commit()


@router.get("/me", response_model=MeResponse, summary="The caller and their memberships")
async def me(
    request: Request,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    service: Annotated[AuthService, Depends(_auth_service)],
) -> MeResponse:
    memberships = await service.load_memberships(current_user)
    return MeResponse(
        user=UserSummary.model_validate(current_user),
        memberships=_membership_summaries(memberships),
        is_platform_operator=is_platform_operator(request.app.state.settings, current_user),
    )


@router.get(
    "/me/permissions",
    response_model=ResolvedPermissions,
    summary="Resolved capabilities for one workspace",
)
async def my_permissions(
    workspace_id: Annotated[uuid.UUID, Query(description="Workspace to resolve against")],
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[AuthService, Depends(_auth_service)],
) -> ResolvedPermissions:
    """What the frontend builds its UI from.

    Not a member of that workspace? 404, same as any other cross-workspace
    read — answering "you have no permissions there" would confirm it exists.
    """
    memberships = await service.load_memberships(current_user)
    membership = next((m for m in memberships if m.workspace_id == workspace_id), None)
    if membership is None or not membership.is_active:
        raise not_found("Workspace")

    visible = await resolve_visible_membership_ids(
        session,
        workspace_id=workspace_id,
        membership_id=membership.id,
    )
    capabilities = {
        group: {name: bool(value) for name, value in flags.items()}
        for group, flags in membership.template.capabilities.items()
        if isinstance(flags, dict)
    }
    sees_all = any(flags.get("admin_access") for flags in capabilities.values())

    return ResolvedPermissions(
        workspace_id=workspace_id,
        membership_id=membership.id,
        template_id=membership.template_id,
        template_name=membership.template.name,
        capabilities=capabilities,
        visible_membership_ids=sorted(visible),
        sees_all_members=sees_all,
    )


#: Purpose -> (subject, opening sentence). An unknown purpose falls back to
#: RESET's wording, which is the one that promises the least.
_CREDENTIAL_WORDING: dict[str, tuple[str, str]] = {
    TokenPurpose.INVITE: (
        "You have been invited to a workspace",
        "Somebody has invited you to a workspace. ",
    ),
    TokenPurpose.RESET: (
        "Set a new password",
        "Somebody asked to reset the password for this address. ",
    ),
}


async def send_signup_code(request: Request, *, started: StartedSignup) -> None:
    """Mail the six-digit code. Best effort — never fails the caller.

    Two different messages, and which one is sent is the one thing about the
    address that leaves this server:

    - a pending signup gets the code
    - an address that already has an account gets told somebody tried to sign
      up with it, and is pointed at signing in or resetting

    The second is not a courtesy. The only person who learns anything here is
    the one who already owns the mailbox, and what they learn is that their
    address was typed into a signup form — which is theirs to know. The caller
    who filled in the form is told nothing either way: the response body is
    identical, so the mail, or its absence, is the only signal.

    Never fails the request. A signup that 500s because an SMTP server was
    briefly unreachable is a signup whose row exists and whose owner was told
    it did not.
    """
    settings = request.app.state.settings
    sender = getattr(request.app.state, "email_sender", None) or build_sender(settings)
    sign_in = f"{settings.app_base_url.rstrip('/')}/login"

    if started.address_in_use:
        subject = "Somebody tried to sign up with your address"
        lines = [
            "Hello,",
            "",
            "Someone filled in the signup form with this address, which already "
            "has an account. No new account was created and nothing has changed.",
            "",
            f"If that was you, sign in instead: {sign_in}",
            "If you have forgotten your password, use the 'Forgotten your password?' link there.",
            "",
            "If it was not you, you can ignore this — whoever typed it cannot "
            "see your account or get into it.",
            "",
        ]
    else:
        subject = "Your code to finish creating your workspace"
        lines = [
            f"Hello {started.full_name},",
            "",
            "Your confirmation code is:",
            "",
            f"    {started.code}",
            "",
            f"Enter it on the signup page. It expires in about "
            f"{_minutes_until(started.expires_at)} minutes, and works once.",
            "",
            "If you did not ask to create a workspace, you can ignore this — "
            "nothing was created and nothing will be.",
            "",
        ]

    try:
        await sender.send(Outgoing(to=(started.email,), subject=subject, body="\n".join(lines)))
    except Exception:
        logger.exception("signup_code_email.failed")


def _minutes_until(moment: dt.datetime | None) -> int:
    """Whole minutes from now, never less than one.

    "expires in 0 minutes" reads as already dead, on a code that still works.
    """
    if moment is None:  # pragma: no cover - only the in-use branch, which omits it
        return 1
    seconds = (moment - dt.datetime.now(dt.UTC)).total_seconds()
    return max(int(seconds // 60), 1)


async def send_credential_email(
    request: Request,
    *,
    user: User,
    issued: IssuedResetToken,
) -> None:
    """Mail the link. Best effort — never fails the caller.

    With no SMTP host configured the sender records instead of delivering, so
    local runs and tests can assert on it without anything reaching a real
    address. See `services/email.py`.
    """
    settings = request.app.state.settings
    sender = getattr(request.app.state, "email_sender", None) or build_sender(settings)

    link = f"{settings.app_base_url.rstrip('/')}/set-password?token={issued.token}"
    hours = int((issued.expires_at - dt.datetime.now(dt.UTC)).total_seconds() // 3600)

    # Three purposes, three things that actually happened. Telling a
    # self-signed-up founder that "somebody asked to reset the password for
    # this address" would read as an intrusion, on the one mail whose whole
    # job is to look trustworthy enough to click.
    subject, opening = _CREDENTIAL_WORDING.get(
        issued.purpose, _CREDENTIAL_WORDING[TokenPurpose.RESET]
    )

    try:
        await sender.send(
            Outgoing(
                to=(user.email,),
                subject=subject,
                body=(
                    f"Hello {user.full_name},\n\n"
                    + opening
                    + f"Use this link to choose a password:\n\n{link}\n\n"
                    f"It works once, and expires in about {max(hours, 1)} hours.\n\n"
                    "If you were not expecting this, you can ignore it — "
                    "nothing changes until the link is used.\n"
                ),
            )
        )
    except Exception:
        logger.exception("credential_email.failed", extra={"user": str(user.id)})


@router.post(
    "/auth/password-reset/request",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Ask for a set-password link",
)
async def request_password_reset(
    payload: PasswordResetRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, str]:
    """Always answers the same, whether or not the address exists.

    Anything else turns this into a membership oracle: a prober works through a
    list of addresses and learns which ones have accounts. For a B2B product
    "does this company use this tool" is itself commercially interesting, so the
    answer is identical either way and the mail — or its absence — is the only
    difference.
    """
    service = CredentialService(session)
    user = await service.find_user(str(payload.email))

    if user is not None and user.is_active:
        issued = await service.issue(user=user, purpose=TokenPurpose.RESET)
        await session.commit()
        await send_credential_email(request, user=user, issued=issued)

    return {
        "status": "accepted",
        "message": "If that address has an account, a link is on its way.",
    }


@router.post(
    "/auth/password-reset/confirm",
    status_code=status.HTTP_200_OK,
    summary="Redeem a link and set a password",
)
async def confirm_password_reset(
    payload: PasswordResetConfirm,
    hasher: Annotated[PasswordHasherService, Depends(get_password_hasher)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, str]:
    """Spend the token, set the password, and end every existing session.

    Somebody resetting a password is very often somebody who believes their
    account is compromised; leaving their other sessions live would make the
    reset theatre.
    """
    service = CredentialService(session)
    await service.redeem(token=payload.token, password_hash=hasher.hash(payload.new_password))
    await session.commit()
    return {"status": "ok", "message": "Password set. Sign in with it."}
