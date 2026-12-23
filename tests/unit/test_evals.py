"""Spec m5-evals E2 and E5: the statistics, the suites, and asking the golden questions."""

import json
import math
from collections.abc import Sequence
from pathlib import Path

import pytest
from test_tools import FakeSearch, make_tools

from evidence_warden.agents.ask import Asker, AskResult
from evidence_warden.agents.schemas import Citation
from evidence_warden.agents.structured import ModelChoice
from evidence_warden.evals.asks import (
    AskRow,
    AskRun,
    EvalError,
    asks_path,
    plain_answer,
    read_asks,
    run_asks,
)
from evidence_warden.evals.judge import Grade
from evidence_warden.evals.results import Metric, SuiteResult
from evidence_warden.evals.stats import bootstrap_mean, mean, percentile
from evidence_warden.evals.suites import (
    ask_metrics,
    calibration,
    judge_warning,
    retrieval_metrics,
    score_hits,
)
from evidence_warden.golden import Evidence, GoldenItem, golden_path, load_items, tuning_ids
from evidence_warden.index.pipeline import load_repo_configs
from evidence_warden.index.search import Hit
from support.fake_ask import FakeModel, Step

COMMIT = "c" * 40
MODEL = "provider/answering-model"  # what the fake says answered
CORE = "src/demo/core.py"


def question(name: str, answerable: bool = True) -> GoldenItem:
    return GoldenItem(
        id=name,
        repo="acme/demo",
        commit=COMMIT,
        question=f"What does load do? ({name})",
        answerable=answerable,
        reference_answer="It builds a Loader and runs it.",
        files=(CORE,) if answerable else (),
        evidence=(Evidence(path=CORE, start=20, end=22),) if answerable else (),
        source="https://github.com/acme/demo/issues/1",
    )


# -- E2: statistics ------------------------------------------------------------------------------


def test_the_mean_and_percentiles_match_hand_computed_values() -> None:
    assert mean([1, 2, 6]) == 3
    assert math.isnan(mean([]))
    values = [4.0, 1.0, 3.0, 2.0]
    assert percentile(values, 0.5) == 2.5  # between the 2nd and 3rd of four
    assert percentile(values, 0) == 1
    assert percentile(values, 1) == 4
    assert percentile([1, 2, 3, 4, 5], 0.95) == pytest.approx(4.8)
    assert math.isnan(percentile([], 0.5))


def test_the_bootstrap_interval_is_reproducible_and_holds_the_mean() -> None:
    values = [1.0] * 30 + [0.0] * 10
    interval = bootstrap_mean(values)
    assert interval is not None
    assert interval == bootstrap_mean(values)
    low, high = interval
    # The normal approximation gives 0.75 ± 1.96 * sqrt(0.75 * 0.25 / 40) = 0.616 to 0.884.
    assert low == pytest.approx(0.616, abs=0.03)
    assert high == pytest.approx(0.884, abs=0.03)
    assert bootstrap_mean([1.0] * 5) == (1.0, 1.0)


def test_there_is_no_interval_for_fewer_than_two_values() -> None:
    assert bootstrap_mean([]) is None
    assert bootstrap_mean([0.5]) is None


# -- E5: asking ----------------------------------------------------------------------------------

READ = ("read_lines", {"path": CORE, "start": 20, "end": 22})


def answering(model: str | None = MODEL) -> list[Step]:
    return [
        Step(calls=[READ], model=model),
        Step(text=[f"`load` builds a `Loader` [{CORE}:20-22]."], model=model),
    ]


class Bench:
    """Agents with scripted models, one per question."""

    def __init__(self, steps: Sequence[Step] | None = None, fail: Sequence[str] = ()) -> None:
        self.steps = list(steps or answering())
        self.fail = set(fail)
        self.asked: list[str] = []
        self.saved: list[AskResult] = []

    def make(self, item: GoldenItem, ask_id: str) -> Asker:
        self.asked.append(item.id)
        fake = FakeModel(list(self.steps), fail_at=0 if item.id in self.fail else None)
        return Asker(
            make_tools(FakeSearch()),
            ModelChoice("asker", MODEL, "medium"),
            lambda _: None,
            stream=fake.stream,
            collect=fake.collect,
        )

    def run(self, path: Path, *names: str, budget: float | None = None) -> AskRun:
        ids = iter(f"{n:032x}" for n in range(1, 100))
        return run_asks(
            [question(n) for n in names],
            self.make,
            path,
            new_id=lambda: next(ids),
            save=self.saved.append,
            concurrency=1,
            budget_usd=budget,
        )


def test_answers_are_saved_as_they_arrive_and_not_asked_again(tmp_path: Path) -> None:
    path = tmp_path / "asks.jsonl"
    first = Bench()
    run = first.run(path, "q-1", "q-2")
    assert sorted(run.rows) == ["q-1", "q-2"]
    assert run.new_cost_usd == pytest.approx(0.04)
    row = run.rows["q-1"]
    assert (row.status, row.model, row.steps, row.tool_calls) == ("grounded", MODEL, 2, 1)
    assert row.citations == [{"path": CORE, "start": 20, "end": 22}]
    assert row.cost_usd == pytest.approx(0.02)
    assert [r.question for r in first.saved] == [question(n).question for n in ("q-1", "q-2")]

    second = Bench()
    again = second.run(path, "q-1", "q-2", "q-3")
    assert second.asked == ["q-3"]
    assert sorted(again.rows) == ["q-1", "q-2", "q-3"]
    assert again.new_cost_usd == pytest.approx(0.02)
    assert read_asks(path) == again.rows


def test_an_answer_from_a_fallback_model_is_recorded_but_not_used(tmp_path: Path) -> None:
    """A fallback in any step counts: the first step here came from another model."""
    path = tmp_path / "asks.jsonl"
    steps = [answering("provider/fallback-model")[0], answering()[1]]
    bench = Bench(steps)
    run = bench.run(path, "q-1")
    assert run.rows == {}
    assert "answered by provider/fallback-model instead of" in run.failed["q-1"]
    assert run.new_cost_usd == pytest.approx(0.02)  # it was paid for
    assert len(bench.saved) == 1
    assert read_asks(path) == {}


def test_a_failed_question_does_not_stop_the_others(tmp_path: Path) -> None:
    run = Bench(fail=["q-1"]).run(tmp_path / "asks.jsonl", "q-1", "q-2")
    assert "provider down" in run.failed["q-1"]
    assert list(run.rows) == ["q-2"]


def test_no_question_starts_once_the_budget_is_spent(tmp_path: Path) -> None:
    bench = Bench()
    run = bench.run(tmp_path / "asks.jsonl", "q-1", "q-2", "q-3", budget=0.03)
    assert bench.asked == ["q-1", "q-2"]
    assert run.failed == {"q-3": "not asked: the budget of $0.03 is spent"}


def test_rows_of_questions_outside_the_run_are_kept_in_the_file_only(tmp_path: Path) -> None:
    path = tmp_path / "asks.jsonl"
    Bench().run(path, "q-1", "q-2")
    assert list(Bench().run(path, "q-2").rows) == ["q-2"]
    assert sorted(read_asks(path)) == ["q-1", "q-2"]


def test_the_plain_answer_has_inline_citations_and_no_marks() -> None:
    cites = [Citation(path="a.py", start=3, end=3), Citation(path="b.py", start=1, end=9)]
    markdown = (
        "It loads[^1] the file[^2]. _(uncited)_\n\nMore[^2].\n\n"
        "[^1]: [a.py:3](https://github.com/x)\n[^2]: [b.py:1-9](https://github.com/x)\n"
    )
    assert (
        plain_answer(markdown, cites) == "It loads[a.py:3] the file[b.py:1-9].\n\nMore[b.py:1-9]."
    )


def test_a_row_gives_the_same_plain_answer_as_the_live_check(tmp_path: Path) -> None:
    row = Bench().run(tmp_path / "asks.jsonl", "q-1").rows["q-1"]
    assert row.text() == f"`load` builds a `Loader`[{CORE}:20-22]."


def test_the_file_name_says_what_ran() -> None:
    path = asks_path("asker", "low", "abc123+def456", Path("d"))
    assert path == Path("d/asker-low-abc123-def456.jsonl")


@pytest.mark.parametrize("line", ["not json", "[1]", '{"question_id": "q-1"}'])
def test_a_broken_file_is_named(tmp_path: Path, line: str) -> None:
    path = tmp_path / "asks.jsonl"
    path.write_text(line + "\n")
    with pytest.raises(EvalError, match=r"asks\.jsonl"):
        read_asks(path)


def test_rows_are_plain_json(tmp_path: Path) -> None:
    path = tmp_path / "asks.jsonl"
    Bench().run(path, "q-1")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert AskRow(**data).question_id == "q-1"
    assert b"\r" not in path.read_bytes()


# -- E2: retrieval -------------------------------------------------------------------------------


def hit(rank: int, path: str, start: int, end: int) -> Hit:
    return Hit(rank, rank, path, start, end, "function", None, None, 1.0, rank, rank)


TWO_FILES = question("q-1").model_copy(
    update={
        "files": ("a.py", "b.py"),
        "evidence": (
            Evidence(path="a.py", start=10, end=20),
            Evidence(path="a.py", start=50, end=60),
            Evidence(path="b.py", start=1, end=5),
            Evidence(path="b.py", start=90, end=95),
        ),
    }
)


def test_recall_and_rank_by_hand() -> None:
    hits = [
        hit(1, "x.py", 1, 99),
        hit(2, "a.py", 20, 30),  # touches the first range by one line
        hit(3, "a.py", 61, 70),  # misses the second by one line
        hit(4, "b.py", 1, 99),
    ]
    score = score_hits(TWO_FILES, hits)
    assert score.file_recall == 1.0
    assert score.evidence_recall == 0.75
    assert score.any_file == 1.0
    assert score.reciprocal_rank == 0.5


def test_only_the_first_k_chunks_count() -> None:
    score = score_hits(TWO_FILES, [hit(1, "a.py", 10, 60), hit(2, "b.py", 1, 99)], k=1)
    assert (score.file_recall, score.evidence_recall) == (0.5, 0.5)
    nothing = score_hits(TWO_FILES, [hit(1, "x.py", 1, 9)])
    assert (nothing.any_file, nothing.reciprocal_rank, nothing.evidence_recall) == (0, 0, 0)


def test_retrieval_reports_each_repository_and_all_questions_together() -> None:
    other = TWO_FILES.model_copy(update={"id": "q-2", "repo": "acme/other"})
    scores = [
        score_hits(TWO_FILES, [hit(1, "a.py", 1, 99), hit(2, "b.py", 1, 99)]),
        score_hits(TWO_FILES, [hit(1, "a.py", 1, 99)]),
        score_hits(other, []),
    ]
    found = {(m.name, m.repo): m for m in retrieval_metrics(scores).metrics}
    assert found["file_recall", None].value == pytest.approx(0.5)  # over 3 questions, not 2 repos
    assert found["file_recall", None].n == 3
    assert found["file_recall", "acme/demo"].value == 0.75
    assert found["file_recall", "acme/other"].low is None  # one question: no interval


# -- E5: scoring the answers ---------------------------------------------------------------------


def ask_row(name: str, status: str = "grounded", dropped: int = 0, path: str = CORE) -> AskRow:
    cites = [] if status in ("refused", "ungrounded") else [{"path": path, "start": 1, "end": 2}]
    return AskRow(
        name, "acme/demo", COMMIT, "a" * 32, status, "x", cites, dropped, 0, False, 1, 1,
        "asker", MODEL, "medium", "p", 0.01, 1.0, 0.5,
    )  # fmt: skip


def grade(name: str, correctness: str, groundedness: str) -> Grade:
    return Grade(name, correctness, "", groundedness, "", "m")


def test_ask_metrics_join_answers_and_grades() -> None:
    items = [question(f"q-{n}") for n in range(1, 5)] + [
        question("u-1", answerable=False),
        question("u-2", answerable=False),
        question("u-3", answerable=False),
    ]
    rows = {
        "q-1": ask_row("q-1"),
        "q-2": ask_row("q-2", dropped=3, path="src/demo/other.py"),
        "q-3": ask_row("q-3", "partial"),
        "q-4": ask_row("q-4", "refused"),
        "u-1": ask_row("u-1", "refused"),
        "u-2": ask_row("u-2", "ungrounded"),
        "u-3": ask_row("u-3", "partial"),
    }
    grades = {
        "q-1": grade("q-1", "correct", "supported"),
        "q-2": grade("q-2", "wrong", "supported"),
        "q-3": grade("q-3", "partly", "partly"),
    }
    found = {m.name: m for m in ask_metrics(items, rows, grades) if m.repo is None}
    # A refused answerable question counts against `correct`, but is not `wrong`.
    assert found["correct"].value == found["wrong"].value == 0.25
    assert found["refused_answerable"].value == 0.25
    # Support is judged only on questions that got an answer.
    assert found["supported"].value == pytest.approx(2 / 3)
    # An ungrounded answer reads "Not enough evidence" too.
    assert found["refused_unanswerable"].value == pytest.approx(2 / 3)
    assert found["citations_kept"].value == pytest.approx(4 / 7)
    assert {name: m.n for name, m in found.items()} == {
        "correct": 4,
        "wrong": 4,
        "supported": 3,
        "refused_unanswerable": 3,
        "refused_answerable": 4,
        "citations_kept": 7,
        "golden_file_cited": 3,
    }
    assert found["golden_file_cited"].value == pytest.approx(2 / 3)


def test_a_missing_answer_or_grade_stops_the_scoring() -> None:
    items = [question("q-1"), question("q-2")]
    with pytest.raises(EvalError, match="no answer yet for q-2"):
        ask_metrics(items, {"q-1": ask_row("q-1")}, {})
    rows = {"q-1": ask_row("q-1"), "q-2": ask_row("q-2", "refused")}
    with pytest.raises(EvalError, match="no grade yet for q-1"):
        ask_metrics(items, rows, {})


def test_the_tuning_list_has_six_questions_per_repository_one_unanswerable() -> None:
    tune = tuning_ids()
    known = set()
    for config in load_repo_configs().values():
        items = load_items(golden_path(config.name))
        known |= {i.id for i in items}
        mine = [i for i in items if i.id in tune]
        assert len(mine) == 6, config.name
        assert sum(not i.answerable for i in mine) == 1
    assert len(tune) == 18
    assert tune <= known


# -- calibration ---------------------------------------------------------------------------------


def test_the_calibration_suite_reads_the_saved_labels(tmp_path: Path) -> None:
    """The repository's own files give M3's kappa again; without labels, a metric is missing
    and named, not zero."""
    result = calibration(Path("evals/reports/judge/none.jsonl"), "m")
    found = {m.name: m for m in result.metrics}
    assert found["verifier_kappa"].n == 150
    assert found["verifier_kappa"].value == pytest.approx(0.77, abs=0.005)
    assert found["miscited_not_confirmed"].value == 1.0
    assert "judge_kappa_correctness" not in found
    assert "the owner's labels of the Ask answers" in result.notes["still missing"]


def judged(correctness: float, groundedness: float) -> SuiteResult:
    return SuiteResult(
        [
            Metric("calibration", "judge_kappa_correctness", None, correctness, 30),
            Metric("calibration", "judge_kappa_groundedness", None, groundedness, 30),
        ]
    )


def test_the_judge_warning_stays_until_the_judge_agrees_with_the_owner() -> None:
    assert "provisional" in str(judge_warning(None))
    assert "provisional" in str(judge_warning(SuiteResult([])))
    assert "less than the target of 0.6" in str(judge_warning(judged(0.8, 0.59)))
    assert judge_warning(judged(0.6, 0.6)) is None
