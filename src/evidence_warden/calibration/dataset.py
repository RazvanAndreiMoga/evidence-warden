"""The calibration set and the owner's labels (spec: m3-verify, scope 9 and 10).

Per repository, `per_repo` published claims are drawn at random, and `altered` other random claims
are rewritten so that one detail is false. The sample never looks at the verifier. Items keep
their repository and commit, so they stay valid after their pages are rewritten.
"""

import json
import random
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from evidence_warden.agents.context import RepoView
from evidence_warden.agents.schemas import LABELS, AlteredClaim, Citation
from evidence_warden.agents.verifier import VerifyClaim
from evidence_warden.guard.citations import check_claim

SET_PATH = Path("evals/datasets/calibration_set.jsonl")
LABELS_PATH = Path("evals/datasets/labelled_claims.jsonl")
DEFAULT_SEED = 2026
PER_REPO = 40
ALTERED = 10
MAX_ALTER_FAILURES = 5

Origin = Literal["page", "altered", "miscited"]


class CalibrationError(RuntimeError):
    """The set cannot be built or used as asked."""


@dataclass(frozen=True)
class Item:
    id: str
    repo: str
    commit: str
    page: str
    origin: Origin
    text: str
    citations: tuple[Citation, ...]
    source_text: str = ""
    """Altered and miscited items: the true claim it was made from. Never shown to the labeller."""
    change: str = ""
    """Altered and miscited items: what was made false. Never shown to the labeller."""

    def as_json(self) -> dict[str, object]:
        data = asdict(self)
        data["citations"] = [c.model_dump() for c in self.citations]
        return data

    @classmethod
    def from_json(cls, data: dict[str, object]) -> "Item":
        raw = data["citations"]
        if not isinstance(raw, list):
            raise CalibrationError(f"item {data.get('id')!r} has no citation list")
        fields = {k: v for k, v in data.items() if k != "citations"}
        return cls(**fields, citations=tuple(Citation.model_validate(c) for c in raw))  # type: ignore[arg-type]

    def claim(self) -> VerifyClaim:
        return VerifyClaim(self.id, self.text, self.citations, self.page)


@dataclass(frozen=True)
class HumanLabel:
    item: str
    label: str
    note: str
    labelled_at: str


def _write_jsonl(path: Path, rows: Iterable[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    path.write_bytes(text.encode("utf-8"))


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise CalibrationError(f"{path}:{number}: not JSON ({exc.msg})") from None
    return rows


def write_items(path: Path, items: Sequence[Item]) -> None:
    _write_jsonl(path, (item.as_json() for item in items))


def read_items(path: Path = SET_PATH) -> list[Item]:
    items = [Item.from_json(row) for row in _read_jsonl(path)]
    if not items:
        raise CalibrationError(f"{path} has no items: run `warden calibration build` first")
    return items


def read_labels(path: Path = LABELS_PATH) -> dict[str, HumanLabel]:
    """The owner's labels by item; a later line for the same item replaces an earlier one."""
    labels: dict[str, HumanLabel] = {}
    for row in _read_jsonl(path):
        label = HumanLabel(
            str(row["item"]), str(row["label"]), str(row.get("note", "")), str(row["labelled_at"])
        )
        if label.label not in LABELS:
            raise CalibrationError(f"{path}: unknown label {label.label!r} for {label.item}")
        labels[label.item] = label
    return labels


def append_label(path: Path, item: str, label: str, note: str = "") -> HumanLabel:
    """Save one label at once, so an interrupted session loses nothing."""
    if label not in LABELS:
        raise CalibrationError(f"unknown label {label!r}")
    record = HumanLabel(item, label, note, datetime.now(UTC).isoformat(timespec="seconds"))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as out:
        out.write((json.dumps(asdict(record), ensure_ascii=False) + "\n").encode("utf-8"))
    return record


# -- building the set ----------------------------------------------------------------------------

AlterFn = Callable[[RepoView, VerifyClaim], AlteredClaim]


@dataclass(frozen=True)
class RepoSource:
    view: RepoView
    claims: list[VerifyClaim]
    """The repository's published claims."""


def _altered(view: RepoView, claim: VerifyClaim, result: AlteredClaim) -> bool:
    text = result.text.strip()
    if not text or text == claim.text.strip():
        return False
    return check_claim(text, claim.citations, view.files, view.enclosing_names).valid


def build_set(
    sources: Sequence[RepoSource],
    alter: AlterFn,
    *,
    seed: int = DEFAULT_SEED,
    per_repo: int = PER_REPO,
    altered: int = ALTERED,
) -> list[Item]:
    """The calibration set: for each repository, `per_repo` random claims and `altered` claims
    made false from other random claims; all shuffled together and numbered in that order."""
    rng = random.Random(seed)  # noqa: S311 - reproducible sampling, not security
    items: list[Item] = []
    for source in sorted(sources, key=lambda s: s.view.name):
        view = source.view
        pool = sorted(
            source.claims, key=lambda c: (c.page, int(c.key) if c.key.isdigit() else 0, c.key)
        )
        if len(pool) < per_repo + altered:
            raise CalibrationError(
                f"{view.name} has {len(pool)} published claims; the set needs {per_repo + altered}"
            )
        rng.shuffle(pool)
        for claim in pool[:per_repo]:
            items.append(
                Item("", view.name, view.commit, claim.page, "page", claim.text, claim.citations)
            )
        made = failures = 0
        for claim in pool[per_repo:]:
            if made == altered:
                break
            try:
                result: AlteredClaim | None = alter(view, claim)
            except Exception:  # a failed alteration falls through to the next claim (spec)
                result = None
            if result is None or not _altered(view, claim, result):
                failures += 1
                if failures >= MAX_ALTER_FAILURES:
                    raise CalibrationError(
                        f"{view.name}: {failures} alterations in a row failed the checks"
                    )
                continue
            failures = 0
            made += 1
            items.append(
                Item(
                    "",
                    view.name,
                    view.commit,
                    claim.page,
                    "altered",
                    result.text.strip(),
                    claim.citations,
                    source_text=claim.text,
                    change=result.change.strip(),
                )
            )
        if made < altered:
            raise CalibrationError(f"{view.name}: ran out of claims to alter ({made}/{altered})")
    rng.shuffle(items)
    width = max(3, len(str(len(items))))
    return [replace(item, id=f"cal-{n:0{width}d}") for n, item in enumerate(items, 1)]
