from fastapi import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import get_settings
from app.core.errors import problem_response
from app.core.rate_limit import RateLimitUnavailable, check_rate_limit

_AUTH_RATE_LIMIT_POLICIES = {
    ("POST", "/api/v1/auth/register"): "registration",
    ("POST", "/api/v1/auth/login"): "login",
}


class AuthRateLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        policy_name = _AUTH_RATE_LIMIT_POLICIES.get(
            (scope.get("method", ""), scope.get("path", ""))
        )
        if scope["type"] != "http" or policy_name is None:
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        client_ip = request.client.host if request.client is not None else "unknown"
        settings = get_settings()

        try:
            result = await check_rate_limit(
                request.app.state.redis,
                f"auth:{policy_name}:{client_ip}",
                limit=getattr(settings, f"auth_{policy_name}_limit"),
                window_seconds=getattr(settings, f"auth_{policy_name}_window_seconds"),
            )
        except RateLimitUnavailable:
            response: Response = problem_response(
                request,
                status=503,
                type="urn:clearproof:problem:auth-unavailable",
                title="Authentication temporarily unavailable",
                detail="Please try again later.",
            )
        else:
            if result.allowed:
                await self.app(scope, receive, send)
                return
            response = problem_response(
                request,
                status=429,
                type="urn:clearproof:problem:rate-limited",
                title="Too many requests",
                detail="Please try again later.",
                headers={"Retry-After": str(max(result.retry_after_seconds, 1))},
            )

        await response(scope, receive, send)
