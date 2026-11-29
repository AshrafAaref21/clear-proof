from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.logging import redact_sensitive
from app.main import create_app


def test_settings_defaults_are_dev_safe() -> None:
    settings = Settings(_env_file=None)
    assert settings.app_env == "dev"
    assert settings.log_level == "INFO"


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
