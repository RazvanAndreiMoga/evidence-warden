"""Spec m5-evals E8: one results file makes results.md and the README table."""

from pathlib import Path

import pytest

from evidence_warden.evals.asks import EvalError
from evidence_warden.evals.results import (
    CATALOGUE,
    END,
    HEADLINE_END,
    HEADLINE_START,
    README,
    RESULTS_JSON,
    RESULTS_MD,
    START,
    SUITES,
    Metric,
    Results,
    SuiteResult,
    headline_block,
    merge,
    publish,
    read_results,
    readme_block,
    results_markdown,
    share,
    show,
    update_readme,
    write_results,
)

RESULTS: Results = {
    "retrieval": SuiteResult(
        share("retrieval", "file_recall", {"a/one": [1.0, 0.5], "a/two": [1.0, 1.0]}),
        {"questions": "4"},
        "2026-12-23",
        "r1",
    ),
    "claims": SuiteResult(
        [
            Metric("claims", "contradicted_now", None, 0.03, 100, 0.01, 0.05),
            Metric("claims", "contradicted_now", "a/one", 0.0, 50),
        ],
        {},
        "2026-12-24",
        "r2",
    ),
}


def test_results_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "results.json"
    write_results(path, RESULTS)
    assert read_results(path) == RESULTS
    assert read_results(tmp_path / "missing.json") == {}


def test_a_suite_that_ran_replaces_its_numbers_and_the_others_stay() -> None:
    new = {"claims": SuiteResult([Metric("claims", "confirmed", None, 0.9, 100)])}
    merged = merge(RESULTS, new, "r3", today="2026-12-25")
    assert merged["retrieval"] == RESULTS["retrieval"]
    assert [m.name for m in merged["claims"].metrics] == ["confirmed"]  # the old metric is gone
    assert (merged["claims"].date, merged["claims"].run_id) == ("2026-12-25", "r3")


def test_every_target_stands_next_to_its_value_met_or_missed() -> None:
    table = readme_block(RESULTS)
    assert "| \u2265 80%: met | 87.5% (62.5% to 100%) | 4 | 75% | 100% |" in table
    assert "| \u2264 2%: missed | 3% (1% to 5%) | 100 | 0% | - |" in table
    assert "Measured 2026-12-23 to 2026-12-24." in table


def test_a_warning_stands_under_the_readme_table() -> None:
    results = {**RESULTS, "ask": SuiteResult([], {"warning": "the judge is unproven."})}
    assert "**Note:** the judge is unproven." in readme_block(results)


@pytest.mark.parametrize(
    ("value", "unit", "text"),
    [
        (1.0, "share", "100%"),
        (0.9996, "share", "99.96%"),  # never rounded up to 100%
        (0.0004, "share", "0.04%"),  # nor down to 0%
        (0.0, "share", "0%"),
        (0.8671, "share", "86.7%"),
        (0.768, "score", "0.77"),
        (0.0153, "eur", "\u20ac0.015"),
        (1.234, "eur", "\u20ac1.23"),
        (12.34, "seconds", "12.3 s"),
        (float("nan"), "score", "n/a"),
    ],
)
def test_numbers_are_shown_without_flattering_rounding(value: float, unit: str, text: str) -> None:
    assert show(value, unit) == text  # type: ignore[arg-type]


def test_the_headline_shows_only_numbers_that_exist() -> None:
    claims = SuiteResult([Metric("claims", "confirmed", None, 0.85, 1204, 0.8, 0.9)])
    block = headline_block({"claims": claims})
    assert block.splitlines() == [
        "| 85% |",
        "|:---:|",
        "| of 1,204 sentences confirmed by the checking model |",
    ]
    assert headline_block(RESULTS) == ""


def test_only_the_blocks_between_the_markers_change() -> None:
    top = f"{HEADLINE_START}\nold\n{HEADLINE_END}\n\n"
    text = f"# Title\n\n{top}{START}\nold\n{END}\n\nmore\n"
    new = update_readme(text, RESULTS)
    assert new.startswith(f"# Title\n\n{HEADLINE_START}\n\n{HEADLINE_END}\n\n{START}\n| Metric |")
    assert new.endswith(f"{END}\n\nmore\n")
    assert "old" not in new
    assert update_readme(new, RESULTS) == new
    with pytest.raises(EvalError, match="no <!-- results:start -->"):
        update_readme("# Title\n", RESULTS)
    with pytest.raises(EvalError, match="no <!-- headline:start -->"):
        update_readme(f"{START}\n{END}\n", RESULTS)


def test_publishing_writes_all_three_files(tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    readme.write_bytes(f"{HEADLINE_START}\n{HEADLINE_END}\n{START}\n{END}\n".encode())
    publish(RESULTS, json_path=tmp_path / "r.json", md_path=tmp_path / "r.md", readme=readme)
    assert read_results(tmp_path / "r.json") == RESULTS
    assert (tmp_path / "r.md").read_text(encoding="utf-8") == results_markdown(RESULTS)
    assert "Recall@10" in readme.read_text(encoding="utf-8")


def test_the_catalogue_names_each_metric_once_and_only_known_suites() -> None:
    keys = [(s.suite, s.name) for s in CATALOGUE]
    assert len(keys) == len(set(keys))
    assert {s.suite for s in CATALOGUE} == set(SUITES)


def test_the_committed_tables_are_what_the_results_file_generates() -> None:
    """Nobody edited the numbers by hand, and nobody forgot `warden eval report`."""
    results = read_results(RESULTS_JSON)
    assert results
    assert RESULTS_MD.read_text(encoding="utf-8") == results_markdown(results)
    text = README.read_text(encoding="utf-8")
    assert update_readme(text, results) == text
    shown = {(s.suite, s.name) for s in CATALOGUE}
    assert {(m.suite, m.name) for r in results.values() for m in r.metrics} <= shown
