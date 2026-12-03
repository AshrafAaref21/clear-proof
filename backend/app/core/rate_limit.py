from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError

_INCREMENT_WITH_EXPIRY = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return {count, redis.call('TTL', KEYS[1])}
"""


class RateLimitUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    retry_after_seconds: int


async def check_rate_limit(
    redis: Redis,
    key: str,
    *,
    limit: int,
    window_seconds: int,
) -> RateLimitResult:
    if not key:
        raise ValueError("key must not be empty")
    if limit < 1:
        raise ValueError("limit must be positive")
    if window_seconds < 1:
        raise ValueError("window_seconds must be positive")

    try:
        count, ttl = await redis.eval(
            _INCREMENT_WITH_EXPIRY,
            1,
            f"rate-limit:{key}",
            window_seconds,
        )
    except RedisError as error:
        raise RateLimitUnavailable("Authentication rate limiter is unavailable") from error

    return RateLimitResult(
        allowed=count <= limit,
        retry_after_seconds=max(ttl, 0),
    )
