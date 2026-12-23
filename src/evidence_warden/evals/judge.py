"""The judge that grades Ask answers (spec: m5-evals, scope 4).

One structured call per answer. The judge sees the question, the reference answer, the answer and
the code it cites, but not which model answered.
"""

import re
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from evidence_warden import llm
from evidence_warden.agents.context import RepoView
from evidence_warden.agents.messages import data_messages
from evidence_warden.agents.prompts import load_prompt
from evidence_warden.agents.schemas import CORRECTNESS, GROUNDEDNESS, Citation, JudgeOutput
from evidence_warden.agents.structured import (
    CompleteFn,
    ModelChoice,
    RunRecord,
    RunSink,
    call_structured,
)
from evidence_warden.agents.verifier import (
    MAX_REASON_CHARS,
    VerifyClaim,
    batch_excerpt,
    claim_ranges,
)
from evidence_warden.evals.asks import EvalError, append_jsonl, read_jsonl

JUDGE_MAX_TOKENS = 16_000

_ANSWER_TAG = re.compile(r"<(\s*/?\s*)answer", re.IGNORECASE)


def escape_answer(text: str) -> str:
    """The answer can't close its own `<answer>` block."""
    return _ANSWER_TAG.sub(lambda m: f"&lt;{m.group(1)}answer", text)


@dataclass(frozen=True)
class ToGrade:
    """One answer, as the judge sees it."""

    key: str
    repo: str
    question: str
    reference: str
    answer: str
    """With citations as `[path:start-end]` (asks.plain_answer)."""
    citations: tuple[Citation, ...]


@dataclass(frozen=True)
class Grade:
    key: str
    correctness: str
    correctness_reason: str
    groundedness: str
    groundedness_reason: str
    model: str
    """The judge model: a grade from another one is never reused."""
    cost_usd: float = 0.0


@dataclass
class GradeRun:
    grades: dict[str, Grade] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    records: list[RunRecord] = field(default_factory=list)
    """The calls of this run only; earlier grades keep their cost in `Grade.cost_usd`."""


def cited_code(view: RepoView, citations: Sequence[Citation]) -> str:
    """The cited lines ± 3 and the enclosing headers, as the verifier sees a claim's."""
    return batch_excerpt(view, claim_ranges(view, VerifyClaim("", "", tuple(citations))))


def _reason(text: str) -> str:
    line = re.sub(r"\s+", " ", text).strip()
    return line if len(line) <= MAX_REASON_CHARS else line[: MAX_REASON_CHARS - 1].rstrip() + "…"


@dataclass
class Judge:
    views: Mapping[str, RepoView]
    choice: ModelChoice
    sink: Callable[[str, RunRecord], None]
    """(repository, record)"""
    complete: CompleteFn = llm.complete

    def __post_init__(self) -> None:
        self.prompt = load_prompt("judge")
        self.prompt_version = self.prompt.version
        self.system = self.prompt.render(
            "system",
            correctness=self.prompt.section("correctness"),
            groundedness=self.prompt.section("groundedness"),
        )

    def messages(self, item: ToGrade) -> list[dict[str, Any]]:
        view = self.views[item.repo]
        task = self.prompt.render(
            "task",
            question=item.question,
            reference=item.reference,
            answer=escape_answer(item.answer),
        )
        return data_messages(
            self.system,
            cited_code(view, item.citations),
            source=f"{view.name}@{view.commit[:12]}",
            task=task,
            cache=False,
        )

    def grade(self, item: ToGrade, sink: RunSink) -> Grade:
        costs: list[float] = []

        def record(run: RunRecord) -> None:
            costs.append(run.cost_usd)
            sink(run)

        output = call_structured(
            JudgeOutput,
            self.messages(item),
            choice=self.choice,
            kind="judge",
            prompt_version=self.prompt_version,
            page_slug=None,
            sink=record,
            max_tokens=JUDGE_MAX_TOKENS,
            complete=self.complete,
        )
        return Grade(
            item.key,
            output.correctness,
            _reason(output.correctness_reason),
            output.groundedness,
            _reason(output.groundedness_reason),
            self.choice.model,
            round(sum(costs), 6),
        )

    def run(self, items: Sequence[ToGrade], path: Path, *, concurrency: int = 4) -> GradeRun:
        """Grade every item that `path` has no grade from this model for; each is saved at once."""
        wanted = {item.key for item in items}
        saved = read_grades(path, self.choice.model)
        run = GradeRun({k: g for k, g in saved.items() if k in wanted})
        lock = threading.Lock()

        def one(item: ToGrade) -> None:
            def sink(record: RunRecord) -> None:
                with lock:
                    run.records.append(record)
                self.sink(item.repo, record)

            try:
                grade = self.grade(item, sink)
            except Exception as exc:  # one failed grade must not lose the others
                with lock:
                    run.failed[item.key] = f"{type(exc).__name__}: {exc}"
                return
            with lock:
                append_jsonl(path, asdict(grade))
                run.grades[item.key] = grade

        todo = [item for item in items if item.key not in run.grades]
        with ThreadPoolExecutor(max(1, concurrency)) as pool:
            for future in [pool.submit(one, item) for item in todo]:
                future.result()
        return run


def read_grades(path: Path, model: str | None = None) -> dict[str, Grade]:
    """The saved grades by item; only those of `model`, if given."""
    grades = {}
    for data in read_jsonl(path):
        try:
            grade = Grade(**data)
        except TypeError as exc:
            raise EvalError(f"{path}: {exc}") from None
        if grade.correctness not in CORRECTNESS or grade.groundedness not in GROUNDEDNESS:
            raise EvalError(f"{path}: unknown label for {grade.key}")
        if model is None or grade.model == model:
            grades[grade.key] = grade
    return grades
