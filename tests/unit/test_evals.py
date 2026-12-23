"""Spec m5-evals E2 and E5: the statistics, and asking the golden questions."""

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
from evidence_warden.evals.stats import bootstrap_mean, mean, percentile
from evidence_warden.golden import Evidence, GoldenItem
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
    assert asks_path("asker", "low", "abc123+def456", Path("d")) == Path("d/asker-low-abc123.jsonl")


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
