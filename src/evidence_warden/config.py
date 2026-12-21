"""Settings, read from the environment and `.env` (template: `.env.example`).

Provider API keys are deliberately absent: in development only the LiteLLM proxy container
reads them (ADR-0002), so the application process never holds them.
"""

from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration. Defaults match `.env.example` and the local Compose services."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: SecretStr = SecretStr(
        "postgresql://warden:warden@localhost:5432/warden"  # pragma: allowlist secret
    )
    litellm_proxy_url: str = "http://localhost:4000"
    litellm_master_key: SecretStr = SecretStr("sk-change-me")  # pragma: allowlist secret
    langfuse_public_key: str = ""
    langfuse_secret_key: SecretStr = SecretStr("")
    langfuse_host: str = "https://cloud.langfuse.com"
    usd_per_eur: float = 1.0855
    """For cost reports: providers bill in USD. ECB reference rate of 10 December 2026."""


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """The process-wide settings, read once."""
    return Settings()
