"""`warden calibration run`: verify the calibration set and compare with the owner's labels
(spec: m3-verify, scope 11).

The set is verified with the same context, batching and prompt as `warden verify`; batches are
formed within each repository. The report goes to `evals/reports/calibration.md`.
"""

import json
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from evidence_warden import llm
from evidence_warden.agents.context import RepoView
from evidence_warden.agents.schemas import LABELS
from evidence_warden.agents.structured import CompleteFn, ModelChoice, RunRecord
from evidence_warden.agents.verifier import Verdict, Verifier
from evidence_warden.calibration.dataset import HumanLabel, Item
from evidence_warden.calibration.metrics import (
    Pair,
    agreement,
    bootstrap_kappa,
    confusion,
    kappa,
    precision_recall,
)
from evidence_warden.db.models import Claim, Page, Repo

REPORT_PATH = Path("evals/reports/calibration.md")
LABELS_DIR = Path("evals/reports/calibration")

RepoSink = Callable[[str, RunRecord], None]


@dataclass
class CalibrationRun:
    choice: ModelChoice
    prompt_version: str
    verdicts: dict[str, Verdict] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    records: list[RunRecord] = field(default_factory=list)

    @property
    def cost_usd(self) -> float:
        return sum(r.cost_usd for r in self.records)


def run_calibration(
    items: Sequence[Item],
    views: dict[str, RepoView],
    *,
    choice: ModelChoice,
    sink: RepoSink,
    complete: CompleteFn = llm.complete,
    concurrency: int = 4,
) -> CalibrationRun:
    run: CalibrationRun | None = None
    for repo in sorted({item.repo for item in items}):
        view = views[repo]
        verifier = Verifier(
            view,
            choice,
            lambda record, repo=repo: sink(repo, record),
            complete=complete,
            kind="calibrate",
        )
        if run is None:
            run = CalibrationRun(choice, verifier.prompt_version)
        result = verifier.run([i.claim() for i in items if i.repo == repo], concurrency=concurrency)
        run.verdicts.update(result.verdicts)
        run.missing.extend(result.missing)
        run.errors.extend(result.errors)
        run.records.extend(result.records)
    return run or CalibrationRun(choice, "")


def stored_labels(engine: Engine, items: Sequence[Item]) -> dict[str, str]:
    """For page items whose claim is still stored with a label: that label, by item id."""

    def key(text: str, citations: list[dict[str, object]]) -> str:
        return json.dumps([text.strip(), citations], sort_keys=True)

    wanted = {
        key(i.text, [c.model_dump() for c in i.citations]): i for i in items if i.origin == "page"
    }
    found: dict[str, str] = {}
    with Session(engine) as session:
        rows = session.execute(
            select(Repo.name, Claim.text, Claim.citations, Claim.status)
            .join(Page, Claim.page_id == Page.id)
            .join(Repo, Page.repo_id == Repo.id)
            .where(Claim.status.is_not(None), Repo.name.in_({i.repo for i in items}))
        )
        for repo, text, citations, status in rows:
            item = wanted.get(key(text, citations))
            if item is not None and item.repo == repo and status:
                found[item.id] = status
    return found


def write_verdicts(path: Path, run: CalibrationRun) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        json.dumps({"item": key, "label": v.label, "reason": v.reason}, ensure_ascii=False)
        for key, v in sorted(run.verdicts.items())
    ]
    path.write_bytes(("\n".join(rows) + "\n").encode("utf-8"))


# -- the report ----------------------------------------------------------------------------------


def fmt(value: float, digits: int = 2) -> str:
    return "n/a" if math.isnan(value) else f"{value:.{digits}f}"


@dataclass
class CalibrationReport:
    run: CalibrationRun
    items: Sequence[Item]
    labels: dict[str, HumanLabel]
    stored: dict[str, str] = field(default_factory=dict)
    created: datetime = field(default_factory=lambda: datetime.now(UTC))

    def pairs(self, items: Sequence[Item] | None = None) -> list[Pair]:
        """(owner, verifier) for every item both have labelled."""
        return [
            (self.labels[i.id].label, self.run.verdicts[i.id].label)
            for i in (self.items if items is None else items)
            if i.id in self.labels and i.id in self.run.verdicts
        ]

    def altered_caught(self) -> tuple[int, int]:
        """Altered items the owner calls contradicted, and how many of them the verifier does."""
        pairs = self.pairs([i for i in self.items if i.origin == "altered"])
        owner = [v for o, v in pairs if o == "contradicted"]
        return sum(v == "contradicted" for v in owner), len(owner)

    def false_confirmed(self) -> int:
        return sum(o == "contradicted" and v == "confirmed" for o, v in self.pairs())

    def markdown(self) -> str:
        pairs = self.pairs()
        choice = self.run.choice
        low, high = bootstrap_kappa(pairs)
        precision, recall = precision_recall(pairs)
        caught, owner_altered = self.altered_caught()
        page_items = sum(i.origin == "page" for i in self.items)
        out = [
            "# Verifier calibration",
            "",
            "Generated by `warden calibration run` (spec: docs/specs/m3-verify.md, scope 11). "
            "Rows are the owner's labels, columns the verifier's.",
            "",
            f"- **Verifier:** `{choice.alias}` (`{choice.model}`), effort `{choice.effort}`, "
            f"prompt version `{self.run.prompt_version}`, {self.created:%Y-%m-%d}.",
            f"- **Items:** {len(self.items)} ({page_items} page claims, "
            f"{len(self.items) - page_items} altered); labelled by the owner: {len(self.labels)}; "
            f"by both: {len(pairs)}; left unverified: {len(self.run.missing)}.",
            f"- **Cost:** ${self.run.cost_usd:.4f} in {len(self.run.records)} calls.",
            "",
            "## Agreement",
            "",
            "| Measure | Value |",
            "|---|---|",
            f"| Cohen's kappa | {fmt(kappa(pairs))} (95% CI {fmt(low)} to {fmt(high)}) |",
            f"| Observed agreement | {fmt(agreement(pairs))} |",
            f"| Contradicted: precision / recall | {fmt(precision)} / {fmt(recall)} |",
            f"| Owner says contradicted, verifier says confirmed | {self.false_confirmed()} |",
            f"| Altered claims the verifier caught | {caught} of {owner_altered} |",
            "",
            "## Confusion matrix",
            "",
            "| Owner \\ verifier | " + " | ".join(LABELS) + " | total |",
            "|---|" + "---|" * (len(LABELS) + 1),
        ]
        table = confusion(pairs)
        for row in LABELS:
            cells = [table[row][col] for col in LABELS]
            out.append(f"| {row} | " + " | ".join(map(str, cells)) + f" | {sum(cells)} |")
        totals = [sum(table[row][col] for row in LABELS) for col in LABELS]
        out.append("| total | " + " | ".join(map(str, totals)) + f" | {sum(totals)} |")
        out += [
            "",
            "## By repository",
            "",
            "| Repository | Pairs | Agreement | Kappa | Owner contradicted "
            "| Verifier contradicted |",
            "|---|---|---|---|---|---|",
        ]
        for repo in sorted({i.repo for i in self.items}):
            sub = self.pairs([i for i in self.items if i.repo == repo])
            out.append(
                f"| {repo} | {len(sub)} | {fmt(agreement(sub))} | {fmt(kappa(sub))} | "
                f"{sum(o == 'contradicted' for o, _ in sub)} | "
                f"{sum(v == 'contradicted' for _, v in sub)} |"
            )
        out += [
            "",
            "## By origin",
            "",
            "| Origin | Pairs | Agreement | Kappa |",
            "|---|---|---|---|",
        ]
        for origin in ("page", "altered"):
            sub = self.pairs([i for i in self.items if i.origin == origin])
            out.append(f"| {origin} | {len(sub)} | {fmt(agreement(sub))} | {fmt(kappa(sub))} |")
        stable = [
            (self.stored[i], self.run.verdicts[i].label)
            for i in self.stored
            if i in self.run.verdicts
        ]
        out += [
            "",
            "## Stability",
            "",
            f"Page claims still stored with a label from `warden verify`: {len(stable)}. "
            f"Agreement between that label and this run: {fmt(agreement(stable))} "
            "(the batches differ between the two runs).",
        ]
        return "\n".join(out) + "\n"
