"""Where a write is recorded: plans, pages, claims and runs (spec, scope 6 and 8)."""

from collections.abc import Iterable
from typing import Protocol

from sqlalchemy import Engine, delete, select, update
from sqlalchemy.orm import Session

from evidence_warden.agents.planner import PageSpec
from evidence_warden.agents.structured import ModelChoice, RunRecord
from evidence_warden.agents.writer import PageResult
from evidence_warden.db.models import Claim, Page, Plan, Run


class WriteStore(Protocol):
    def record_run(self, write_id: str, repo_id: int | None, record: RunRecord) -> None: ...

    def save_plan(
        self, repo_id: int | None, write_id: str, specs: list[PageSpec], prompt_version: str
    ) -> None: ...

    def latest_plan(self, repo_id: int | None) -> list[PageSpec] | None: ...

    def save_page(
        self, repo_id: int | None, write_id: str, result: PageResult, choice: ModelChoice
    ) -> None: ...

    def prune_pages(self, repo_id: int | None, keep: Iterable[str]) -> int: ...


def _require(repo_id: int | None) -> int:
    if repo_id is None:
        raise ValueError("the repository view has no database id")
    return repo_id


class DbWriteStore:
    """Each call is its own short transaction, so runs are kept even when a page fails later."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def record_run(self, write_id: str, repo_id: int | None, record: RunRecord) -> None:
        with Session(self.engine) as session, session.begin():
            session.add(
                Run(
                    write_id=write_id,
                    repo_id=repo_id,
                    kind=record.kind,
                    page_slug=record.page_slug,
                    model_alias=record.alias,
                    model=record.model,
                    effort=record.effort,
                    prompt_version=record.prompt_version,
                    tokens_in=record.tokens_in,
                    tokens_out=record.tokens_out,
                    cache_read_tokens=record.cache_read_tokens,
                    cache_write_tokens=record.cache_write_tokens,
                    cost_usd=record.cost_usd,
                    seconds=record.seconds,
                    langfuse_trace_id=record.trace_id,
                    ok=record.ok,
                )
            )

    def save_plan(
        self, repo_id: int | None, write_id: str, specs: list[PageSpec], prompt_version: str
    ) -> None:
        with Session(self.engine) as session, session.begin():
            session.add(
                Plan(
                    repo_id=_require(repo_id),
                    write_id=write_id,
                    prompt_version=prompt_version,
                    pages=[spec.model_dump() for spec in specs],
                )
            )

    def latest_plan(self, repo_id: int | None) -> list[PageSpec] | None:
        with Session(self.engine) as session:
            pages = session.scalar(
                select(Plan.pages)
                .where(Plan.repo_id == _require(repo_id))
                .order_by(Plan.created_at.desc(), Plan.id.desc())
                .limit(1)
            )
        return None if pages is None else [PageSpec.model_validate(p) for p in pages]

    def save_page(
        self, repo_id: int | None, write_id: str, result: PageResult, choice: ModelChoice
    ) -> None:
        """Replace the page with the same slug, and point this write's runs for it at the row."""
        rid = _require(repo_id)
        spec = result.spec
        with Session(self.engine) as session, session.begin():
            session.execute(delete(Page).where(Page.repo_id == rid, Page.slug == spec.slug))
            page = Page(
                repo_id=rid,
                write_id=write_id,
                slug=spec.slug,
                title=result.title,
                kind=spec.kind,
                focus=spec.focus,
                position=spec.position,
                writer_alias=choice.alias,
                writer_model=choice.model,
                effort=choice.effort,
                prompt_version=result.prompt_version,
                stats=result.stats,
            )
            session.add(page)
            session.flush()
            session.add_all(
                Claim(
                    page_id=page.id,
                    section=claim.section,
                    position=claim.position,
                    text=claim.text,
                    kind=claim.kind,
                    citations=[c.model_dump() for c in claim.citations],
                    citation_valid=claim.valid,
                    check_errors=[e.as_json() for e in claim.errors],
                    repair_round=claim.repair_round,
                )
                for claim in result.claims
            )
            session.execute(
                update(Run)
                .where(Run.write_id == write_id, Run.page_slug == spec.slug)
                .values(page_id=page.id)
            )

    def prune_pages(self, repo_id: int | None, keep: Iterable[str]) -> int:
        """Delete the repository's pages whose slugs are not in `keep` (claims go with them)."""
        with Session(self.engine) as session, session.begin():
            result = session.execute(
                delete(Page).where(Page.repo_id == _require(repo_id), Page.slug.not_in(list(keep)))
            )
            return int(getattr(result, "rowcount", 0) or 0)
