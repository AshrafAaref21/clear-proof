from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: Literal["dev", "test", "prod"] = "dev"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    database_url: str = (
        "postgresql+asyncpg://clearproof:clearproof@localhost:5432/clearproof"
    )
    redis_url: str = "redis://localhost:6379/0"
    rabbitmq_url: str = "amqp://clearproof:clearproof@localhost:5672//"
    otel_exporter_otlp_endpoint: str = "http://localhost:4318"


@lru_cache
def get_settings() -> Settings:
    return Settings()
