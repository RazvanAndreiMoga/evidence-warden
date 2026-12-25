"""Spec A7: the `warden` command line."""

import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from typer.testing import CliRunner

import evidence_warden.cli as cli
from evidence_warden import cli_evals, llm
from evidence_warden.agents.pipeline import PageOutcome, WriteReport
from evidence_warden.agents.planner import PageSpec
from evidence_warden.agents.structured import RunRecord
from evidence_warden.agents.writer import PageResult
from evidence_warden.config import get_settings
from evidence_warden.db.session import SchemaMissingError
from evidence_warden.doctor import CheckResult
from evidence_warden.index import pipeline
from evidence_warden.index.search import SearchError

runner = CliRunner()

# Typer forces colour when GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS is set, and the escape codes
# can split a word like `--live` in two. Compare plain text only.
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def plain(output: str) -> str:
    return _ANSI.sub("", output)


def test_a_command_that_calls_no_model_starts_without_litellm() -> None:
    """Its import is most of the start on Windows (spec m8-launch, L4)."""
    code = "import sys, evidence_warden.cli; print('litellm' in sys.modules)"
    done = subprocess.run(  # noqa: S603 (our own interpreter and code)
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert done.stdout.strip() == "False"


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


# ------------------------------------------------------------------------------- M2 (C9)


@pytest.mark.parametrize(
    ("command", "options"),
    [
        ("write", ["--alias", "--effort", "--pages", "--plan-only", "--concurrency"]),
        ("render", ["--out"]),
        ("costs", []),
    ],
)
def test_m2_commands_have_help(command: str, options: list[str]) -> None:
    result = runner.invoke(cli.app, [command, "--help"])
    assert result.exit_code == 0
    text = plain(result.output)
    for option in options:
        assert option in text


def test_write_defaults_to_the_effort_measured_for_writer() -> None:
    text = plain(runner.invoke(cli.app, ["write", "--help"]).output)
    assert "[default: high]" in text


def test_write_only_offers_writer_aliases_and_efforts() -> None:
    text = plain(runner.invoke(cli.app, ["write", "--help"]).output)
    for word in ("writer", "cheap", "open", "low", "medium", "high"):
        assert word in text
    result = runner.invoke(cli.app, ["write", "a/b", "--alias", "judge"])
    assert result.exit_code != 0


def test_write_on_an_unindexed_repo_fails_before_any_model_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def not_indexed(*_: object, **__: object) -> None:
        raise SearchError("'a/b' is not indexed: run `warden index a/b` first")

    def no_model_calls(*_: object, **__: object) -> None:
        raise AssertionError("a model was called")

    monkeypatch.setattr(cli, "get_engine", lambda *_: None)
    monkeypatch.setattr(cli, "require_schema", lambda *_: None)
    monkeypatch.setattr(cli, "load_repo_view", not_indexed)
    monkeypatch.setattr(cli, "write_repository", no_model_calls)
    monkeypatch.setattr(llm, "alias_model", no_model_calls)
    monkeypatch.setattr(llm, "complete", no_model_calls)
    result = runner.invoke(cli.app, ["write", "a/b"])
    assert result.exit_code == 1
    assert "write failed: 'a/b' is not indexed" in plain(result.output)
    assert "Traceback" not in result.output


def test_render_and_costs_on_an_unindexed_repo_fail_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def not_indexed(*_: object, **__: object) -> None:
        raise SearchError("'a/b' is not indexed")

    monkeypatch.setattr(cli, "get_engine", lambda *_: None)
    monkeypatch.setattr(cli, "require_schema", lambda *_: None)
    monkeypatch.setattr(cli, "load_pages", not_indexed)
    monkeypatch.setattr(cli, "cost_report", not_indexed)
    for command in ("render", "costs"):
        result = runner.invoke(cli.app, [command, "a/b"])
        assert result.exit_code == 1
        assert f"{command} failed: 'a/b' is not indexed" in plain(result.output)


def test_write_reports_pages_and_totals_and_fails_when_a_page_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def spec(slug: str, position: int) -> PageSpec:
        return PageSpec(
            slug=slug, position=position, kind="module", title=slug, focus="f", paths=[], symbols=[]
        )

    def record(slug: str, cost: float) -> RunRecord:
        return RunRecord("draft", slug, "cheap", "m", "low", "v", 1, 1, 0, 0, cost, 1.0, "t", True)

    stats = {"claims_drafted": 4, "valid_location_at_draft": 4, "valid_at_draft": 2, "published": 3}
    good, bad = spec("a-page-with-a-rather-long-slug", 0), spec("broken", 1)
    report = WriteReport(
        "w" * 32,
        "o/n",
        "c" * 40,
        [good, bad],
        [
            PageOutcome(good, PageResult(good, "T", (), stats, "v")),
            PageOutcome(bad, None, "RuntimeError: boom"),
        ],
        [record(good.slug, 0.5), record(bad.slug, 0.25)],
    )
    monkeypatch.setattr(cli, "get_engine", lambda *_: None)
    monkeypatch.setattr(cli, "require_schema", lambda *_: None)
    monkeypatch.setattr(cli, "load_repo_view", lambda *_: SimpleNamespace(name="o/n"))
    monkeypatch.setattr(cli, "_embedder", lambda *_: None)
    monkeypatch.setattr(cli, "search_fn", lambda *_: None)
    monkeypatch.setattr(llm, "alias_model", lambda *_, **__: "anthropic/m")
    monkeypatch.setattr(cli, "write_repository", lambda *_, **__: report)
    result = runner.invoke(cli.app, ["write", "o/n", "--alias", "cheap", "--effort", "low"])
    text = plain(result.output)
    assert result.exit_code == 1
    assert "(cheap: anthropic/m, effort low)" in text
    assert "a-page-with-a-rather-long-slug     3/4     100%    50%      75%  $0.5000" in text
    assert "broken" in text
    assert "FAILED RuntimeError: boom  $0.2500" in text
    assert "total $0.7500 (EUR 0.6909) in 2 calls" in text


# ------------------------------------------------------------------------------- M3 (C9)


@pytest.mark.parametrize(
    ("command", "options"),
    [
        (["verify"], ["--alias", "--effort", "--pages", "--concurrency"]),
        (["calibration", "build"], ["--seed", "--per-repo", "--altered", "--effort"]),
        (["calibration", "label"], []),
        (["calibration", "run"], ["--alias", "--effort", "--concurrency"]),
        (["calibration", "report"], ["--alias", "--effort"]),
    ],
)
def test_m3_commands_have_help(command: list[str], options: list[str]) -> None:
    result = runner.invoke(cli.app, [*command, "--help"])
    assert result.exit_code == 0
    text = plain(result.output)
    for option in options:
        assert option in text


def test_verify_offers_only_the_verifier_and_cheap() -> None:
    result = runner.invoke(cli.app, ["verify", "a/b", "--alias", "writer"])
    assert result.exit_code != 0


class _NoPages:
    def __init__(self, *_: object) -> None:
        pass

    def page_slugs(self, repo_id: int | None) -> list[str]:
        return []


def _no_model_calls(*_: object, **__: object) -> None:
    raise AssertionError("a model was called")


def test_verify_without_pages_fails_before_any_model_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "get_engine", lambda *_: None)
    monkeypatch.setattr(cli, "require_schema", lambda *_: None)
    monkeypatch.setattr(cli, "load_repo_view", lambda *_: SimpleNamespace(name="a/b", repo_id=1))
    monkeypatch.setattr(cli, "DbVerifyStore", _NoPages)
    monkeypatch.setattr(cli, "verify_repository", _no_model_calls)
    monkeypatch.setattr(llm, "alias_model", _no_model_calls)
    monkeypatch.setattr(llm, "complete", _no_model_calls)
    result = runner.invoke(cli.app, ["verify", "a/b"])
    assert result.exit_code == 1
    assert "verify failed: VerifyError: a/b has no pages" in plain(result.output)
    assert "Traceback" not in result.output


def test_verify_with_cheap_prints_the_family_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "get_engine", lambda *_: None)
    monkeypatch.setattr(cli, "require_schema", lambda *_: None)
    monkeypatch.setattr(cli, "load_repo_view", lambda *_: SimpleNamespace(name="a/b", repo_id=1))
    monkeypatch.setattr(cli, "DbVerifyStore", _NoPages)
    result = runner.invoke(cli.app, ["verify", "a/b", "--alias", "cheap"])
    assert "from the writer's model family" in plain(result.output)


def test_calibration_build_refuses_to_replace_an_existing_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    existing = tmp_path / "set.jsonl"
    existing.write_text("{}\n")
    monkeypatch.setattr(cli, "SET_PATH", existing)
    monkeypatch.setattr(cli, "get_engine", lambda *_: None)
    monkeypatch.setattr(llm, "complete", _no_model_calls)
    result = runner.invoke(cli.app, ["calibration", "build"])
    assert result.exit_code == 1
    assert "delete it yourself" in plain(result.output)
    assert existing.read_text() == "{}\n"


def test_calibration_report_needs_a_saved_run_and_calls_no_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from evidence_warden.agents.schemas import Citation
    from evidence_warden.calibration.dataset import Item, write_items

    items = tmp_path / "set.jsonl"
    cites = (Citation(path="a.py", start=1, end=2),)
    write_items(items, [Item("cal-001", "a/b", "c" * 40, "p", "page", "claim", cites)])
    monkeypatch.setattr(cli, "SET_PATH", items)
    monkeypatch.setattr(cli, "LABELS_PATH", tmp_path / "labels.jsonl")
    monkeypatch.setattr(cli, "CALIBRATION_LABELS_DIR", tmp_path / "runs")
    monkeypatch.setattr(cli, "get_engine", lambda *_: None)
    monkeypatch.setattr(cli, "require_schema", lambda *_: None)
    monkeypatch.setattr(llm, "complete", _no_model_calls)
    result = runner.invoke(cli.app, ["calibration", "report", "--effort", "low"])
    assert result.exit_code == 1
    assert "verifier-low.jsonl does not exist" in plain(result.output)
    assert "warden calibration run --alias verifier --effort low" in plain(result.output)


# ------------------------------------------------------------------------------- M4 (A9)


def test_ask_has_help() -> None:
    result = runner.invoke(cli.app, ["ask", "--help"])
    assert result.exit_code == 0
    text = plain(result.output)
    for option in ["--alias", "--effort", "--json"]:
        assert option in text


def test_ask_on_an_unindexed_repo_fails_before_any_model_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def not_indexed(*_: object, **__: object) -> None:
        raise SearchError("'a/b' is not indexed: run `warden index a/b` first")

    monkeypatch.setattr(cli, "get_engine", lambda *_: None)
    monkeypatch.setattr(cli, "require_schema", lambda *_: None)
    monkeypatch.setattr(cli, "load_repo_view", not_indexed)
    monkeypatch.setattr(llm, "alias_model", _no_model_calls)
    monkeypatch.setattr(llm, "stream", _no_model_calls)
    result = runner.invoke(cli.app, ["ask", "a/b", "What is it?"])
    assert result.exit_code == 1
    assert "ask failed: 'a/b' is not indexed" in plain(result.output)
    assert "Traceback" not in result.output


@pytest.mark.parametrize(
    "command",
    [
        ["index", "a/b"],
        ["search", "a/b", "q"],
        ["write", "a/b"],
        ["verify", "a/b"],
        ["render", "a/b"],
        ["costs", "a/b"],
        ["rewrite", "a/b"],
        ["judge", "build"],
        ["judge", "label"],
        ["judge", "compare"],
        ["eval", "run"],
        ["eval", "ask"],
        ["eval", "record"],
        ["calibration", "label"],
        ["calibration", "run"],
        ["calibration", "report"],
        ["ask", "a/b", "q"],
        ["serve"],
        ["golden", "check"],
    ],
    ids=" ".join,
)
def test_an_outdated_database_stops_every_command_with_a_hint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: list[str]
) -> None:
    def outdated(*_: object) -> None:
        raise SchemaMissingError("this code needs 0004: run `make migrate` first")

    monkeypatch.setattr(cli, "get_engine", lambda *_: None)
    monkeypatch.setattr(cli, "require_schema", outdated)
    monkeypatch.setattr(pipeline, "require_schema", outdated)
    monkeypatch.setattr(cli_evals, "get_engine", lambda *_: None)
    monkeypatch.setattr(cli_evals, "require_schema", outdated)
    monkeypatch.setattr(cli_evals, "SET_PATH", tmp_path / "judge_set.jsonl")
    for name in ("stream", "complete", "embed"):
        monkeypatch.setattr(llm, name, _no_model_calls)
    monkeypatch.setattr(llm, "alias_model", lambda alias, **_: f"test/{alias}")
    result = runner.invoke(cli.app, command)
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)  # not a traceback
    text = " ".join(plain(result.output).split())
    assert "failed: " in text
    assert "run `make migrate` first" in text


@pytest.mark.parametrize("question", ["", "x" * 501])
def test_ask_refuses_an_empty_or_long_question_before_anything_else(
    monkeypatch: pytest.MonkeyPatch, question: str
) -> None:
    monkeypatch.setattr(cli, "get_engine", lambda *_: None)
    monkeypatch.setattr(cli, "require_schema", _no_model_calls)
    monkeypatch.setattr(llm, "stream", _no_model_calls)
    result = runner.invoke(cli.app, ["ask", "a/b", question])
    assert result.exit_code == 1
    assert "ask failed: the question" in plain(result.output)


@pytest.mark.parametrize(
    ("command", "words"),
    [
        (["mcp"], ["stdio", "python -m evidence_warden.mcp_server"]),
        (["serve"], ["--host", "--port", "--alias", "--effort", "127.0.0.1"]),
        (["golden", "check"], ["[repos]...", "against the index"]),
    ],
)
def test_m4_commands_have_help(command: list[str], words: list[str]) -> None:
    result = runner.invoke(cli.app, [*command, "--help"])
    assert result.exit_code == 0
    text = " ".join(plain(result.output).split())
    for word in words:
        assert word in text


def test_golden_check_reports_a_missing_file_before_the_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(cli, "golden_path", lambda name: tmp_path / "missing.jsonl")
    monkeypatch.setattr(cli, "get_engine", lambda *_: None)
    monkeypatch.setattr(cli, "require_schema", lambda *_: None)
    monkeypatch.setattr(cli, "check_index", lambda *_: [])
    result = runner.invoke(cli.app, ["golden", "check", "theskumar/python-dotenv"])
    assert result.exit_code == 1
    text = plain(result.output)
    assert "missing.jsonl does not exist" in text
    assert "golden check failed: 1 problems" in text


# ------------------------------------------------------------------------------- M5 (E10)


@pytest.mark.parametrize(
    ("command", "options"),
    [
        (["rewrite"], ["--alias", "--effort", "--verifier", "--rounds", "--concurrency"]),
        (["judge", "build"], ["--seed", "--per-repo", "--effort"]),
        (["judge", "label"], []),
        (["judge", "compare"], ["--alias", "--effort", "--concurrency"]),
        (["eval", "run"], ["--suite", "--concurrency"]),
        (["eval", "ask"], ["--effort", "--split", "--concurrency"]),
        (["eval", "gate"], ["no model is called"]),
        (["eval", "record"], ["about $0.02"]),
        (["eval", "report"], ["without running anything"]),
    ],
)
def test_m5_commands_have_help(command: list[str], options: list[str]) -> None:
    result = runner.invoke(cli.app, [*command, "--help"])
    assert result.exit_code == 0
    text = " ".join(plain(result.output).split())
    for option in options:
        assert option in text


class _Labels:
    """A store whose claims have these labels."""

    counts: ClassVar[Counter[str]] = Counter()

    def __init__(self, *_: object) -> None:
        pass

    def page_slugs(self, repo_id: int | None) -> list[str]:
        return ["core"]

    def current_labels(self, repo_id: int | None) -> Counter[str]:
        return self.counts


@pytest.fixture
def rewrite_labels(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    counts: Counter[str] = Counter()
    monkeypatch.setattr(_Labels, "counts", counts)
    monkeypatch.setattr(cli, "get_engine", lambda *_: None)
    monkeypatch.setattr(cli, "require_schema", lambda *_: None)
    monkeypatch.setattr(cli, "load_repo_view", lambda *_: SimpleNamespace(name="a/b", repo_id=1))
    monkeypatch.setattr(cli, "DbVerifyStore", _Labels)
    monkeypatch.setattr(llm, "alias_model", lambda alias, **_: f"test/{alias}")
    monkeypatch.setattr(llm, "complete", _no_model_calls)
    return counts


def test_rewrite_with_nothing_contradicted_says_so_and_succeeds(
    rewrite_labels: Counter[str],
) -> None:
    rewrite_labels["confirmed"] = 5
    result = runner.invoke(cli.app, ["rewrite", "a/b"])
    assert result.exit_code == 0
    assert "nothing to rewrite" in plain(result.output)


def test_rewrite_needs_every_claim_verified(rewrite_labels: Counter[str]) -> None:
    rewrite_labels.update(confirmed=5, unverified=2)
    result = runner.invoke(cli.app, ["rewrite", "a/b"])
    assert result.exit_code == 1
    assert "2 claims without a label: run `warden verify` first" in plain(result.output)


def test_judge_build_refuses_to_replace_an_existing_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    existing = tmp_path / "set.jsonl"
    existing.write_text("{}\n")
    monkeypatch.setattr(cli_evals, "SET_PATH", existing)
    monkeypatch.setattr(cli_evals, "get_engine", _no_model_calls)
    result = runner.invoke(cli.app, ["judge", "build"])
    assert result.exit_code == 1
    assert "delete it yourself" in " ".join(plain(result.output).split())
    assert existing.read_text() == "{}\n"


def test_eval_report_needs_results(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_evals, "read_results", dict)
    monkeypatch.setattr(cli_evals, "publish", _no_model_calls)
    result = runner.invoke(cli.app, ["eval", "report"])
    assert result.exit_code == 1
    assert "run `warden eval run` first" in " ".join(plain(result.output).split())


def test_judge_compare_refuses_an_unknown_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_evals, "get_engine", _no_model_calls)
    result = runner.invoke(cli.app, ["judge", "compare", "--alias", "writer"])
    assert result.exit_code == 1
    assert "unknown candidate writer; use judge, judge-alt, judge-ref" in plain(result.output)
