"""Spec A7: the `warden` command line."""

import re
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

import evidence_warden.cli as cli
from evidence_warden.config import get_settings
from evidence_warden.doctor import CheckResult
from evidence_warden.index.search import SearchError

runner = CliRunner()

# Typer forces colour when GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS is set, and the escape codes
# can split a word like `--live` in two. Compare plain text only.
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def plain(output: str) -> str:
    return _ANSI.sub("", output)


def test_help_lists_doctor() -> None:
    result = runner.invoke(cli.app, ["--help"])
    assert result.exit_code == 0
    assert "doctor" in plain(result.output)


def test_doctor_help_explains_live() -> None:
    result = runner.invoke(cli.app, ["doctor", "--help"])
    assert result.exit_code == 0
    assert "--live" in plain(result.output)


@pytest.mark.parametrize(("ok", "exit_code", "word"), [(True, 0, "PASS"), (False, 1, "FAIL")])
def test_doctor_exit_code_follows_the_checks(
    monkeypatch: pytest.MonkeyPatch, ok: bool, exit_code: int, word: str
) -> None:
    monkeypatch.setattr(cli, "run_doctor", lambda *_, **__: [CheckResult("proxy", ok, "detail")])
    result = runner.invoke(cli.app, ["doctor"])
    assert result.exit_code == exit_code
    assert f"{word}  proxy" in plain(result.output)


# ------------------------------------------------------------------------------- M1 (B10)


def test_index_help_explains_the_commit_option() -> None:
    result = runner.invoke(cli.app, ["index", "--help"])
    assert result.exit_code == 0
    text = plain(result.output)
    assert "--commit" in text
    assert "evals/repos.toml" in text


def test_search_help_lists_its_options() -> None:
    result = runner.invoke(cli.app, ["search", "--help"])
    assert result.exit_code == 0
    assert "--expand" in plain(result.output)


def test_search_on_an_unindexed_repo_fails_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    def not_indexed(*_: object, **__: object) -> None:
        raise SearchError("'a/b' is not indexed: run `warden index a/b` first")

    monkeypatch.setattr(cli, "get_engine", lambda *_: None)
    monkeypatch.setattr(cli, "require_schema", lambda *_: None)
    monkeypatch.setattr(cli, "_embedder", lambda *_: SimpleNamespace(model="m"))
    monkeypatch.setattr(cli, "run_search", not_indexed)
    result = runner.invoke(cli.app, ["search", "a/b", "anything"])
    assert result.exit_code == 1
    assert "not indexed" in plain(result.output)
    assert "Traceback" not in result.output


def test_index_failure_is_reported_without_a_traceback(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: object, **__: object) -> None:
        raise ValueError("not a public GitHub repository: 'x' (use owner/name)")

    monkeypatch.setattr(cli, "get_engine", lambda *_: None)
    monkeypatch.setattr(cli, "_embedder", lambda *_: None)
    monkeypatch.setattr(cli, "index_repository", broken)
    result = runner.invoke(cli.app, ["index", "x"])
    assert result.exit_code == 1
    assert "index failed: ValueError" in plain(result.output)


def test_migrate_upgrades_the_configured_database(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(cli, "upgrade", seen.append)
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://u:p@db.test:5432/x"
    )  # pragma: allowlist secret
    get_settings.cache_clear()
    try:
        result = runner.invoke(cli.app, ["migrate"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 0
    assert seen == ["postgresql://u:p@db.test:5432/x"]  # pragma: allowlist secret
