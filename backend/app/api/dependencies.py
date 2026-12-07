from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ApiProblem
from app.core.policy import Action, Principal, can
from app.core.tokens import InvalidAccessToken, decode_access_token
from app.db.session import set_tenant_context, set_user_context
from app.models.identity import User
from app.models.organizations import Membership

_bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class AuthenticatedContext:
    session: AsyncSession
    principal: Principal


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with session_factory() as session:
        yield session


async def get_authenticated_context(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)],
) -> AsyncIterator[AuthenticatedContext]:
    if credentials is None:
        raise ApiProblem(
            status=401,
            type="urn:clearproof:problem:invalid-access-token",
            title="Unauthorized",
            detail="A valid access token is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        claims = decode_access_token(credentials.credentials)
    except InvalidAccessToken as error:
        raise ApiProblem(
            status=401,
            type="urn:clearproof:problem:invalid-access-token",
            title="Unauthorized",
            detail="A valid access token is required.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from error

    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with session_factory() as session, session.begin():
        await set_user_context(session, claims.user_id)
        user = await session.scalar(select(User).where(User.id == claims.user_id))
        if user is None or user.session_version != claims.session_version:
            raise ApiProblem(
                status=401,
                type="urn:clearproof:problem:invalid-access-token",
                title="Unauthorized",
                detail="A valid access token is required.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        membership = await session.scalar(select(Membership).where(Membership.user_id == user.id))
        if membership is not None and membership.is_active:
            await set_tenant_context(session, membership.organization_id)

        yield AuthenticatedContext(
            session=session,
            principal=Principal(
                user_id=user.id,
                is_platform_staff=user.is_platform_staff,
                organization_id=(
                    membership.organization_id
                    if membership is not None and membership.is_active
                    else None
                ),
                membership_role=(membership.role if membership is not None else None),
                membership_active=(membership.is_active if membership is not None else False),
                can_archive=(membership.can_archive if membership is not None else False),
            ),
        )


def require_action(
    action: Action,
) -> Callable[..., Awaitable[AuthenticatedContext]]:
    async def dependency(
        context: Annotated[
            AuthenticatedContext,
            Depends(get_authenticated_context, scope="function"),
        ],
    ) -> AuthenticatedContext:
        if not can(context.principal, action):
            raise ApiProblem(
                status=403,
                type="urn:clearproof:problem:forbidden",
                title="Forbidden",
                detail="You are not allowed to perform this action.",
            )
        return context

    setattr(dependency, "clearproof_action", action)  # noqa: B010
    return dependency


async def get_document_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)],
) -> Principal:
    async with asynccontextmanager(get_authenticated_context)(request, credentials) as context:
        return context.principal


def document_action(action: Action) -> Callable[..., Awaitable[Principal]]:
    async def dependency(
        principal: Annotated[Principal, Depends(get_document_principal)],
    ) -> Principal:
        if not principal.membership_active or principal.organization_id is None:
            raise ApiProblem(status=403, type="urn:clearproof:problem:forbidden", title="Forbidden")
        return principal

    setattr(dependency, "clearproof_action", action)  # noqa: B010
    return dependency
