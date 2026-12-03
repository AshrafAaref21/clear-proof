from typing import Any

import pytest
from redis.exceptions import RedisError

from app.core.rate_limit import RateLimitUnavailable, check_rate_limit


class RedisStub:
    def __init__(self, result: tuple[int, int] | None = None) -> None:
        self.result = result
        self.calls: list[tuple[str, int, tuple[Any, ...]]] = []

    async def eval(self, script: str, numkeys: int, *args: Any) -> tuple[int, int]:
        self.calls.append((script, numkeys, args))
        if self.result is None:
            raise RedisError("connection unavailable")
        return self.result


async def test_rate_limit_allows_requests_under_the_limit() -> None:
    redis = RedisStub((3, 42))

    result = await check_rate_limit(redis, "auth:register:127.0.0.1", limit=5, window_seconds=60)

    assert result.allowed
    assert result.retry_after_seconds == 42
    assert redis.calls[0][1:] == (1, ("rate-limit:auth:register:127.0.0.1", 60))


async def test_rate_limit_denies_requests_over_the_limit() -> None:
    result = await check_rate_limit(
        RedisStub((6, 17)), "auth:login:127.0.0.1", limit=5, window_seconds=60
    )

    assert not result.allowed
    assert result.retry_after_seconds == 17


async def test_rate_limit_fails_closed_when_redis_is_unavailable() -> None:
    with pytest.raises(RateLimitUnavailable):
        await check_rate_limit(RedisStub(), "auth:login:127.0.0.1", limit=5, window_seconds=60)


@pytest.mark.parametrize(
    ("key", "limit", "window_seconds"),
    [("", 1, 60), ("auth:test", 0, 60), ("auth:test", 1, 0)],
)
async def test_rate_limit_rejects_invalid_configuration(
    key: str, limit: int, window_seconds: int
) -> None:
    redis = RedisStub((1, 60))

    with pytest.raises(ValueError):
        await check_rate_limit(redis, key, limit=limit, window_seconds=window_seconds)

    assert not redis.calls
