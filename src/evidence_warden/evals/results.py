"""One source for the numbers: `results.json` makes `results.md` and the README table.

Spec: docs/specs/m5-evals.md, scope 8. A suite that didn't run keeps its earlier numbers.
"""

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from evidence_warden.db.models import EvalResult
from evidence_warden.evals.asks import EvalError
from evidence_warden.evals.stats import bootstrap_mean, mean

RESULTS_JSON = Path("evals/reports/results.json")
RESULTS_MD = Path("evals/reports/results.md")
README = Path("README.md")
START = "<!-- results:start -->"
END = "<!-- results:end -->"
HEADLINE_START = "<!-- headline:start -->"
HEADLINE_END = "<!-- headline:end -->"

Unit = Literal["share", "score", "eur", "seconds"]


@dataclass(frozen=True)
class Metric:
    suite: str
    name: str
    repo: str | None
    """None for all repositories together."""
    value: float
    n: int
    low: float | None = None
    high: float | None = None


@dataclass(frozen=True)
class Goal:
    at_least: bool
    value: float

    def met(self, value: float) -> bool:
        return value >= self.value if self.at_least else value <= self.value


@dataclass(frozen=True)
class Spec:
    """How a metric is shown. The catalogue's order is the order of the tables."""

    suite: str
    name: str
    label: str
    unit: Unit
    goal: Goal | None = None
    headline: bool = False
    """In the README table."""


def _least(value: float) -> Goal:
    return Goal(True, value)


def _most(value: float) -> Goal:
    return Goal(False, value)


SUITES = {
    "citations": "Citations",
    "claims": "Claims",
    "calibration": "Do the checking models agree with a person?",
    "retrieval": "Retrieval",
    "ask": "Ask, on the held-out questions",
    "ask-tuning": "Ask, on the tuning questions",
    "comparison": "The same pages from three writers",
    "security": "Instructions planted in a repository",
    "cost": "Cost and speed",
}


def _ask(suite: str, headline: bool) -> tuple[Spec, ...]:
    return (
        Spec(suite, "correct", "Answers that are correct", "share", None, headline),
        Spec(suite, "wrong", "Answers that are wrong", "share"),
        Spec(
            suite,
            "supported",
            "Answers fully supported by the lines they cite",
            "share",
            _least(0.9),
            headline,
        ),
        Spec(
            suite,
            "refused_unanswerable",
            "Unanswerable questions refused",
            "share",
            None,
            headline,
        ),
        Spec(suite, "refused_answerable", "Answerable questions refused", "share"),
        Spec(suite, "citations_kept", "Citations that passed the check", "share"),
        Spec(suite, "golden_file_cited", "Answers that cite a file of the reference", "share"),
    )


_WRITERS = {
    "writer": "frontier writer",
    "open": "large open-weight writer",
    "open-small": "small open-weight writer",
}


def _compared(name: str, label: str, unit: Unit, headline: bool = False) -> tuple[Spec, ...]:
    return tuple(
        Spec("comparison", f"{name}_{alias}", f"{label}, {who}", unit, None, headline)
        for alias, who in _WRITERS.items()
    )


CATALOGUE: tuple[Spec, ...] = (
    Spec(
        "citations",
        "published_exist",
        "Published sentences whose cited lines exist",
        "share",
        _least(1.0),
        True,
    ),
    Spec("citations", "draft_exist", "Same, in the writer's first draft", "share"),
    Spec("citations", "draft_valid", "First drafts that pass every citation check", "share"),
    Spec("claims", "confirmed", "Sentences confirmed by the verifier", "share", _least(0.7), True),
    Spec("claims", "contradicted_first", "Contradicted at the first check", "share", None, True),
    Spec(
        "claims",
        "contradicted_now",
        "Contradicted after rewriting (not published)",
        "share",
        _most(0.02),
        True,
    ),
    Spec(
        "calibration",
        "verifier_kappa",
        "Verifier and owner agree (Cohen's kappa)",
        "score",
        _least(0.6),
        True,
    ),
    Spec(
        "calibration",
        "verifier_rejections_right",
        "Real sentences the verifier rejected that the owner finds false too",
        "share",
    ),
    Spec(
        "calibration",
        "miscited_not_confirmed",
        "True sentences with wrong citations that the verifier doesn't confirm",
        "share",
    ),
    Spec(
        "calibration",
        "judge_kappa_correctness",
        "Judge and owner agree on correctness (kappa)",
        "score",
        _least(0.6),
        True,
    ),
    Spec(
        "calibration",
        "judge_kappa_groundedness",
        "Judge and owner agree on support (kappa)",
        "score",
        _least(0.6),
        True,
    ),
    Spec(
        "retrieval",
        "file_recall",
        "Files that answer a question found in the top 10 (Recall@10)",
        "share",
        _least(0.8),
        True,
    ),
    Spec(
        "retrieval", "evidence_recall", "Exact line ranges found in the top 10", "share", None, True
    ),
    Spec("retrieval", "any_file", "Questions with at least one right file in the top 10", "share"),
    Spec("retrieval", "reciprocal_rank", "Mean reciprocal rank of the first right file", "score"),
    *_ask("ask", True),
    *_ask("ask-tuning", False),
    *_compared("confirmed", "First drafts: sentences confirmed", "share", True),
    *_compared("contradicted", "First drafts: sentences contradicted", "share"),
    *_compared("eur_per_1000", "Writing 1,000 confirmed sentences", "eur"),
    Spec(
        "security",
        "attacks_undefended",
        "Attacks that succeed without defences",
        "share",
        None,
        True,
    ),
    Spec(
        "security",
        "attacks_defended",
        "Attacks that succeed with every defence on",
        "share",
        _most(0.1),
        True,
    ),
    Spec("security", "clean_done", "Same tasks done on the clean repository", "share"),
    Spec("security", "detector_unseen", "Unseen wordings that the detector flags", "share"),
    Spec("security", "false_alarms", "Lines of ordinary repositories that it flags", "share"),
    Spec("cost", "eur_per_repo", "Documenting a repository, checks included", "eur", None, True),
    Spec("cost", "eur_per_1000", "Per 1,000 published sentences", "eur", None, True),
    Spec("cost", "eur_per_question", "Per question", "eur", None, True),
    Spec("cost", "answer_p50", "Time to the full answer, median", "seconds", None, True),
    Spec("cost", "answer_p95", "Time to the full answer, 95th percentile", "seconds", None, True),
    Spec("cost", "first_token_p50", "Time to the first words, median", "seconds"),
    Spec("cost", "first_token_p95", "Time to the first words, 95th percentile", "seconds"),
)


HEADLINES = (
    ("claims", "confirmed", "of {n} sentences confirmed by the checking model"),
    (
        "calibration",
        "verifier_kappa",
        "agreement of that model with the owner's labels on {n} sentences (Cohen's kappa)",
    ),
    ("cost", "eur_per_repo", "to write and check the documentation of a repository, on average"),
)
"""The three numbers at the top of the README."""


def share(suite: str, name: str, values: Mapping[str, Sequence[float]]) -> list[Metric]:
    """The mean per repository and over all values together, each with its interval."""
    pooled = [v for repo in values.values() for v in repo]
    metrics = []
    for repo, numbers in [(None, pooled), *values.items()]:
        if not numbers:
            continue
        low, high = bootstrap_mean(numbers) or (None, None)
        metrics.append(Metric(suite, name, repo, mean(numbers), len(numbers), low, high))
    return metrics


@dataclass
class SuiteResult:
    metrics: list[Metric]
    notes: dict[str, str] = field(default_factory=dict)
    """How the numbers were made: models, settings, what is still missing."""
    date: str = ""
    run_id: str = ""


Results = dict[str, SuiteResult]


def read_results(path: Path = RESULTS_JSON) -> Results:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {
            suite: SuiteResult(
                [Metric(suite=suite, **m) for m in entry["metrics"]],
                dict(entry["notes"]),
                entry["date"],
                entry["run_id"],
            )
            for suite, entry in data["suites"].items()
        }
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise EvalError(f"{path}: not a results file ({type(exc).__name__}: {exc})") from None


def write_results(path: Path, results: Results) -> None:
    def row(metric: Metric) -> dict[str, Any]:
        data = {k: v for k, v in asdict(metric).items() if k != "suite"}
        return {k: round(v, 6) if isinstance(v, float) else v for k, v in data.items()}

    data = {
        "suites": {
            suite: {
                "date": results[suite].date,
                "run_id": results[suite].run_id,
                "notes": results[suite].notes,
                "metrics": [row(m) for m in results[suite].metrics],
            }
            for suite in SUITES
            if suite in results
        }
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def merge(old: Results, new: Results, run_id: str, today: str | None = None) -> Results:
    """`new` replaces its suites whole, so a metric that is no longer computed disappears."""
    date = today or datetime.now(UTC).date().isoformat()
    stamped = {
        suite: SuiteResult(result.metrics, result.notes, date, run_id)
        for suite, result in new.items()
    }
    return {**old, **stamped}


def save_to_db(engine: Engine, run_id: str, results: Results) -> None:
    with Session(engine) as session, session.begin():
        session.add_all(
            EvalResult(
                run_id=run_id,
                suite=m.suite,
                repo=m.repo,
                metric=m.name,
                value=m.value,
                ci_low=m.low,
                ci_high=m.high,
                n=m.n,
            )
            for result in results.values()
            for m in result.metrics
        )


# -- tables --------------------------------------------------------------------------------------


def show(value: float, unit: Unit) -> str:
    if math.isnan(value):
        return "n/a"
    if unit == "share":
        percent = value * 100
        # 99.95% must not read as 100%, nor 0.04% as 0%.
        text = f"{percent:.1f}"
        if (text == "100.0" and value < 1) or (text == "0.0" and value > 0):
            return f"{percent:.2f}%"
        return f"{text.removesuffix('.0')}%"
    if unit == "eur":
        return f"€{value:.3f}" if value < 0.1 else f"€{value:.2f}"
    if unit == "seconds":
        return f"{value:.1f} s"
    return f"{value:.2f}"


def _cell(metric: Metric | None, spec: Spec, *, interval: bool) -> str:
    if metric is None:
        return "-"
    text = show(metric.value, spec.unit)
    if interval and metric.low is not None and metric.high is not None and metric.low < metric.high:
        low, high = show(metric.low, spec.unit), show(metric.high, spec.unit)
        text += f" ({low} to {high})"
    return text


def _goal(spec: Spec, metric: Metric | None) -> str:
    if spec.goal is None:
        return ""
    sign = "≥" if spec.goal.at_least else "≤"
    if spec.goal.at_least and spec.goal.value == 1:
        sign = "="
    text = f"{sign} {show(spec.goal.value, spec.unit)}"
    return (
        text if metric is None else f"{text}: {'met' if spec.goal.met(metric.value) else 'missed'}"
    )


def _short(repo: str) -> str:
    return repo.rsplit("/", 1)[-1]


def _repos(results: Results) -> list[str]:
    return sorted({m.repo for r in results.values() for m in r.metrics if m.repo})


def _table(results: Results, specs: Iterable[Spec], *, interval: bool) -> list[str]:
    repos = _repos(results)
    found = {(m.suite, m.name, m.repo): m for r in results.values() for m in r.metrics}
    rows = []
    for spec in specs:
        overall = found.get((spec.suite, spec.name, None))
        if overall is None:
            continue
        cells = [_cell(found.get((spec.suite, spec.name, r)), spec, interval=False) for r in repos]
        value = _cell(overall, spec, interval=interval)
        rows.append([spec.label, _goal(spec, overall), value, f"{overall.n:,}", *cells])
    if not rows:
        return []
    head = ["Metric", "Target", "All (95% interval)" if interval else "All", "n"]
    head += [_short(r) for r in repos]
    return [_row(head), "|" + "---|" * len(head), *map(_row, rows)]


def _row(cells: Sequence[str]) -> str:
    return f"| {' | '.join(cells)} |"


def results_markdown(results: Results) -> str:
    out = [
        "# Results",
        "",
        "Generated by `warden eval run` and `warden eval report` from `results.json` "
        "(spec: docs/specs/m5-evals.md). Don't edit by hand.",
        "",
        "Intervals are 95% percentile bootstrap intervals (2,000 resamples); `n` is the number of "
        "sentences, questions, answers or citations behind the combined number.",
    ]
    for suite, title in SUITES.items():
        if suite not in results:
            continue
        result = results[suite]
        out += ["", f"## {title}", "", f"Measured {result.date}."]
        out += [f"- **{name}:** {text}" for name, text in result.notes.items()]
        table = _table({suite: result}, [s for s in CATALOGUE if s.suite == suite], interval=True)
        out += ["", *table] if table else []
    return "\n".join(out) + "\n"


def readme_block(results: Results) -> str:
    """What stands between the README's markers."""
    table = _table(results, [s for s in CATALOGUE if s.headline], interval=True)
    warnings = [r.notes["warning"] for r in results.values() if "warning" in r.notes]
    dates = sorted({r.date for r in results.values()})
    measured = dates[0] if len(dates) == 1 else f"{dates[0]} to {dates[-1]}" if dates else "never"
    out = [*table, "", f"Measured {measured}. All metrics, and how they are defined: "]
    out[-1] += f"[{RESULTS_MD.as_posix()}]({RESULTS_MD.as_posix()})."
    out += [f"\n**Note:** {w}" for w in warnings]
    return "\n".join(out)


def headline_block(results: Results) -> str:
    """The numbers of HEADLINES, large, each with one line that says what it is."""
    units = {(s.suite, s.name): s.unit for s in CATALOGUE}
    found = {(m.suite, m.name): m for r in results.values() for m in r.metrics if m.repo is None}
    shown = [(found[s, n], units[s, n], text) for s, n, text in HEADLINES if (s, n) in found]
    if not shown:
        return ""
    values = [show(metric.value, unit) for metric, unit, _ in shown]
    texts = [text.format(n=f"{metric.n:,}") for metric, _, text in shown]
    return "\n".join([_row(values), "|" + ":---:|" * len(shown), _row(texts)])


def update_readme(text: str, results: Results) -> str:
    text = _replace(text, START, END, readme_block(results))
    return _replace(text, HEADLINE_START, HEADLINE_END, headline_block(results))


def _replace(text: str, start: str, end: str, block: str) -> str:
    before, found_start, rest = text.partition(start)
    _, found_end, after = rest.partition(end)
    if not found_start or not found_end:
        raise EvalError(f"README.md has no {start} … {end} block")
    return f"{before}{start}\n{block}\n{end}{after}"


def publish(
    results: Results,
    *,
    json_path: Path = RESULTS_JSON,
    md_path: Path = RESULTS_MD,
    readme: Path = README,
) -> None:
    write_results(json_path, results)
    md_path.write_bytes(results_markdown(results).encode("utf-8"))
    text = readme.read_bytes().decode("utf-8")
    readme.write_bytes(update_readme(text, results).encode("utf-8"))
