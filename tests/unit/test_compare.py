"""F1, F2 and F8: the model comparison, with scripted models and numbers checkable by hand."""

import json
import threading
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import litellm
import pytest

from evidence_warden.agents.planner import PageSpec
from evidence_warden.agents.structured import ModelChoice, RunRecord
from evidence_warden.evals.asks import EvalError, append_jsonl
from evidence_warden.evals.comparison import (
    PageRow,
    compare_writers,
    comparison_markdown,
    labels_path,
    pages_path,
    read_comparison,
    read_page_labels,
    read_pages,
    suite,
    verify_pages,
    write_pages,
    writer_metrics,
)
from evidence_warden.evals.results import CATALOGUE
from evidence_warden.evals.stats import bootstrap, bootstrap_mean, sign_test
from support.demo_repo import demo_view

VIEW = demo_view()
SPECS = [
    PageSpec(
        slug="overview",
        kind="overview",
        title="Overview",
        focus="F.",
        position=0,
        paths=[],
        symbols=[],
    ),
    PageSpec(
        slug="core",
        kind="module",
        title="Core",
        focus="F.",
        position=1,
        paths=["src/demo/core.py"],
        symbols=[],
    ),
]
WRITER = ModelChoice("writer", "test/frontier", "high")
OPEN = ModelChoice("open", "test/open", "high")
VERIFIER = ModelChoice("verifier", "test/verifier", "medium")
GOOD = {
    "text": "`load` returns the result of `Loader.run`.",
    "kind": "behavior",
    "citations": [{"path": "src/demo/core.py", "start": 20, "end": 22}],
}
BAD = GOOD | {"citations": [{"path": "src/demo/settings.py", "start": 1, "end": 3}]}


class Model:
    """Writes one good and one bad claim per page and drops the bad one when asked to repair;
    labels claims with `label`."""

    def __init__(self, label: str = "confirmed", break_page: str = "", crash: str = "") -> None:
        self.label = label
        self.break_page = break_page
        self.crash = crash
        self.calls: list[tuple[str, str]] = []
        self.lock = threading.Lock()

    def __call__(
        self, alias: str, messages: Sequence[Mapping[str, Any]], **params: Any
    ) -> litellm.ModelResponse:
        name = params["response_format"]["json_schema"]["name"]
        task = messages[-1]["content"][-1]["text"]
        with self.lock:
            self.calls.append((alias, json.dumps(list(messages))))
        if self.crash and f'"{self.crash}"' in task:
            raise ConnectionError("the host is down")
        if name == "VerifierOutput":
            ids = [line[2:].split(":")[0] for line in task.splitlines() if line.startswith("- c")]
            content = json.dumps(
                {"labels": [{"id": i, "reason": "Because.", "label": self.label} for i in ids]}
            )
        elif self.break_page and f'"{self.break_page}"' in task:
            content = "Sorry, here is the page in prose."
        elif "\nfailed:\n" in task:
            content = json.dumps({"title": "", "sections": [], "repaired": [], "dropped": ["c2"]})
        else:
            sections = [{"heading": "S", "claims": [GOOD, BAD]}]
            content = json.dumps(
                {"title": "Page", "sections": sections, "repaired": [], "dropped": []}
            )
        response = litellm.ModelResponse(
            choices=[{"index": 0, "message": {"role": "assistant", "content": content}}],
            provider="SomeHost",
        )
        response._hidden_params["response_cost"] = 0.25
        return response


def ignore(_: RunRecord) -> None:
    pass


def test_every_writer_gets_the_same_messages(tmp_path: Path) -> None:
    model = Model()
    for choice in (WRITER, OPEN):
        write_pages(VIEW, SPECS, choice, tmp_path / choice.alias, sink=ignore, complete=model)
    by_alias = {a: sorted(m for alias, m in model.calls if alias == a) for a in ("writer", "open")}
    assert len(by_alias["writer"]) == 4
    assert by_alias["writer"] == by_alias["open"]


def test_a_page_is_saved_with_its_claims_cost_and_host(tmp_path: Path) -> None:
    records: list[RunRecord] = []
    path = tmp_path / "pages.jsonl"
    run = write_pages(VIEW, SPECS, OPEN, path, sink=records.append, complete=Model())
    assert run.failed == {}
    assert run.new_cost_usd == pytest.approx(1.0)
    assert len(records) == 4
    row = next(r for r in read_pages(path) if r.slug == "core")
    assert [c["key"] for c in row.claims] == ["core/c1"]
    assert row.stats["claims_drafted"] == 2
    assert (row.calls, row.failed_calls, row.cost_usd) == (2, 0, 0.5)
    assert row.hosts == ["SomeHost"]
    assert (row.alias, row.model, row.effort) == ("open", "test/open", "high")


def test_a_second_run_writes_only_what_is_missing(tmp_path: Path) -> None:
    path = tmp_path / "pages.jsonl"
    first = write_pages(VIEW, SPECS, OPEN, path, sink=ignore, complete=Model(crash="Core"))
    assert [r.slug for r in first.rows] == ["overview"]
    assert first.failed == {"core": "ConnectionError: the host is down"}
    model = Model()
    second = write_pages(VIEW, SPECS, OPEN, path, sink=ignore, complete=model)
    assert sorted(r.slug for r in second.rows) == ["core", "overview"]
    assert len(model.calls) == 2


def test_output_that_never_fits_the_format_fails_the_page_for_good(tmp_path: Path) -> None:
    path = tmp_path / "pages.jsonl"
    write_pages(VIEW, SPECS, OPEN, path, sink=ignore, complete=Model(break_page="Core"))
    row = next(r for r in read_pages(path) if r.slug == "core")
    assert row.error
    assert "WriterOutput" in row.error
    assert (row.claims, row.calls, row.failed_calls) == ([], 2, 2)
    model = Model()
    write_pages(VIEW, SPECS, OPEN, path, sink=ignore, complete=model)
    assert model.calls == []


def test_the_budget_stops_new_pages(tmp_path: Path) -> None:
    run = write_pages(
        VIEW,
        SPECS,
        OPEN,
        tmp_path / "p.jsonl",
        sink=ignore,
        complete=Model(),
        concurrency=1,
        budget_usd=0.4,
    )
    assert [r.slug for r in run.rows] == ["overview"]
    assert "budget" in run.failed["core"]


def test_pages_of_another_prompt_or_commit_are_not_continued(tmp_path: Path) -> None:
    path = tmp_path / "pages.jsonl"
    write_pages(VIEW, SPECS[:1], OPEN, path, sink=ignore, complete=Model())
    moved = replace(VIEW, commit="d" * 40)
    with pytest.raises(EvalError, match="another commit, prompt or model"):
        write_pages(moved, SPECS, OPEN, path, sink=ignore, complete=Model())


def test_labels_are_kept_and_the_writer_is_not_named(tmp_path: Path) -> None:
    path = tmp_path / "labels.jsonl"
    run = write_pages(VIEW, SPECS, OPEN, tmp_path / "p.jsonl", sink=ignore, complete=Model())
    model = Model("contradicted")
    result = verify_pages(VIEW, run.rows, VERIFIER, path, sink=ignore, complete=model)
    assert (len(result.verdicts), result.missing) == (2, [])
    labels = read_page_labels(path)
    assert {k: r.label for k, r in labels.items()} == {
        "core/c1": "contradicted",
        "overview/c1": "contradicted",
    }
    assert labels["core/c1"].model == "test/verifier"
    assert all("test/open" not in messages for _, messages in model.calls)
    again = Model()
    verify_pages(VIEW, run.rows, VERIFIER, path, sink=ignore, complete=again)
    assert again.calls == []


# -- statistics, on pages made by hand ------------------------------------------------------------


def save(
    directory: Path,
    alias: str,
    pages: Mapping[str, Sequence[str] | None],
    *,
    repo: str = "acme/demo",
    prompt: str = "v1",
    cost: float = 0.1,
) -> None:
    """One page per entry with these labels; None is a page that failed."""
    for slug, labels in pages.items():
        claims = [{"key": f"{slug}/c{n}"} | GOOD for n in range(len(labels or []))]
        row = PageRow(
            repo=repo,
            commit="c" * 40,
            slug=slug,
            title=slug,
            claims=claims,
            stats={"claims_drafted": 10, "valid_location_at_draft": 9, "valid_at_draft": 8}
            if labels is not None
            else {},
            alias=alias,
            model=f"test/{alias}",
            hosts=["SomeHost"] if alias != "writer" else [],
            effort="high",
            prompt_version=prompt,
            calls=2,
            failed_calls=0 if labels is not None else 2,
            tokens_in=100,
            tokens_out=10,
            cost_usd=cost,
            seconds=20.0,
            error=None if labels is not None else "draft: the output failed",
        )
        append_jsonl(pages_path(alias, repo, directory), row.__dict__)
        for claim, label in zip(claims, labels or [], strict=True):
            append_jsonl(
                labels_path(alias, repo, directory),
                {
                    "key": claim["key"],
                    "label": label,
                    "reason": "The code says <b>otherwise</b>.",
                    "model": "test/verifier",
                    "effort": "medium",
                    "prompt_version": "v9",
                },
            )


C, X, P = "confirmed", "contradicted", "plausible"


def test_rates_count_claims_and_differences_pair_pages(tmp_path: Path) -> None:
    save(tmp_path, "writer", {"a": [C, C, C, C], "b": [C, C], "c": [C, X], "d": [C, C]})
    save(tmp_path, "open", {"a": [C, C, P, X], "b": [C, C], "c": [C, C], "d": None})
    writers = read_comparison(["acme/demo"], tmp_path)
    base, other = writers
    # Page d failed for `open`: it is left out of the pairs, and counted.
    diff = compare_writers(base, other, C)
    assert diff.pages == 3
    assert diff.value == pytest.approx(6 / 8 - 7 / 8)
    assert (diff.higher, diff.lower) == (1, 1)
    assert diff.p_value == 1.0
    assert diff.low < 0 < diff.high
    assert not diff.differs
    mine = writer_metrics(base, None, usd_per_eur=1.0)
    assert mine["confirmed"].value == pytest.approx(9 / 10)
    assert mine["contradicted"].value == pytest.approx(1 / 10)
    theirs = writer_metrics(other, None, usd_per_eur=1.0)
    assert theirs["failed_pages"].value == 1
    assert (theirs["failed_calls"].value, theirs["failed_calls"].n) == (2, 8)
    assert theirs["valid_at_draft"].value == pytest.approx(0.8)
    assert theirs["eur"].value == pytest.approx(0.4)
    assert theirs["eur_per_1000"].value == pytest.approx(1000 * 0.4 / 6)


def test_the_rule_needs_an_interval_that_excludes_zero(tmp_path: Path) -> None:
    pages = [f"p{n}" for n in range(12)]
    save(tmp_path, "writer", {p: [C] * 10 for p in pages})
    save(tmp_path, "open", {p: [C] * 8 + [X] * 2 for p in pages})
    save(tmp_path, "open-small", {p: [C] * 10 for p in pages})
    writers = read_comparison(["acme/demo"], tmp_path)
    worse = compare_writers(writers[0], writers[1], C)
    assert worse.differs
    assert worse.value == pytest.approx(-0.2)
    assert worse.high == pytest.approx(-0.2)
    assert (worse.higher, worse.lower) == (0, 12)
    assert worse.p_value == pytest.approx(2 / 2**12)
    same = compare_writers(writers[0], writers[2], C)
    assert not same.differs
    assert (same.higher, same.lower, same.p_value) == (0, 0, 1.0)
    text = comparison_markdown(writers, usd_per_eur=1.0)
    assert "**worse** than the frontier writer" in text
    assert "20.0 points lower (95% interval of the difference: -20.0 to -20.0)" in text
    assert "p < 0.001" in text
    assert "found no difference in quality" in text
    assert "-20.0 (-20.0 to -20.0)" in text
    assert "0 / 12 / 0" in text
    assert "served by SomeHost" in text
    assert "&lt;b>otherwise" in text
    metrics = {(m.name, m.repo): m.value for m in suite(writers, 1.0).metrics}
    assert {name for name, _ in metrics} <= {s.name for s in CATALOGUE if s.suite == "comparison"}
    assert metrics["confirmed_open", None] == pytest.approx(0.8)
    assert metrics["confirmed_open-small", "acme/demo"] == pytest.approx(1.0)


def test_writers_must_have_had_the_same_task(tmp_path: Path) -> None:
    with pytest.raises(EvalError, match="fewer than two writers"):
        read_comparison(["acme/demo"], tmp_path)
    save(tmp_path, "writer", {"a": [C], "b": [C]})
    save(tmp_path, "open", {"a": [C]})
    with pytest.raises(EvalError, match="different pages"):
        read_comparison(["acme/demo"], tmp_path)
    save(tmp_path, "open", {"b": [C]}, prompt="v2")
    with pytest.raises(EvalError, match="different pages, commits or prompts"):
        read_comparison(["acme/demo"], tmp_path)


def test_sign_test_by_hand() -> None:
    assert sign_test(0, 0) == 1.0
    assert sign_test(5, 5) == 1.0
    assert sign_test(8, 2) == pytest.approx(2 * (1 + 10 + 45) / 1024)
    assert sign_test(2, 8) == sign_test(8, 2)


def test_the_bootstrap_resamples_whole_items() -> None:
    values = [0.0, 1.0, 1.0, 0.0, 1.0]
    assert bootstrap(values, lambda v: sum(v) / len(v)) == bootstrap_mean(values)
    assert bootstrap([1.0], sum) is None
    # Two pages, one perfect and one empty of truth: only whole pages move, so the interval is
    # as wide as it can be, however many claims they hold.
    pages = [[1.0] * 50, [0.0] * 50]
    pooled = bootstrap(pages, lambda some: sum(map(sum, some)) / sum(map(len, some)))
    assert pooled == (0.0, 1.0)
