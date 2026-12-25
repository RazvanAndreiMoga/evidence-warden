"""Settings, read from the environment and `.env` (template: `.env.example`).

Provider API keys are deliberately absent: in development only the LiteLLM proxy container
reads them (ADR-0002), so the application process never holds them. On the live site LiteLLM runs
in the process and reads them from the environment itself.
"""

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration. Defaults match `.env.example` and the local Compose services."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: SecretStr = SecretStr(
        "postgresql://warden:warden@127.0.0.1:5432/warden"  # pragma: allowlist secret
    )
    litellm_proxy_url: str = "http://127.0.0.1:4000"
    litellm_master_key: SecretStr = SecretStr("sk-change-me")  # pragma: allowlist secret
    langfuse_public_key: str = ""
    langfuse_secret_key: SecretStr = SecretStr("")
    langfuse_host: str = "https://cloud.langfuse.com"
    usd_per_eur: float = 1.0855
    """For cost reports: providers bill in USD. ECB reference rate of 10 December 2026."""

    # The live site (docs/specs/m7-ui-deploy.md).
    model_mode: Literal["proxy", "sdk"] = "proxy"
    """`sdk` runs LiteLLM in this process, without the proxy."""
    litellm_config: str = "infra/litellm/config.yaml"
    origin_key: SecretStr = SecretStr("")
    """CloudFront sends it with every request; it also keys the visitor hashes."""
    day_cap_usd: float = 0.70
    month_cap_usd: float = 21.0


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """The process-wide settings, read once."""
    return Settings()
