"""What a repository cost (specs: m2-write scope 8, m3-verify scope 8, m4-ask-mcp scope 4).

Each CLI invocation is a job (`runs.job_id`): a write, a rewrite, a verification and so on; each
question to the Ask agent is one too, and they are summed rather than listed.
Providers bill in USD; reports add euros at the pinned rate `Settings.usd_per_eur`.
"""

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import Engine, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from evidence_warden.db.models import Claim, Page, Run
from evidence_warden.index.search import find_repo

WRITE_KINDS = frozenset({"plan", "draft", "repair"})
VERIFY_KINDS = frozenset({"verify"})
ASK_KINDS = frozenset({"ask"})
REWRITE_KINDS = frozenset({"rewrite"})
JUDGE_KINDS = frozenset({"judge"})


def to_eur(usd: float, usd_per_eur: float) -> float:
    return usd / usd_per_eur


def job_kind(run_kinds: set[str]) -> str:
    """`write`, `rewrite`, `verify`, `ask`, `judge` or `calibration`, from the kinds of the job's
    runs. A rewrite verifies its own new sentences, so it is checked before `verify`."""
    if run_kinds & WRITE_KINDS:
        return "write"
    if run_kinds & REWRITE_KINDS:
        return "rewrite"
    if run_kinds & VERIFY_KINDS:
        return "verify"
    if run_kinds & ASK_KINDS:
        return "ask"
    if run_kinds & JUDGE_KINDS:
        return "judge"
    return "calibration"


@dataclass(frozen=True)
class JobCost:
    job_id: str
    kind: str
    started: datetime
    aliases: str
    efforts: str
    calls: int
    failed_calls: int
    tokens_in: int
    tokens_out: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost_usd: float
    live: int
    """A write: its pages still published. A verification: the claims whose label it set. A
    rewrite: the claims it changed."""


@dataclass
class CostReport:
    repo: str
    commit: str
    jobs: list[JobCost] = field(default_factory=list)
    """Writes, rewrites, verifications, calibration and judge steps, oldest first."""
    asks: int = 0
    """Questions asked (each one a job, summed here instead of listed)."""
    ask_usd: float = 0.0

    @property
    def total_usd(self) -> float:
        """Everything ever spent on this commit, failed and replaced attempts included."""
        return sum(j.cost_usd for j in self.jobs) + self.ask_usd

    @property
    def live_write_usd(self) -> float:
        """The writes that produced the pages published now."""
        return sum(j.cost_usd for j in self.jobs if j.kind == "write" and j.live)

    @property
    def live_verify_usd(self) -> float:
        """The verifications that set the labels shown now."""
        return sum(j.cost_usd for j in self.jobs if j.kind == "verify" and j.live)

    @property
    def live_rewrite_usd(self) -> float:
        """The rewrites whose sentences are on the pages now, their checks included."""
        return sum(j.cost_usd for j in self.jobs if j.kind == "rewrite" and j.live)


def cost_report(engine: Engine, spec: str) -> CostReport:
    with Session(engine) as session:
        repo = find_repo(session, spec)
        live = {
            str(job): int(count)
            for job, count in session.execute(
                select(Page.write_id, func.count())
                .where(Page.repo_id == repo.id)
                .group_by(Page.write_id)
            )
        }
        live |= {
            str(job): int(count)
            for job, count in session.execute(
                select(Claim.verify_id, func.count())
                .join(Page, Claim.page_id == Page.id)
                .where(Page.repo_id == repo.id, Claim.verify_id.is_not(None))
                .group_by(Claim.verify_id)
            )
        }
        replaced = (
            select(
                Claim.id,
                func.jsonb_array_elements(Claim.rewrites, type_=JSONB)["rewrite_id"].astext.label(
                    "job"
                ),
            )
            .join(Page, Claim.page_id == Page.id)
            .where(Page.repo_id == repo.id)
            .subquery()
        )
        live |= {
            str(job): int(count)
            for job, count in session.execute(
                select(replaced.c.job, func.count(func.distinct(replaced.c.id))).group_by(
                    replaced.c.job
                )
            )
        }
        rows = session.execute(
            select(
                Run.job_id,
                func.min(Run.created_at),
                func.string_agg(func.distinct(Run.model_alias), ","),
                func.string_agg(func.distinct(func.coalesce(Run.effort, "-")), ","),
                func.string_agg(func.distinct(Run.kind), ","),
                func.count(),
                func.count().filter(Run.ok.is_(False)),
                func.sum(Run.tokens_in),
                func.sum(Run.tokens_out),
                func.sum(Run.cache_read_tokens),
                func.sum(Run.cache_write_tokens),
                func.sum(Run.cost_usd),
            )
            .where(Run.repo_id == repo.id, Run.job_id.is_not(None))
            .group_by(Run.job_id)
            .order_by(func.min(Run.created_at))
        ).all()
        report = CostReport(repo.name, repo.commit_sha)
        for row in rows:
            job_id = str(row[0])
            kind = job_kind(set(str(row[4]).split(",")))
            if kind == "ask":
                report.asks += 1
                report.ask_usd += float(row[11] or 0.0)
                continue
            report.jobs.append(
                JobCost(
                    job_id=job_id,
                    kind=kind,
                    started=row[1],
                    aliases=str(row[2]),
                    efforts=str(row[3]),
                    calls=int(row[5]),
                    failed_calls=int(row[6]),
                    tokens_in=int(row[7] or 0),
                    tokens_out=int(row[8] or 0),
                    cache_read_tokens=int(row[9] or 0),
                    cache_write_tokens=int(row[10] or 0),
                    cost_usd=float(row[11] or 0.0),
                    live=int(live.get(job_id, 0)),
                )
            )
        return report
