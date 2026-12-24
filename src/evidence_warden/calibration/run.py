"""`warden calibration run`: verify the calibration set and compare with the owner's labels
(spec: m3-verify, scope 11).

The set is verified with the same context, batching and prompt as `warden verify`; batches are
formed within each repository. The report goes to `evals/reports/calibration.md`. `warden
calibration report` rebuilds it from a run's saved labels and `runs` rows, with no model call.
"""

import json
import math
from collections.abc import Callable, Mapping, Sequence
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
from evidence_warden.calibration.dataset import CalibrationError, HumanLabel, Item
from evidence_warden.calibration.metrics import (
    Pair,
    agreement,
    bootstrap_kappa,
    confusion,
    kappa,
    precision_recall,
)
from evidence_warden.db.models import Claim, Page, Repo, Run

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


def write_verdicts(path: Path, verdicts: Mapping[str, Verdict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        json.dumps({"item": key, "label": v.label, "reason": v.reason}, ensure_ascii=False)
        for key, v in sorted(verdicts.items())
    ]
    path.write_bytes(("\n".join(rows) + "\n").encode("utf-8"))


def read_verdicts(path: Path) -> dict[str, Verdict]:
    """The labels a calibration run saved with `write_verdicts`, by item id."""
    verdicts: dict[str, Verdict] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            item, label, reason = str(row["item"]), str(row["label"]), str(row["reason"])
        except (json.JSONDecodeError, KeyError, TypeError):
            raise CalibrationError(f"{path}:{number}: not a saved verifier label") from None
        if label not in LABELS:
            raise CalibrationError(f"{path}:{number}: unknown label {label!r}")
        verdicts[item] = Verdict(item, label, reason)
    return verdicts


def latest_job(engine: Engine, alias: str, effort: str) -> tuple[str, list[RunRecord]] | None:
    """The newest `calibrate` job for the alias and effort, with its runs, oldest first.

    That job wrote `<alias>-<effort>.jsonl`, unless a later run stopped before saving its labels.
    """
    with Session(engine) as session:
        job = session.scalar(
            select(Run.job_id)
            .where(Run.kind == "calibrate", Run.model_alias == alias, Run.effort == effort)
            .order_by(Run.created_at.desc(), Run.id.desc())
            .limit(1)
        )
        if job is None:
            return None
        rows = session.scalars(select(Run).where(Run.job_id == job).order_by(Run.id)).all()
        records = [
            RunRecord(
                kind=r.kind,
                page_slug=r.page_slug,
                alias=r.model_alias,
                model=r.model,
                effort=r.effort,
                prompt_version=r.prompt_version or "",
                tokens_in=r.tokens_in,
                tokens_out=r.tokens_out,
                cache_read_tokens=r.cache_read_tokens,
                cache_write_tokens=r.cache_write_tokens,
                cost_usd=r.cost_usd,
                seconds=r.seconds,
                trace_id=r.langfuse_trace_id or "",
                ok=r.ok,
            )
            for r in rows
        ]
    return job, records


def saved_run(
    engine: Engine, items: Sequence[Item], path: Path, alias: str, effort: str
) -> CalibrationRun:
    """A calibration run rebuilt from its saved labels and its `runs` rows, with no model call."""
    if not path.exists():
        raise CalibrationError(
            f"{path} does not exist: run `warden calibration run --alias {alias} "
            f"--effort {effort}` first"
        )
    found = latest_job(engine, alias, effort)
    if found is None:
        raise CalibrationError(f"no calibration runs recorded for {alias} at effort {effort}")
    _, records = found
    versions = sorted({r.prompt_version for r in records})
    run = CalibrationRun(
        ModelChoice(alias, records[0].model, effort),
        ", ".join(versions),
        verdicts=read_verdicts(path),
        records=records,
    )
    run.missing = [i.id for i in items if i.id not in run.verdicts]
    return run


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
            "Generated by `warden calibration run` or `report` "
            "(spec: docs/specs/m3-verify.md, scope 11). "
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
        out += ["", *self._full_verification()]
        return "\n".join(out) + "\n"

    def _full_verification(self) -> list[str]:
        """The page items as `warden verify` labelled them: the labels the pages show."""
        ids = [i.id for i in self.items if i.id in self.stored]
        owner = [(self.labels[i].label, self.stored[i]) for i in ids if i in self.labels]
        this = [(self.stored[i], self.run.verdicts[i].label) for i in ids if i in self.run.verdicts]
        left_out = [o for o, full in owner if full == "contradicted"]
        accepted = sum(o in ("confirmed", "plausible") for o in left_out)
        return [
            "## Against the full verification",
            "",
            "`warden verify` checks each page claim in a batch with the other published claims "
            "that cite the same file; this run checks it with the other calibration items that do. "
            f"Page claims still stored with a label from `warden verify`: {len(ids)}.",
            "",
            "| Comparison | Pairs | Agreement | Kappa |",
            "|---|---|---|---|",
            f"| Owner and `warden verify` | {len(owner)} | {fmt(agreement(owner))} "
            f"| {fmt(kappa(owner))} |",
            f"| This run and `warden verify` | {len(this)} | {fmt(agreement(this))} "
            f"| {fmt(kappa(this))} |",
            "",
            f"`warden verify` labels {len(left_out)} of them contradicted, so they are left off "
            f"the pages; the owner calls {accepted} of those confirmed or plausible.",
        ]
