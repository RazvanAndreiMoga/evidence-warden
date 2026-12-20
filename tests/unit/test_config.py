"""Spec A1: settings come from the environment and `.env`; secrets stay hidden."""

from pathlib import Path

import pytest

from evidence_warden.config import Settings


def _read_env_file(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def _plain(value: object) -> str:
    getter = getattr(value, "get_secret_value", None)
    return str(getter() if getter else value)


@pytest.mark.usefixtures("clean_env")
def test_defaults_match_env_example(repo_root: Path) -> None:
    example = _read_env_file(repo_root / ".env.example")
    defaults = Settings(_env_file=None)
    for field in Settings.model_fields:
        assert field.upper() in example, f"{field.upper()} is missing from .env.example"
        assert _plain(getattr(defaults, field)) == example[field.upper()], field


@pytest.mark.usefixtures("clean_env")
def test_reads_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "LITELLM_PROXY_URL=http://proxy.example:4000\nLANGFUSE_SECRET_KEY=sk-lf-from-file\n",
        encoding="utf-8",
    )
    settings = Settings(_env_file=env_file)
    assert settings.litellm_proxy_url == "http://proxy.example:4000"
    assert settings.langfuse_secret_key.get_secret_value() == "sk-lf-from-file"


@pytest.mark.usefixtures("clean_env")
def test_environment_overrides_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("LITELLM_PROXY_URL=http://from-file:4000\n", encoding="utf-8")
    monkeypatch.setenv("LITELLM_PROXY_URL", "http://from-env:4000")
    assert Settings(_env_file=env_file).litellm_proxy_url == "http://from-env:4000"


def test_secrets_are_hidden(settings: Settings) -> None:
    shown = repr(settings) + str(settings)
    for secret in ("sk-test-master", "sk-lf-test", "postgresql://"):
        assert secret not in shown
