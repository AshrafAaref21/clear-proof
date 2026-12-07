from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.health import router as health_router
from app.api.middleware import AuthRateLimitMiddleware
from app.api.v1.audit import router as audit_router
from app.api.v1.auth import router as auth_router
from app.api.v1.documents import router as documents_router
from app.api.v1.organizations import (
    invitations_router,
)
from app.api.v1.organizations import (
    router as organizations_router,
)
from app.api.v1.requirements import router as requirements_router
from app.api.v1.vendors import router as vendors_router
from app.core.config import get_settings
from app.core.errors import install_problem_handlers
from app.core.logging import configure_logging
from app.db.engine import create_engine
from app.db.redis import create_redis_client


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.log_level)
    app.state.engine = create_engine(settings.database_url)
    app.state.session_factory = async_sessionmaker(app.state.engine, expire_on_commit=False)
    app.state.redis = create_redis_client(settings.redis_url)
    try:
        yield
    finally:
        await app.state.engine.dispose()
        await app.state.redis.aclose()


def create_app() -> FastAPI:
    app = FastAPI(title="ClearProof API", version="0.1.0", lifespan=lifespan)
    app.add_middleware(AuthRateLimitMiddleware)
    install_problem_handlers(app)
    app.include_router(health_router, prefix="/api/v1")
    app.include_router(auth_router, prefix="/api/v1")
    app.include_router(documents_router, prefix="/api/v1")
    app.include_router(audit_router, prefix="/api/v1")
    app.include_router(requirements_router, prefix="/api/v1")
    app.include_router(vendors_router, prefix="/api/v1")
    app.include_router(organizations_router, prefix="/api/v1")
    app.include_router(invitations_router, prefix="/api/v1")
    return app


app = create_app()
