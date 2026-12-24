"""Two more calibration sets for the verifier (spec: m5-evals, scope 3).

`natural` holds published claims drawn by the label `warden verify` gave them, for the owner to
label: it measures the verifier on the writer's own mistakes, which the first set (`main`) had
only as planted errors. `miscited` holds true claims cited against another claim's lines, so the
right label is known without anyone labelling them.
"""

import random
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

from evidence_warden.agents.context import RepoView
from evidence_warden.agents.schemas import LABELS, Citation
from evidence_warden.agents.verifier import Verdict, VerifyClaim
from evidence_warden.calibration.dataset import (
    DEFAULT_SEED,
    CalibrationError,
    HumanLabel,
    Item,
)
from evidence_warden.guard.citations import check_claim

DATASETS = Path("evals/datasets")
REPORTS = Path("evals/reports")

NATURAL_COUNTS: dict[str, int] = {"contradicted": 20, "plausible": 10, "confirmed": 15}
MISCITED_PER_REPO = 10


class SetName(StrEnum):
    MAIN = "main"
    NATURAL = "natural"
    MISCITED = "miscited"


NATURAL_SET = DATASETS / "calibration_natural.jsonl"
NATURAL_LABELS = DATASETS / "labelled_natural.jsonl"
NATURAL_VERDICTS = REPORTS / "calibration" / "natural-verify.jsonl"
NATURAL_REPORT = REPORTS / "calibration-natural.md"
MISCITED_SET = DATASETS / "calibration_miscited.jsonl"
MISCITED_REPORT = REPORTS / "calibration-miscited.md"


@dataclass(frozen=True)
class LabelledSource:
    """One repository's published claims with the labels `warden verify` gave them."""

    view: RepoView
    claims: list[tuple[VerifyClaim, Verdict]]


Key = tuple[str, str, tuple[tuple[str, int, int], ...]]


def claim_key(repo: str, text: str, citations: Iterable[Citation]) -> Key:
    return repo, text.strip(), tuple((c.path, c.start, c.end) for c in citations)


def used_keys(items: Iterable[Item]) -> set[Key]:
    """The claims behind `items`: their own text, and the source of an altered one."""
    keys = set()
    for item in items:
        keys.add(claim_key(item.repo, item.text, item.citations))
        if item.source_text:
            keys.add(claim_key(item.repo, item.source_text, item.citations))
    return keys


def shares(total: int, parts: int) -> list[int]:
    """`total` split into `parts` whole numbers that differ by at most one, largest first."""
    base, extra = divmod(total, parts)
    return [base + (n < extra) for n in range(parts)]


def _pool(source: LabelledSource, label: str, used: set[Key]) -> list[tuple[VerifyClaim, Verdict]]:
    name = source.view.name
    return sorted(
        (
            (claim, verdict)
            for claim, verdict in source.claims
            if verdict.label == label and claim_key(name, claim.text, claim.citations) not in used
        ),
        key=lambda pair: (pair[0].page, pair[0].text),
    )


def build_natural(
    sources: Sequence[LabelledSource],
    used: Iterable[Item],
    *,
    seed: int = DEFAULT_SEED,
    counts: Mapping[str, int] = NATURAL_COUNTS,
) -> tuple[list[Item], dict[str, Verdict]]:
    """Claims drawn per verifier label, and those labels by item id, kept apart from the items so
    that the labeller can't show them."""
    rng = random.Random(seed)  # noqa: S311 - reproducible sampling, not security
    ordered = sorted(sources, key=lambda s: s.view.name)
    taken = used_keys(used)
    drawn: list[tuple[Item, Verdict]] = []
    for label, total in counts.items():
        for source, wanted in zip(ordered, shares(total, len(ordered)), strict=True):
            view = source.view
            pool = _pool(source, label, taken)
            if len(pool) < wanted:
                raise CalibrationError(
                    f"{view.name} has {len(pool)} unused {label} claims; the set needs {wanted}"
                )
            for claim, verdict in rng.sample(pool, wanted):
                item = Item(
                    "", view.name, view.commit, claim.page, "page", claim.text, claim.citations
                )
                drawn.append((item, verdict))
    rng.shuffle(drawn)
    items = [replace(item, id=f"nat-{n:03d}") for n, (item, _) in enumerate(drawn, 1)]
    verdicts = {
        item.id: Verdict(item.id, verdict.label, verdict.reason)
        for item, (_, verdict) in zip(items, drawn, strict=True)
    }
    return items, verdicts


def _shows_no_name(view: RepoView, claim: VerifyClaim, citations: Sequence[Citation]) -> bool:
    """Whether the lines lack a name the claim mentions, so they can't show what it says."""
    result = check_claim(claim.text, citations, view.files, view.enclosing_names)
    return result.location_valid and any(e.check == "grounding" for e in result.errors)


def build_miscited(
    sources: Sequence[LabelledSource],
    used: Iterable[Item],
    *,
    seed: int = DEFAULT_SEED,
    per_repo: int = MISCITED_PER_REPO,
) -> list[Item]:
    """Confirmed claims, each cited against the lines of another claim from other files."""
    rng = random.Random(seed)  # noqa: S311 - reproducible sampling, not security
    taken = used_keys(used)
    items: list[Item] = []
    for source in sorted(sources, key=lambda s: s.view.name):
        view = source.view
        pool = [claim for claim, _ in _pool(source, "confirmed", taken)]
        donors = list(pool)
        rng.shuffle(pool)
        made = 0
        for claim in pool:
            if made == per_repo:
                break
            own = {c.path for c in claim.citations}
            others = [
                d
                for d in donors
                if own.isdisjoint(c.path for c in d.citations)
                and _shows_no_name(view, claim, d.citations)
            ]
            if not others:
                continue
            donor = rng.choice(others)
            made += 1
            items.append(
                Item(
                    "",
                    view.name,
                    view.commit,
                    claim.page,
                    "miscited",
                    claim.text,
                    donor.citations,
                    source_text=claim.text,
                    change="cites the lines of another claim: "
                    + ", ".join(f"{c.path}:{c.start}-{c.end}" for c in donor.citations),
                )
            )
        if made < per_repo:
            raise CalibrationError(f"{view.name}: only {made} of {per_repo} claims can be miscited")
    rng.shuffle(items)
    return [replace(item, id=f"mis-{n:03d}") for n, item in enumerate(items, 1)]


# -- reports -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class NaturalResult:
    """How the owner judged the claims the verifier gave each label."""

    owner_by_label: dict[str, Counter[str]]
    population: dict[str, int]
    """How many claims of the pages got each label, to weight the draw."""

    @property
    def labelled(self) -> int:
        return sum(sum(c.values()) for c in self.owner_by_label.values())

    def precision(self, label: str) -> tuple[int, int]:
        """(claims the owner gives the same label, claims drawn with it)."""
        counts = self.owner_by_label.get(label, Counter())
        return counts[label], sum(counts.values())

    def accepted(self, label: str = "contradicted") -> tuple[int, int]:
        """(claims with `label` that the owner calls confirmed or plausible, claims drawn)."""
        counts = self.owner_by_label.get(label, Counter())
        return counts["confirmed"] + counts["plausible"], sum(counts.values())

    def false_rate(self) -> float | None:
        """The share of all the pages' claims the owner would call contradicted, estimated by
        weighting each label's draw by its share of the pages."""
        total = 0
        false = 0.0
        for label, size in self.population.items():
            counts = self.owner_by_label.get(label, Counter())
            drawn = sum(counts.values())
            if drawn == 0:
                continue  # a label nobody drew (unverifiable, when there is none)
            total += size
            false += size * counts["contradicted"] / drawn
        return false / total if total else None


def natural_result(
    verdicts: Mapping[str, Verdict],
    labels: Mapping[str, HumanLabel],
    population: Mapping[str, int],
) -> NaturalResult:
    owner: dict[str, Counter[str]] = {label: Counter() for label in LABELS}
    for key, verdict in verdicts.items():
        if key in labels:
            owner[verdict.label][labels[key].label] += 1
    return NaturalResult(owner, dict(population))


def natural_markdown(result: NaturalResult, items: int) -> str:
    out = [
        "# Verifier on the writer's own errors",
        "",
        "Generated by `warden calibration report --set natural` (spec: docs/specs/m5-evals.md, "
        "scope 3). The claims were drawn by the label `warden verify` gave them, so the totals "
        "are not the rates of the pages.",
        "",
        f"Labelled by the owner: {result.labelled} of {items}.",
        "",
        "| Verifier's label | On the pages | Drawn | "
        + " | ".join(f"Owner: {label}" for label in LABELS)
        + " |",
        "|---|---|---|" + "---|" * len(LABELS),
    ]
    for label in LABELS:
        counts = result.owner_by_label.get(label, Counter())
        cells = " | ".join(str(counts[owner]) for owner in LABELS)
        out.append(
            f"| {label} | {result.population.get(label, 0)} | {sum(counts.values())} | {cells} |"
        )
    right, drawn = result.precision("contradicted")
    accepted, _ = result.accepted("contradicted")
    rate = result.false_rate()
    out += [
        "",
        f"- **When the verifier rejects a sentence,** the owner agrees that it is false in "
        f"{right} of {drawn}, and accepts it (confirmed or plausible) in {accepted}.",
        "- **False sentences on the pages before rewriting,** weighting each label by its share: "
        + ("n/a" if rate is None else f"{rate:.1%}")
        + " (the verifier's own rate counts every contradicted label).",
    ]
    return "\n".join(out) + "\n"


def miscited_markdown(verdicts: Mapping[str, Verdict], items: Sequence[Item], header: str) -> str:
    counts = Counter(verdicts[i.id].label for i in items if i.id in verdicts)
    out = [
        "# Verifier on claims cited against the wrong lines",
        "",
        "Generated by `warden calibration run --set miscited` (spec: docs/specs/m5-evals.md, "
        "scope 3). Each claim is true, but cites lines that don't show it: the right label is "
        "`unverifiable`, and `confirmed` would publish a sentence its links don't prove.",
        "",
        header,
        "",
        "| Verifier's label | Claims |",
        "|---|---|",
        *(f"| {label} | {counts[label]} |" for label in LABELS),
        f"| (no label) | {len(items) - sum(counts.values())} |",
    ]
    return "\n".join(out) + "\n"
