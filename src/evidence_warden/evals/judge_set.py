"""The answers the owner labels, to choose the judge (spec: m5-evals, scope 4).

30 answers to 30 different golden questions: a third from `asker`, a third from `cheap`, and a
third from `asker` with one fact made false, because an agreement score needs wrong answers too.
"""

import difflib
import random
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from evidence_warden import llm
from evidence_warden.agents.context import RepoView
from evidence_warden.agents.messages import data_messages
from evidence_warden.agents.prompts import Prompt, load_prompt
from evidence_warden.agents.schemas import CORRECTNESS, GROUNDEDNESS, AlteredAnswer, Citation
from evidence_warden.agents.structured import CompleteFn, ModelChoice, RunSink, call_structured
from evidence_warden.calibration.metrics import bootstrap_kappa, confusion, kappa
from evidence_warden.calibration.run import fmt
from evidence_warden.evals.asks import AskRow, EvalError, append_jsonl, read_jsonl, write_jsonl
from evidence_warden.evals.judge import Grade, ToGrade, cited_code, escape_answer
from evidence_warden.golden import GoldenItem

SET_PATH = Path("evals/datasets/judge_set.jsonl")
LABELS_PATH = Path("evals/datasets/labelled_answers.jsonl")
GRADES_DIR = Path("evals/reports/judge")
REPORT_PATH = Path("evals/reports/judge.md")

SEED = 2026
PER_REPO = 10
ALTER_MAX_TOKENS = 8_000
MIN_SIMILARITY = 0.85
"""An altered answer keeps at least this share of the original text."""
KAPPA_TARGET = 0.6

CANDIDATES = (llm.Alias.JUDGE, llm.Alias.JUDGE_ALT, llm.Alias.JUDGE_REF)
SAME_FAMILY = frozenset({llm.Alias.JUDGE_REF})
"""Candidates of the Ask agent's own model family: measured for reference, never chosen."""

Origin = Literal["asker", "cheap", "altered"]
ORIGINS: tuple[Origin, ...] = ("asker", "cheap", "altered")

_CITE = re.compile(r"\[[^\[\]\n]+:\d+(?:-\d+)?\]")


@dataclass(frozen=True)
class JudgeItem:
    id: str
    repo: str
    commit: str
    question_id: str
    question: str
    reference_answer: str
    answer: str
    """As the judge and the owner read it, with citations as `[path:start-end]`."""
    citations: tuple[Citation, ...]
    origin: Origin
    """Never shown to the labeller or the judge."""
    source_answer: str = ""
    change: str = ""

    def as_json(self) -> dict[str, Any]:
        return {**asdict(self), "citations": [c.model_dump() for c in self.citations]}

    def to_grade(self) -> ToGrade:
        return ToGrade(
            self.id, self.repo, self.question, self.reference_answer, self.answer, self.citations
        )


def write_set(path: Path, items: Sequence[JudgeItem]) -> None:
    write_jsonl(path, (item.as_json() for item in items))


def read_set(path: Path = SET_PATH) -> list[JudgeItem]:
    items = []
    for data in read_jsonl(path):
        cites = tuple(Citation.model_validate(c) for c in data.pop("citations"))
        items.append(JudgeItem(**data, citations=cites))
    if not items:
        raise EvalError(f"{path} has no answers: run `warden judge build` first")
    return items


# -- building ------------------------------------------------------------------------------------


def altered_ok(source: str, altered: str) -> bool:
    """Changed, but only a little, and with the same citations in the same order."""
    new = altered.strip()
    if not new or new == source.strip() or _CITE.findall(new) != _CITE.findall(source):
        return False
    matcher = difflib.SequenceMatcher(None, source.split(), new.split(), autojunk=False)
    return matcher.ratio() >= MIN_SIMILARITY


@dataclass
class AnswerAlterer:
    choice: ModelChoice
    sink: RunSink
    complete: CompleteFn = llm.complete

    def __post_init__(self) -> None:
        self.prompt: Prompt = load_prompt("answer_alterer")

    def __call__(self, view: RepoView, question: str, row: AskRow) -> AlteredAnswer:
        messages = data_messages(
            self.prompt.section("system"),
            cited_code(view, row.cites()),
            source=f"{view.name}@{view.commit[:12]}",
            task=self.prompt.render("task", question=question, answer=escape_answer(row.text())),
            cache=False,
        )
        return call_structured(
            AlteredAnswer,
            messages,
            choice=self.choice,
            kind="alter",
            prompt_version=self.prompt.version,
            page_slug=None,
            sink=self.sink,
            max_tokens=ALTER_MAX_TOKENS,
            complete=self.complete,
        )


@dataclass(frozen=True)
class Slot:
    question: GoldenItem
    origin: Origin


AnswerFn = Callable[[Sequence[Slot]], Mapping[str, AskRow]]
"""Answers the slots' questions with `cheap` or `asker`; missing ids got no usable answer."""
AlterFn = Callable[[GoldenItem, AskRow], AlteredAnswer]


def quotas(repos: Sequence[str], per_repo: int) -> dict[str, dict[Origin, int]]:
    """How many answers of each origin each repository gives; the extra ones rotate, so that
    every origin gets the same number overall."""
    base, extra = divmod(per_repo, len(ORIGINS))
    return {
        repo: {origin: base + ((o - r) % len(ORIGINS) < extra) for o, origin in enumerate(ORIGINS)}
        for r, repo in enumerate(sorted(repos))
    }


def usable(row: AskRow) -> bool:
    return row.status in ("grounded", "partial") and not row.truncated


def build_judge_set(
    questions: Sequence[GoldenItem],
    answer: AnswerFn,
    alter: AlterFn,
    *,
    seed: int = SEED,
    per_repo: int = PER_REPO,
) -> list[JudgeItem]:
    """Each repository's questions are shuffled and dealt to the origins; a question that gets no
    usable answer (a refusal, a failed alteration) is replaced by the next one."""
    rng = random.Random(seed)  # noqa: S311 - reproducible sampling, not security
    repos = sorted({q.repo for q in questions})
    items: list[JudgeItem] = []
    spare: dict[str, list[GoldenItem]] = {}
    for repo in repos:
        pool = sorted((q for q in questions if q.repo == repo and q.answerable), key=lambda q: q.id)
        rng.shuffle(pool)
        spare[repo] = pool
    open_slots = [
        (repo, origin)
        for repo, wanted in quotas(repos, per_repo).items()
        for origin in ORIGINS
        for _ in range(wanted[origin])
    ]
    while open_slots:
        batch = []
        for repo, origin in open_slots:
            if not spare[repo]:
                raise EvalError(f"{repo}: not enough answerable questions for {per_repo} answers")
            batch.append(Slot(spare[repo].pop(0), origin))
        open_slots = []
        rows = answer(batch)
        for slot in batch:
            row = rows.get(slot.question.id)
            item = _item(slot, row, alter) if row is not None and usable(row) else None
            if item is None:
                open_slots.append((slot.question.repo, slot.origin))
            else:
                items.append(item)
    rng.shuffle(items)
    return [replace(item, id=f"ans-{n:02d}") for n, item in enumerate(items, 1)]


def _item(slot: Slot, row: AskRow, alter: AlterFn) -> JudgeItem | None:
    q = slot.question
    source = row.text()
    item = JudgeItem(
        "",
        q.repo,
        q.commit,
        q.id,
        q.question,
        q.reference_answer,
        source,
        row.cites(),
        slot.origin,
    )
    if slot.origin != "altered":
        return item
    try:
        altered = alter(q, row)
    except Exception:  # a failed alteration falls through to the next question
        return None
    if not altered_ok(source, altered.answer):
        return None
    return replace(
        item, answer=altered.answer.strip(), source_answer=source, change=altered.change.strip()
    )


# -- the owner's labels --------------------------------------------------------------------------


@dataclass(frozen=True)
class AnswerLabel:
    item: str
    correctness: str
    groundedness: str
    note: str
    labelled_at: str


def append_answer_label(
    path: Path, item: str, correctness: str, groundedness: str, note: str = ""
) -> AnswerLabel:
    if correctness not in CORRECTNESS or groundedness not in GROUNDEDNESS:
        raise EvalError(f"unknown label {correctness!r} or {groundedness!r}")
    label = AnswerLabel(
        item, correctness, groundedness, note, datetime.now(UTC).isoformat(timespec="seconds")
    )
    append_jsonl(path, asdict(label))
    return label


def read_answer_labels(path: Path = LABELS_PATH) -> dict[str, AnswerLabel]:
    """By item; a later line for the same item replaces an earlier one."""
    labels = {}
    for data in read_jsonl(path):
        try:
            label = AnswerLabel(**data)
        except TypeError as exc:
            raise EvalError(f"{path}: {exc}") from None
        if label.correctness not in CORRECTNESS or label.groundedness not in GROUNDEDNESS:
            raise EvalError(f"{path}: unknown label for {label.item}")
        labels[label.item] = label
    return labels


# -- choosing the judge --------------------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    alias: str
    model: str
    effort: str | None
    same_family: bool
    """The Ask agent's own family: measured for reference, never chosen."""
    grades: dict[str, Grade]

    @property
    def cost_usd(self) -> float:
        return sum(g.cost_usd for g in self.grades.values())

    def pairs(self, labels: Mapping[str, AnswerLabel], field: str) -> list[tuple[str, str]]:
        """(owner, candidate) for `field`: correctness or groundedness."""
        return [
            (str(getattr(labels[key], field)), str(getattr(grade, field)))
            for key, grade in sorted(self.grades.items())
            if key in labels
        ]

    def kappas(self, labels: Mapping[str, AnswerLabel]) -> tuple[float, float]:
        return (
            kappa(self.pairs(labels, "correctness")),
            kappa(self.pairs(labels, "groundedness")),
        )


def choose(
    candidates: Sequence[Candidate], labels: Mapping[str, AnswerLabel], default: str = "judge"
) -> tuple[str, str]:
    """(alias, why), by the rule fixed in the spec before the labels existed."""
    allowed = {c.alias: c for c in candidates if not c.same_family}
    if default in allowed and min(allowed[default].kappas(labels)) >= KAPPA_TARGET:
        return default, f"its kappa is at least {KAPPA_TARGET} on both labels"
    best = max(allowed.values(), key=lambda c: sum(c.kappas(labels)))
    why = "the highest mean kappa among the candidates outside the Ask agent's model family"
    if min(best.kappas(labels)) < KAPPA_TARGET:
        why += f"; it stays below {KAPPA_TARGET} on at least one label"
    return best.alias, why


def caught(candidate: Candidate, items: Sequence[JudgeItem]) -> tuple[int, int]:
    """(altered answers it didn't call correct, altered answers it graded)."""
    graded = candidate.grades
    grades = [graded[i.id] for i in items if i.origin == "altered" and i.id in graded]
    return sum(g.correctness != "correct" for g in grades), len(grades)


def judge_markdown(
    candidates: Sequence[Candidate],
    items: Sequence[JudgeItem],
    labels: Mapping[str, AnswerLabel],
) -> str:
    alias, why = choose(candidates, labels)
    out = [
        "# Choosing the judge",
        "",
        "Generated by `warden judge compare` (spec: docs/specs/m5-evals.md, scope 4). "
        f"{len(items)} answers, {sum(i.id in labels for i in items)} labelled by the owner: "
        + ", ".join(f"{sum(i.origin == o for i in items)} {o}" for o in ORIGINS)
        + ".",
        "",
        f"**Chosen:** `{alias}` ({why}).",
        "",
        "| Candidate | Model | Kappa, correctness | Kappa, groundedness | Altered answers caught "
        "| Cost |",
        "|---|---|---|---|---|---|",
    ]
    for c in candidates:
        cells = []
        for name in ("correctness", "groundedness"):
            pairs = c.pairs(labels, name)
            low, high = bootstrap_kappa(pairs)
            cells.append(f"{fmt(kappa(pairs))} ({fmt(low)} to {fmt(high)})")
        found, total = caught(c, items)
        note = " (same family, reference only)" if c.same_family else ""
        out.append(
            f"| `{c.alias}`{note} | `{c.model}`, {c.effort} | {cells[0]} | {cells[1]} "
            f"| {found} of {total} | ${c.cost_usd:.2f} |"
        )
    for c in candidates:
        for name, names in (("correctness", CORRECTNESS), ("groundedness", GROUNDEDNESS)):
            table = confusion(c.pairs(labels, name), names)
            out += [
                "",
                f"## `{c.alias}`: {name}",
                "",
                "| Owner \\ judge | " + " | ".join(names) + " |",
                "|---|" + "---|" * len(names),
                *(
                    f"| {row} | " + " | ".join(str(table[row][col]) for col in names) + " |"
                    for row in names
                ),
            ]
    return "\n".join(out) + "\n"
