from collections.abc import Mapping

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = structlog.get_logger(__name__)


class ApiProblem(Exception):
    def __init__(
        self,
        *,
        status: int,
        type: str,
        title: str,
        detail: str | None = None,
        headers: Mapping[str, str] | None = None,
        extensions: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(detail or title)
        self.status = status
        self.type = type
        self.title = title
        self.detail = detail
        self.headers = headers
        self.extensions = extensions


def problem_response(
    request: Request,
    *,
    status: int,
    type: str,
    title: str,
    detail: str | None = None,
    headers: Mapping[str, str] | None = None,
    extensions: Mapping[str, object] | None = None,
) -> JSONResponse:
    body: dict[str, object] = {
        "type": type,
        "title": title,
        "status": status,
        "instance": request.url.path,
    }
    if detail is not None:
        body["detail"] = detail
    if extensions is not None:
        if {"type", "title", "status", "detail", "instance"} & extensions.keys():
            raise ValueError("Problem extensions cannot override standard fields")
        body.update(extensions)
    return JSONResponse(
        status_code=status,
        content=body,
        headers=dict(headers or {}),
        media_type="application/problem+json",
    )


def install_problem_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiProblem)
    async def api_problem_handler(request: Request, error: ApiProblem) -> JSONResponse:
        return problem_response(
            request,
            status=error.status,
            type=error.type,
            title=error.title,
            detail=error.detail,
            headers=error.headers,
            extensions=error.extensions,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(
        request: Request, error: StarletteHTTPException
    ) -> JSONResponse:
        title = str(error.detail) if isinstance(error.detail, str) else "HTTP error"
        return problem_response(
            request,
            status=error.status_code,
            type="about:blank",
            title=title,
            headers=error.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, error: RequestValidationError
    ) -> JSONResponse:
        return problem_response(
            request,
            status=422,
            type="urn:clearproof:problem:invalid-request",
            title="Request validation failed",
            detail="One or more request fields are invalid.",
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, error: Exception) -> JSONResponse:
        logger.error(
            "unhandled_api_exception",
            method=request.method,
            path=request.url.path,
            exception_type=type(error).__name__,
        )
        return problem_response(
            request,
            status=500,
            type="urn:clearproof:problem:internal-error",
            title="Internal server error",
            detail="An unexpected error occurred.",
        )
