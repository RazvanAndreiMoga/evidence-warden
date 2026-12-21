"""What writing a repository cost (spec: docs/specs/m2-write.md, scope 8).

Providers bill in USD; reports add euros at the pinned rate `Settings.usd_per_eur`.
"""

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from evidence_warden.db.models import Page, Run
from evidence_warden.index.search import find_repo


def to_eur(usd: float, usd_per_eur: float) -> float:
    return usd / usd_per_eur


@dataclass(frozen=True)
class WriteCost:
    write_id: str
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
    live_pages: int
    """Pages of this write that are still published."""


@dataclass
class CostReport:
    repo: str
    commit: str
    writes: list[WriteCost] = field(default_factory=list)

    @property
    def total_usd(self) -> float:
        """Everything ever spent writing this commit, failed and replaced attempts included."""
        return sum(w.cost_usd for w in self.writes)

    @property
    def live_usd(self) -> float:
        """The writes that produced the pages published now."""
        return sum(w.cost_usd for w in self.writes if w.live_pages)


def cost_report(engine: Engine, spec: str) -> CostReport:
    with Session(engine) as session:
        repo = find_repo(session, spec)
        live = {
            str(write_id): int(pages)
            for write_id, pages in session.execute(
                select(Page.write_id, func.count())
                .where(Page.repo_id == repo.id)
                .group_by(Page.write_id)
            )
        }
        rows = session.execute(
            select(
                Run.write_id,
                func.min(Run.created_at),
                func.string_agg(func.distinct(Run.model_alias), ","),
                func.string_agg(func.distinct(func.coalesce(Run.effort, "-")), ","),
                func.count(),
                func.count().filter(Run.ok.is_(False)),
                func.sum(Run.tokens_in),
                func.sum(Run.tokens_out),
                func.sum(Run.cache_read_tokens),
                func.sum(Run.cache_write_tokens),
                func.sum(Run.cost_usd),
            )
            .where(Run.repo_id == repo.id, Run.write_id.is_not(None))
            .group_by(Run.write_id)
            .order_by(func.min(Run.created_at))
        ).all()
        report = CostReport(repo.name, repo.commit_sha)
        for row in rows:
            write_id = str(row[0])
            report.writes.append(
                WriteCost(
                    write_id=write_id,
                    started=row[1],
                    aliases=str(row[2]),
                    efforts=str(row[3]),
                    calls=int(row[4]),
                    failed_calls=int(row[5]),
                    tokens_in=int(row[6] or 0),
                    tokens_out=int(row[7] or 0),
                    cache_read_tokens=int(row[8] or 0),
                    cache_write_tokens=int(row[9] or 0),
                    cost_usd=float(row[10] or 0.0),
                    live_pages=int(live.get(write_id, 0)),
                )
            )
        return report
