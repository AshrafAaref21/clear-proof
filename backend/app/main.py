from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from redis.asyncio import Redis

from app.api.health import router as health_router
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db.engine import create_engine


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.log_level)
    app.state.engine = create_engine(settings.database_url)
    app.state.redis = Redis.from_url(settings.redis_url)
    try:
        yield
    finally:
        await app.state.engine.dispose()
        await app.state.redis.aclose()


def create_app() -> FastAPI:
    app = FastAPI(title="ClearProof API", version="0.1.0", lifespan=lifespan)
    app.include_router(health_router, prefix="/api/v1")
    return app


app = create_app()
