from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: Literal["dev", "test", "prod"] = "dev"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    database_url: str = (
        "postgresql+asyncpg://clearproof_app:clearproof_app@localhost:5432/clearproof"
    )
    migration_database_url: str = (
        "postgresql+asyncpg://clearproof:clearproof@localhost:5432/clearproof"
    )
    provisioner_database_url: str = (
        "postgresql+asyncpg://clearproof_provisioner:clearproof_provisioner"
        "@localhost:5432/clearproof"
    )
    app_db_password: SecretStr = SecretStr("clearproof_app")
    provisioner_db_password: SecretStr = SecretStr("clearproof_provisioner")
    jwt_signing_key: SecretStr | None = None
    auth_registration_limit: int = Field(default=5, gt=0)
    auth_registration_window_seconds: int = Field(default=900, gt=0)
    auth_login_limit: int = Field(default=10, gt=0)
    auth_login_window_seconds: int = Field(default=900, gt=0)
    document_upload_limit: int = Field(default=20, gt=0)
    document_upload_window_seconds: int = Field(default=60, gt=0)
    smtp_host: str = "localhost"
    smtp_port: int = Field(default=1025, ge=1, le=65535)
    email_from: str = "no-reply@clearproof.local"
    client_base_url: str = "http://localhost:5173"
    redis_url: str = "redis://localhost:6379/0"
    rabbitmq_url: str = "amqp://clearproof:clearproof@localhost:5672//"
    otel_exporter_otlp_endpoint: str = "http://localhost:4318"
    storage_backend: Literal["local", "s3"] = "local"
    storage_local_root: Path = Path("./var/documents")
    storage_s3_bucket: str | None = None
    storage_s3_endpoint: str | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
