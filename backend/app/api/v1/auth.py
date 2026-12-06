from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_session
from app.core.config import get_settings
from app.core.errors import ApiProblem
from app.core.tokens import ACCESS_TOKEN_LIFETIME_SECONDS, create_access_token
from app.integrations.email import EmailDeliveryError, EmailSender, get_email_sender
from app.schemas.auth import (
    LoginRequest,
    LoginResponse,
    PasswordResetConfirmRequest,
    PasswordResetConfirmResponse,
    PasswordResetRequestRequest,
    PasswordResetRequestResponse,
    RegistrationRequest,
    RegistrationResponse,
)
from app.services.auth import REFRESH_TOKEN_LIFETIME_SECONDS, AuthService

router = APIRouter(prefix="/auth", tags=["auth"])
logger = structlog.get_logger(__name__)


def _delete_refresh_cookie(response: Response, *, secure: bool) -> str:
    response.delete_cookie(
        key="refresh_token",
        httponly=True,
        secure=secure,
        samesite="strict",
        path="/api/v1/auth",
    )
    return response.headers["set-cookie"]


@router.post("/register", status_code=202, response_model=RegistrationResponse)
async def register(
    payload: RegistrationRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RegistrationResponse:
    async with session.begin():
        auth_service = AuthService(session)
        await auth_service.register_user(
            email=str(payload.email),
            password=payload.password,
            first_name=payload.first_name,
            last_name=payload.last_name,
        )

    return RegistrationResponse(
        message="If an account can be created, registration will proceed."
    )


@router.post("/login", response_model=LoginResponse)
async def login(
    payload: LoginRequest,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> LoginResponse:
    settings = get_settings()
    async with session.begin():
        auth_service = AuthService(session)
        authenticated_user = await auth_service.authenticate_user(
            email=str(payload.email),
            password=payload.password,
        )
        if authenticated_user is not None:
            refresh_session = await auth_service.create_refresh_session(
                authenticated_user.user_id
            )
            access_token = create_access_token(
                authenticated_user.user_id,
                authenticated_user.session_version,
                settings.jwt_signing_key,
            )

    if authenticated_user is None:
        raise ApiProblem(
            status=401,
            type="urn:clearproof:problem:invalid-credentials",
            title="Invalid credentials",
            detail="Email or password is incorrect.",
        )

    response.set_cookie(
        key="refresh_token",
        value=refresh_session.token,
        expires=refresh_session.expires_at,
        max_age=REFRESH_TOKEN_LIFETIME_SECONDS,
        httponly=True,
        secure=settings.app_env == "prod",
        samesite="strict",
        path="/api/v1/auth",
    )
    return LoginResponse(
        access_token=access_token,
        expires_in=ACCESS_TOKEN_LIFETIME_SECONDS,
    )


@router.post("/refresh", response_model=LoginResponse)
async def refresh(
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> LoginResponse:
    settings = get_settings()
    raw_refresh_token = request.cookies.get("refresh_token")
    if not raw_refresh_token:
        raise ApiProblem(
            status=401,
            type="urn:clearproof:problem:invalid-refresh-token",
            title="Invalid refresh token",
            detail="The refresh token is invalid or expired.",
            headers={
                "Set-Cookie": _delete_refresh_cookie(
                    Response(), secure=settings.app_env == "prod"
                )
            },
        )

    async with session.begin():
        auth_service = AuthService(session)
        rotated = await auth_service.rotate_refresh_session(raw_refresh_token)
        if rotated is not None:
            access_token = create_access_token(
                rotated.authenticated_user.user_id,
                rotated.authenticated_user.session_version,
                settings.jwt_signing_key,
            )

    if rotated is None:
        raise ApiProblem(
            status=401,
            type="urn:clearproof:problem:invalid-refresh-token",
            title="Invalid refresh token",
            detail="The refresh token is invalid or expired.",
            headers={
                "Set-Cookie": _delete_refresh_cookie(
                    Response(), secure=settings.app_env == "prod"
                )
            },
        )

    response.set_cookie(
        key="refresh_token",
        value=rotated.refresh_session.token,
        expires=rotated.refresh_session.expires_at,
        max_age=REFRESH_TOKEN_LIFETIME_SECONDS,
        httponly=True,
        secure=settings.app_env == "prod",
        samesite="strict",
        path="/api/v1/auth",
    )
    return LoginResponse(
        access_token=access_token,
        expires_in=ACCESS_TOKEN_LIFETIME_SECONDS,
    )


@router.post(
    "/password-reset/request",
    response_model=PasswordResetRequestResponse,
)
async def request_password_reset(
    payload: PasswordResetRequestRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    email_sender: Annotated[EmailSender, Depends(get_email_sender)],
) -> PasswordResetRequestResponse:
    try:
        async with session.begin():
            token = await AuthService(session).request_password_reset(
                email=str(payload.email)
            )
            if token is not None:
                await email_sender.send_password_reset(str(payload.email), token)
    except EmailDeliveryError:
        logger.warning("password_reset_delivery_failed")

    return PasswordResetRequestResponse(
        message="If an account exists, password reset instructions have been sent."
    )


@router.post(
    "/password-reset/confirm",
    response_model=PasswordResetConfirmResponse,
)
async def confirm_password_reset(
    payload: PasswordResetConfirmRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> PasswordResetConfirmResponse:
    async with session.begin():
        confirmed = await AuthService(session).confirm_password_reset(
            token=payload.token,
            password=payload.password,
        )

    if not confirmed:
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:invalid-password-reset-token",
            title="Invalid password reset token",
            detail="The password reset token is invalid, expired, or already used.",
        )

    return PasswordResetConfirmResponse(message="Password has been reset.")


@router.post("/logout", status_code=204)
async def logout(
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    raw_refresh_token = request.cookies.get("refresh_token")
    if raw_refresh_token:
        async with session.begin():
            await AuthService(session).logout(raw_refresh_token)

    response.delete_cookie(
        key="refresh_token",
        httponly=True,
        secure=get_settings().app_env == "prod",
        samesite="strict",
        path="/api/v1/auth",
    )
    response.status_code = 204
    return response
