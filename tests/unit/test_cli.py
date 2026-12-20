"""Spec A7: the `warden` command line."""

import re

import pytest
from typer.testing import CliRunner

import evidence_warden.cli as cli
from evidence_warden.doctor import CheckResult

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
