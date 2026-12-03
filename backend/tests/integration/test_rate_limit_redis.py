import asyncio
from uuid import uuid4

from app.core.rate_limit import check_rate_limit
from app.db.redis import create_redis_client


async def test_rate_limit_enforces_and_expires_a_real_redis_window(
    redis_url: str,
) -> None:
    client = create_redis_client(redis_url)
    key = f"integration:{uuid4()}"
    window_seconds = 2
    try:
        first = await check_rate_limit(client, key, limit=2, window_seconds=window_seconds)
        second = await check_rate_limit(client, key, limit=2, window_seconds=window_seconds)
        third = await check_rate_limit(client, key, limit=2, window_seconds=window_seconds)

        assert first.allowed
        assert second.allowed
        assert not third.allowed
        assert 0 < third.retry_after_seconds <= window_seconds

        for _ in range(window_seconds * 20):
            if await client.exists(f"rate-limit:{key}") == 0:
                break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("rate-limit counter did not expire")

        after_expiry = await check_rate_limit(client, key, limit=2, window_seconds=window_seconds)
        assert after_expiry.allowed
    finally:
        await client.aclose()
