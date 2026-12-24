"""The golden questions (spec: docs/specs/m4-ask-mcp.md, scope 9).

Real questions from the demo repositories' issues and discussions, rewritten to stand alone,
each with a reference answer written from the code at the pinned commit, the files that
answer it and the line ranges that prove it. M5 scores retrieval and Ask quality on them.

Two checks: `shape_problems` needs only the files and `evals/repos.toml`; `index_problems`
compares one repository's items with its index.
"""

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import Engine

from evidence_warden.agents.ask import MAX_QUESTION_CHARS
from evidence_warden.agents.context import load_repo_view
from evidence_warden.index.pipeline import RepoConfig
from evidence_warden.index.search import SearchError
from evidence_warden.tools.repo import path_problem

GOLDEN_DIR = Path("evals/datasets/golden_questions")
TUNE_PATH = Path("evals/datasets/golden_tune.txt")
MIN_PER_REPO = 15
MAX_PER_REPO = 20
MIN_TOTAL = 50
MIN_UNANSWERABLE = 2
MAX_UNANSWERABLE = 3

_SHA = re.compile(r"^[0-9a-f]{40}$")


class GoldenError(ValueError):
    """A golden file cannot be read."""


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    start: Annotated[int, Field(ge=1)]
    end: Annotated[int, Field(ge=1)]

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.end < self.start:
            raise ValueError(f"evidence {self.path}:{self.start}-{self.end} ends before it starts")
        return self


class GoldenItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: Annotated[str, Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")]
    repo: str
    commit: str
    question: Annotated[str, Field(min_length=1, max_length=MAX_QUESTION_CHARS)]
    answerable: bool
    reference_answer: Annotated[str, Field(min_length=1)]
    files: tuple[str, ...]
    evidence: tuple[Evidence, ...]
    source: str
    note: str = ""


def golden_path(repo: str, directory: Path = GOLDEN_DIR) -> Path:
    """`owner/name` → `<directory>/<name>.jsonl`."""
    return directory / f"{repo.rsplit('/', 1)[-1]}.jsonl"


def tuning_ids(path: Path = TUNE_PATH) -> frozenset[str]:
    """The questions the Ask agent may be tuned on (m5-evals, scope 5); the rest are held out."""
    if not path.exists():
        raise GoldenError(f"{path} does not exist")
    lines = (line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    return frozenset(line for line in lines if line and not line.startswith("#"))


def load_items(path: Path) -> list[GoldenItem]:
    """The items of one golden file; GoldenError names the first bad line."""
    if not path.exists():
        raise GoldenError(f"{path} does not exist")
    items = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            items.append(GoldenItem.model_validate(json.loads(line)))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise GoldenError(f"{path}:{number}: {exc}") from None
    return items


def item_problems(item: GoldenItem, config: RepoConfig) -> list[str]:
    """What is wrong with one item, judged without the index."""
    problems = []
    if item.repo != config.name:
        problems.append(f"repo is {item.repo!r}, not {config.name!r}")
    if not _SHA.match(item.commit):
        problems.append("commit is not a full SHA")
    elif item.commit != config.commit:
        problems.append(f"commit {item.commit[:12]} is not the pin {str(config.commit)[:12]}")
    prefixes = tuple(
        f"https://github.com/{config.name}/{kind}/" for kind in ("issues", "discussions")
    )
    if not item.source.startswith(prefixes) or not item.source.rsplit("/", 1)[-1].isdigit():
        problems.append(f"source {item.source!r} is not an issue or discussion of {config.name}")
    if len(set(item.files)) != len(item.files):
        problems.append("files are repeated")
    for path in item.files:
        if problem := path_problem(path):
            problems.append(f"file {path!r}: {problem}")
    if item.answerable:
        if not item.files:
            problems.append("an answerable item lists no files")
        if not item.evidence:
            problems.append("an answerable item has no evidence")
        for ev in item.evidence:
            if ev.path not in item.files:
                problems.append(f"evidence {ev.path}:{ev.start}-{ev.end} is not in a listed file")
    elif item.files or item.evidence:
        problems.append("an unanswerable item lists files or evidence")
    return [f"{item.id}: {p}" for p in problems]


def shape_problems(
    items_by_repo: Mapping[str, Sequence[GoldenItem]], configs: Mapping[str, RepoConfig]
) -> list[str]:
    """Shape, counts, ids and pins of the whole set (A7)."""
    problems = []
    seen: set[str] = set()
    total = 0
    for repo, items in items_by_repo.items():
        config = configs.get(repo.lower())
        if config is None:
            problems.append(f"{repo}: not in evals/repos.toml")
            continue
        total += len(items)
        if not MIN_PER_REPO <= len(items) <= MAX_PER_REPO:
            problems.append(f"{repo}: {len(items)} items, not {MIN_PER_REPO}-{MAX_PER_REPO}")
        unanswerable = sum(not item.answerable for item in items)
        if not MIN_UNANSWERABLE <= unanswerable <= MAX_UNANSWERABLE:
            problems.append(
                f"{repo}: {unanswerable} unanswerable items, not "
                f"{MIN_UNANSWERABLE}-{MAX_UNANSWERABLE}"
            )
        for item in items:
            if item.id in seen:
                problems.append(f"{item.id}: the id is used twice")
            seen.add(item.id)
            problems.extend(item_problems(item, config))
    if total < MIN_TOTAL:
        problems.append(f"{total} items in all, fewer than {MIN_TOTAL}")
    return problems


def index_problems(
    items: Sequence[GoldenItem], *, commit: str, line_counts: Mapping[str, int]
) -> list[str]:
    """Items that don't fit the index of their repository: the commit, the files, the lines."""
    problems = []
    for item in items:
        if item.commit != commit:
            problems.append(
                f"{item.id}: commit {item.commit[:12]} is not the indexed {commit[:12]}"
            )
        for path in item.files:
            if path not in line_counts:
                problems.append(f"{item.id}: {path} is not an indexed file")
        for ev in item.evidence:
            count = line_counts.get(ev.path)
            if count is not None and ev.end > count:
                problems.append(
                    f"{item.id}: evidence {ev.path}:{ev.start}-{ev.end} is past the end of "
                    f"the file ({count} lines)"
                )
    return problems


def check_index(engine: Engine, repo: str, items: Sequence[GoldenItem]) -> list[str]:
    """`index_problems` against the most recently indexed commit of `repo`."""
    try:
        view = load_repo_view(engine, repo)
    except SearchError as exc:
        return [f"{repo}: {exc}"]
    line_counts = {path: len(lines) for path, lines in view.files.items()}
    return index_problems(items, commit=view.commit, line_counts=line_counts)
