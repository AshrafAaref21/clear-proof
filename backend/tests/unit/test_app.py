from fastapi import HTTPException
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel

from app.core.config import Settings
from app.core.errors import ApiProblem
from app.core.logging import redact_sensitive
from app.core.policy import Action
from app.db.redis import create_redis_client
from app.integrations.email import SMTPEmailSender
from app.main import create_app


def test_every_m1_mutation_route_declares_a_named_action() -> None:
    app = create_app()
    protected_prefixes = (
        "/api/v1/orgs",
        "/api/v1/invitations",
        "/api/v1/audit-events",
    )

    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.path.startswith(protected_prefixes):
            continue
        if route.path == "/api/v1/invitations/accept":
            continue

        dependency_actions = []

        def collect(dependencies, actions: list[object]) -> None:
            for dependency in dependencies:
                action = getattr(dependency.call, "clearproof_action", None)
                if action is not None:
                    actions.append(action)
                collect(dependency.dependencies, actions)

        collect(route.dependant.dependencies, dependency_actions)
        assert dependency_actions, f"Missing named action: {route.methods} {route.path}"


def test_document_routes_declare_approved_actions_and_multipart_contracts() -> None:
    from app.api.v1.documents import router as document_router

    app = create_app()
    expected = {
        ("POST", "/api/v1/vendors/{vendor_id}/documents"): Action.DOCUMENTS_UPLOAD,
        ("POST", "/api/v1/documents/{document_id}/versions"): Action.DOCUMENTS_UPLOAD,
        ("GET", "/api/v1/documents/{document_id}"): Action.DOCUMENTS_VIEW,
        ("GET", "/api/v1/documents/{document_id}/versions"): Action.DOCUMENTS_VIEW,
        (
            "GET",
            "/api/v1/document-versions/{version_id}/download",
        ): Action.DOCUMENTS_VIEW,
        (
            "POST",
            "/api/v1/document-versions/{version_id}/archive",
        ): Action.DOCUMENTS_ARCHIVE,
    }
    found = {}
    for route in document_router.routes:
        if not isinstance(route, APIRoute):
            continue
        for method in route.methods or set():
            key = (method, f"/api/v1{route.path}")
            if key not in expected:
                continue
            actions = []

            def collect(dependencies, collected_actions):
                for dependency in dependencies:
                    action = getattr(dependency.call, "clearproof_action", None)
                    if action is not None:
                        collected_actions.append(action)
                    collect(dependency.dependencies, collected_actions)

            collect(route.dependant.dependencies, actions)
            found[key] = actions
    assert found == {key: [action] for key, action in expected.items()}
    paths = app.openapi()["paths"]
    initial = paths["/api/v1/vendors/{vendor_id}/documents"]["post"]["requestBody"]
    replacement = paths["/api/v1/documents/{document_id}/versions"]["post"]["requestBody"]
    initial_schema = initial["content"]["multipart/form-data"]["schema"]
    replacement_schema = replacement["content"]["multipart/form-data"]["schema"]
    assert set(initial_schema["required"]) == {"file", "document_type"}
    assert replacement_schema["required"] == ["file"]
    assert initial_schema["properties"]["file"]["format"] == "binary"


def test_settings_defaults_are_dev_safe() -> None:
    settings = Settings(_env_file=None)
    assert settings.app_env == "dev"
    assert settings.log_level == "INFO"
    assert settings.document_upload_limit == 20
    assert settings.document_upload_window_seconds == 60


async def test_smtp_email_uses_configured_recipient_and_fragment_token(
    monkeypatch,
) -> None:
    from unittest.mock import MagicMock

    smtp = MagicMock()
    monkeypatch.setattr("app.integrations.email.smtplib.SMTP", lambda *args, **kwargs: smtp)
    await SMTPEmailSender().send_invitation("recipient@example.com", "test-token")
    message = smtp.__enter__.return_value.send_message.call_args.args[0]
    assert message["To"] == "recipient@example.com"
    assert "/invitations/accept#token=test-token" in message.get_content()


def test_redaction_removes_document_content() -> None:
    event = {
        "event": "parsed",
        "excerpt": "secret clause",
        "text": "full doc",
        "page": 3,
    }
    result = redact_sensitive(None, "info", event)
    assert result["excerpt"] == "[redacted]"
    assert result["text"] == "[redacted]"
    assert result["page"] == 3


async def test_redis_client_factory_uses_configured_database() -> None:
    client = create_redis_client("redis://localhost:6379/2")
    try:
        assert client.connection_pool.connection_kwargs["db"] == 2
    finally:
        await client.aclose()


async def test_liveness_returns_ok() -> None:
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/v1/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_readiness_returns_503_without_database() -> None:
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/v1/health/ready")
    assert response.status_code == 503
    assert response.json()["database"] == "unavailable"


async def test_api_problem_uses_rfc9457_content_and_preserves_headers() -> None:
    app = create_app()

    async def raise_problem() -> None:
        raise ApiProblem(
            status=429,
            type="urn:clearproof:problem:rate-limited",
            title="Too many requests",
            detail="Try again later.",
            headers={"Retry-After": "30"},
        )

    app.add_api_route("/test-problem", raise_problem)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/test-problem")

    assert response.status_code == 429
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["retry-after"] == "30"
    assert response.json() == {
        "type": "urn:clearproof:problem:rate-limited",
        "title": "Too many requests",
        "status": 429,
        "instance": "/test-problem",
        "detail": "Try again later.",
    }


async def test_api_problem_includes_safe_extensions() -> None:
    app = create_app()

    async def raise_problem() -> None:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:duplicate",
            title="Duplicate",
            extensions={
                "confirm_duplicate": True,
                "versions": [{"version_id": "example"}],
            },
        )

    app.add_api_route("/test-extensions", raise_problem)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/test-extensions")
    assert response.status_code == 409
    assert response.json()["confirm_duplicate"] is True
    assert response.json()["versions"] == [{"version_id": "example"}]


async def test_request_validation_problem_does_not_echo_input() -> None:
    class Payload(BaseModel):
        count: int

    app = create_app()

    async def accept_payload(payload: Payload) -> dict[str, int]:
        return {"count": payload.count}

    app.add_api_route("/test-validation", accept_payload, methods=["POST"])
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/test-validation", json={"count": "sensitive"})

    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["type"] == "urn:clearproof:problem:invalid-request"
    assert "sensitive" not in response.text


async def test_http_exception_is_converted_to_problem_details() -> None:
    app = create_app()

    async def raise_http_error() -> None:
        raise HTTPException(status_code=404, detail="Not found")

    app.add_api_route("/test-not-found", raise_http_error)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/test-not-found")

    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["title"] == "Not found"


async def test_unhandled_exception_is_logged_safely_and_returns_generic_problem(
    monkeypatch,
) -> None:
    from app.core import errors

    log_entries: list[tuple[str, dict[str, str]]] = []

    class CapturingLogger:
        def error(self, event: str, **fields: str) -> None:
            log_entries.append((event, fields))

    monkeypatch.setattr(errors, "logger", CapturingLogger())
    app = create_app()

    async def raise_unexpected_error() -> None:
        raise RuntimeError("sensitive exception detail")

    app.add_api_route("/test-error", raise_unexpected_error)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/test-error")

    assert response.status_code == 500
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "urn:clearproof:problem:internal-error",
        "title": "Internal server error",
        "status": 500,
        "instance": "/test-error",
        "detail": "An unexpected error occurred.",
    }
    assert "sensitive exception detail" not in response.text
    assert log_entries == [
        (
            "unhandled_api_exception",
            {
                "method": "GET",
                "path": "/test-error",
                "exception_type": "RuntimeError",
            },
        )
    ]
