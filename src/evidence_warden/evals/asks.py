"""Ask the golden questions and keep the answers (spec: m5-evals, scope 2 and 4).

Each answer is one JSON line, saved as soon as it is known, so an interrupted run continues where
it stopped. An answer from another model than the one asked for (the proxy's fallback) is not
kept: a silent switch would corrupt the measurement.
"""

import json
import re
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from evidence_warden.agents.ask import AnswerEvent, Asker, AskResult, ErrorEvent
from evidence_warden.agents.schemas import Citation
from evidence_warden.golden import GoldenItem
from evidence_warden.guard.answers import UNCITED_MARK

ASKS_DIR = Path("evals/reports/ask")

_FOOTNOTE_DEFINITION = re.compile(r"^\[\^\d+\]: .*$", re.MULTILINE)
_FOOTNOTE = re.compile(r"\[\^(\d+)\]")


class EvalError(RuntimeError):
    """An eval can't run as asked, or a saved file can't be read."""


def write_jsonl(path: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    path.write_bytes(text.encode("utf-8"))


def append_jsonl(path: Path, row: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as out:
        out.write((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """The rows of `path`, or none if it doesn't exist."""
    if not path.exists():
        return []
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise EvalError(f"{path}:{number}: not JSON ({exc.msg})") from None
        if not isinstance(row, dict):
            raise EvalError(f"{path}:{number}: not a JSON object")
        rows.append(row)
    return rows


@dataclass(frozen=True)
class AskRow:
    """One golden question, answered."""

    question_id: str
    repo: str
    commit: str
    ask_id: str
    status: str
    answer: str
    """The checked answer, in Markdown with footnotes."""
    citations: list[dict[str, Any]]
    """[{path, start, end}], in footnote order."""
    dropped: int
    uncited: int
    truncated: bool
    steps: int
    tool_calls: int
    alias: str
    model: str
    effort: str | None
    prompt_version: str
    cost_usd: float
    seconds: float
    first_token_seconds: float | None

    @classmethod
    def from_result(cls, question_id: str, result: AskResult) -> "AskRow":
        checked = result.checked
        return cls(
            question_id=question_id,
            repo=result.repo,
            commit=result.commit,
            ask_id=result.ask_id,
            status=checked.status,
            answer=checked.markdown,
            citations=[{"path": c.path, "start": c.start, "end": c.end} for c in checked.citations],
            dropped=len(checked.dropped),
            uncited=checked.uncited,
            truncated=checked.truncated,
            steps=result.steps,
            tool_calls=len(result.tool_calls),
            alias=result.alias,
            model=result.model,
            effort=result.effort,
            prompt_version=result.prompt_version,
            cost_usd=round(result.cost_usd, 6),
            seconds=round(result.seconds, 3),
            first_token_seconds=(
                None if result.first_token_seconds is None else round(result.first_token_seconds, 3)
            ),
        )

    def cites(self) -> tuple[Citation, ...]:
        return tuple(Citation.model_validate(c) for c in self.citations)

    def text(self) -> str:
        return plain_answer(self.answer, self.cites())


def plain_answer(markdown: str, citations: Sequence[Citation]) -> str:
    """The answer with each footnote as `[path:start-end]`, and without the "uncited" marks: what
    the judge and the owner read. The marks would tell them what the check already decided."""

    def cite(match: re.Match[str]) -> str:
        number = int(match.group(1))
        if not 1 <= number <= len(citations):
            return ""
        c = citations[number - 1]
        return f"[{c.path}:{c.start}]" if c.start == c.end else f"[{c.path}:{c.start}-{c.end}]"

    text = _FOOTNOTE_DEFINITION.sub("", markdown)
    return _FOOTNOTE.sub(cite, text).replace(UNCITED_MARK, "").strip()


def asks_path(alias: str, effort: str, prompt_version: str, directory: Path = ASKS_DIR) -> Path:
    """`<alias>-<effort>-<asker prompt version>.jsonl`; the version is the prompt's, not the
    tools' (both are in every row)."""
    return directory / f"{alias}-{effort}-{prompt_version.split('+')[0]}.jsonl"


def read_asks(path: Path) -> dict[str, AskRow]:
    rows = {}
    for data in read_jsonl(path):
        try:
            row = AskRow(**data)
        except TypeError as exc:
            raise EvalError(f"{path}: {exc}") from None
        rows[row.question_id] = row
    return rows


@dataclass
class AskRun:
    rows: dict[str, AskRow] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    """Question id → why it has no answer."""
    new_cost_usd: float = 0.0


MakeAsker = Callable[[GoldenItem, str], Asker]
"""(question, ask id) → an agent on the question's repository."""


def run_asks(
    items: Sequence[GoldenItem],
    make: MakeAsker,
    path: Path,
    *,
    new_id: Callable[[], str],
    save: Callable[[AskResult], None] = lambda _: None,
    done: Callable[[AskRow], None] = lambda _: None,
    concurrency: int = 4,
    budget_usd: float | None = None,
) -> AskRun:
    """Answer every item that `path` has no answer for. Stops starting new questions once
    `budget_usd` is spent."""
    run = AskRun(rows={i: r for i, r in read_asks(path).items() if i in {x.id for x in items}})
    lock = threading.Lock()

    def one(item: GoldenItem) -> None:
        with lock:
            if budget_usd is not None and run.new_cost_usd >= budget_usd:
                run.failed[item.id] = f"not asked: the budget of ${budget_usd:.2f} is spent"
                return
        ask_id = new_id()
        asker = make(item, ask_id)
        result: AskResult | None = None
        error = "the agent stopped without an answer"
        for event in asker.run(item.question, ask_id=ask_id):
            if isinstance(event, AnswerEvent):
                result = event.result
            elif isinstance(event, ErrorEvent):
                error = event.message
        with lock:
            if result is None:
                run.failed[item.id] = error
                return
            run.new_cost_usd += result.cost_usd
            save(result)
            others = {r.model for r in result.records if r.ok} - {asker.choice.model}
            if others:
                run.failed[item.id] = (
                    f"answered by {', '.join(sorted(others))} instead of {asker.choice.model}: "
                    "not used"
                )
                return
            row = AskRow.from_result(item.id, result)
            append_jsonl(path, asdict(row))
            run.rows[item.id] = row
            done(row)

    todo = [item for item in items if item.id not in run.rows]
    with ThreadPoolExecutor(max(1, concurrency)) as pool:
        for future in [pool.submit(one, item) for item in todo]:
            future.result()
    return run
