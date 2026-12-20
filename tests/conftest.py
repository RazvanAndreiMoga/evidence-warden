"""Shared fixtures. Unit tests never read the developer's `.env` and never touch the network."""

import os
from pathlib import Path

import pytest

# Same pinning as evidence_warden.llm, set before any test module imports litellm.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

from evidence_warden.config import Settings

SETTINGS_ENV = tuple(name.upper() for name in Settings.model_fields)


@pytest.fixture
def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove every settings variable from the environment, so only defaults apply."""
    for name in SETTINGS_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def settings(clean_env: None) -> Settings:
    """Settings pointing at fake hosts, independent of any local `.env`."""
    return Settings(
        _env_file=None,
        litellm_proxy_url="http://proxy.test:4000",
        litellm_master_key="sk-test-master",  # pragma: allowlist secret
        langfuse_public_key="pk-lf-test",
        langfuse_secret_key="sk-lf-test",  # pragma: allowlist secret
        langfuse_host="https://langfuse.test",
    )
