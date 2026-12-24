"""Where writes, verifications and asks are recorded: plans, pages, claims, labels, asks, runs.

Specs: m2-write (scope 6 and 8), m3-verify (scope 6 and 8), m4-ask-mcp (scope 4).
"""

from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import Engine, delete, func, select, update
from sqlalchemy.orm import Session

from evidence_warden.agents.ask import AskResult
from evidence_warden.agents.planner import PageSpec
from evidence_warden.agents.rewriter import Contradicted, Rewritten
from evidence_warden.agents.schemas import LABELS, Citation, Label
from evidence_warden.agents.structured import ModelChoice, RunRecord
from evidence_warden.agents.verifier import Verdict, VerifyClaim
from evidence_warden.agents.writer import PageResult
from evidence_warden.db.models import Ask, Claim, Page, Plan, Run


def _label(status: str | None) -> Label:
    for label in LABELS:
        if label == status:
            return label
    raise ValueError(f"unknown label {status!r}")


class WriteStore(Protocol):
    def record_run(self, job_id: str, repo_id: int | None, record: RunRecord) -> None: ...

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


def record_run(engine: Engine, job_id: str, repo_id: int | None, record: RunRecord) -> None:
    """One `runs` row, in its own transaction, so it is kept whatever fails later."""
    with Session(engine) as session, session.begin():
        session.add(
            Run(
                job_id=job_id,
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


class DbWriteStore:
    """Each call is its own short transaction, so runs are kept even when a page fails later."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def record_run(self, job_id: str, repo_id: int | None, record: RunRecord) -> None:
        record_run(self.engine, job_id, repo_id, record)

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
                .where(Run.job_id == write_id, Run.page_slug == spec.slug)
                .values(page_id=page.id)
            )

    def prune_pages(self, repo_id: int | None, keep: Iterable[str]) -> int:
        """Delete the repository's pages whose slugs are not in `keep` (claims go with them)."""
        with Session(self.engine) as session, session.begin():
            result = session.execute(
                delete(Page).where(Page.repo_id == _require(repo_id), Page.slug.not_in(list(keep)))
            )
            return int(getattr(result, "rowcount", 0) or 0)


class DbVerifyStore:
    """Reads the claims to verify and writes their labels (m3-verify, scope 1 and 6)."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def record_run(self, job_id: str, repo_id: int | None, record: RunRecord) -> None:
        record_run(self.engine, job_id, repo_id, record)

    def page_slugs(self, repo_id: int | None) -> list[str]:
        with Session(self.engine) as session:
            return list(
                session.scalars(
                    select(Page.slug).where(Page.repo_id == _require(repo_id)).order_by(Page.slug)
                )
            )

    def claims_to_verify(
        self, repo_id: int | None, pages: Sequence[str] | None = None
    ) -> list[VerifyClaim]:
        """The published claims (citations valid) of the repository's current pages."""
        query = (
            select(Claim.id, Claim.text, Claim.citations, Page.slug)
            .join(Page, Claim.page_id == Page.id)
            .where(Page.repo_id == _require(repo_id), Claim.citation_valid.is_(True))
            .order_by(Page.position, Claim.position)
        )
        if pages is not None:
            query = query.where(Page.slug.in_(list(pages)))
        with Session(self.engine) as session:
            return [
                VerifyClaim(
                    key=str(claim_id),
                    text=text,
                    citations=tuple(Citation.model_validate(c) for c in citations),
                    page=slug,
                )
                for claim_id, text, citations, slug in session.execute(query)
            ]

    def labelled_claims(self, repo_id: int | None) -> list[tuple[VerifyClaim, Verdict]]:
        """The published claims that have a label, with it (m5-evals, scope 1 and 3)."""
        query = (
            select(Claim.id, Claim.text, Claim.citations, Page.slug, Claim.status, Claim.reason)
            .join(Page, Claim.page_id == Page.id)
            .where(
                Page.repo_id == _require(repo_id),
                Claim.citation_valid.is_(True),
                Claim.status.is_not(None),
            )
            .order_by(Page.position, Claim.position)
        )
        with Session(self.engine) as session:
            return [
                (
                    VerifyClaim(
                        key=str(claim_id),
                        text=text,
                        citations=tuple(Citation.model_validate(c) for c in citations),
                        page=slug,
                    ),
                    Verdict(str(claim_id), _label(status), reason or ""),
                )
                for claim_id, text, citations, slug, status, reason in session.execute(query)
            ]

    def first_labels(self, repo_id: int | None) -> Counter[str]:
        """How many claims got each label at their first check, before any rewrite."""
        first = func.coalesce(Claim.rewrites[0]["status"].astext, Claim.status)
        query = (
            select(first, func.count())
            .join(Page, Claim.page_id == Page.id)
            .where(
                Page.repo_id == _require(repo_id),
                Claim.citation_valid.is_(True),
                Claim.status.is_not(None),
            )
            .group_by(first)
        )
        with Session(self.engine) as session:
            return Counter({str(label): int(count) for label, count in session.execute(query)})

    def rewritten_claims(self, repo_id: int | None) -> int:
        """How many claims have been rewritten at least once."""
        with Session(self.engine) as session:
            return int(
                session.scalar(
                    select(func.count())
                    .select_from(Claim)
                    .join(Page, Claim.page_id == Page.id)
                    .where(
                        Page.repo_id == _require(repo_id),
                        func.jsonb_array_length(Claim.rewrites) > 0,
                    )
                )
                or 0
            )

    def current_labels(self, repo_id: int | None) -> Counter[str]:
        """The published claims by label; those without one count as `unverified`."""
        label = func.coalesce(Claim.status, "unverified")
        query = (
            select(label, func.count())
            .join(Page, Claim.page_id == Page.id)
            .where(Page.repo_id == _require(repo_id), Claim.citation_valid.is_(True))
            .group_by(label)
        )
        with Session(self.engine) as session:
            return Counter({str(name): int(count) for name, count in session.execute(query)})

    def contradicted_claims(self, repo_id: int | None) -> list[Contradicted]:
        """The published claims the verifier found false, with the versions already replaced."""
        query = (
            select(Claim, Page.slug)
            .join(Page, Claim.page_id == Page.id)
            .where(
                Page.repo_id == _require(repo_id),
                Claim.citation_valid.is_(True),
                Claim.status == "contradicted",
            )
            .order_by(Page.position, Claim.position)
        )
        with Session(self.engine) as session:
            return [
                Contradicted(
                    VerifyClaim(
                        key=str(claim.id),
                        text=claim.text,
                        citations=tuple(Citation.model_validate(c) for c in claim.citations),
                        page=slug,
                    ),
                    claim.reason or "",
                    tuple(str(version["text"]) for version in claim.rewrites),
                )
                for claim, slug in session.execute(query)
            ]

    def save_rewrites(
        self,
        rewrite_id: str,
        rewritten: Sequence[Rewritten],
        verifier: ModelChoice,
        prompt_version: str,
    ) -> None:
        """Replace each sentence and its label, and keep the replaced version in `rewrites`."""
        now = datetime.now(UTC)
        with Session(self.engine) as session, session.begin():
            for entry in rewritten:
                claim = session.get_one(Claim, int(entry.old.claim.key))
                claim.rewrites = [
                    *claim.rewrites,
                    {
                        "round": len(claim.rewrites),
                        "text": claim.text,
                        "status": claim.status,
                        "reason": claim.reason,
                        "verify_id": claim.verify_id,
                        "rewrite_id": rewrite_id,
                    },
                ]
                verdict = entry.verdict
                claim.text = entry.text
                claim.status = verdict.label if verdict else None
                claim.reason = verdict.reason if verdict else None
                claim.verifier_model = verifier.model if verdict else None
                claim.verifier_alias = verifier.alias if verdict else None
                claim.verifier_effort = verifier.effort if verdict else None
                claim.verifier_prompt_version = prompt_version if verdict else None
                claim.verify_id = rewrite_id if verdict else None
                claim.verified_at = now if verdict else None

    def save_verdicts(
        self,
        verify_id: str,
        verdicts: Iterable[Verdict],
        unverified: Iterable[str],
        choice: ModelChoice,
        prompt_version: str,
    ) -> None:
        """Set each verdict on its claim; clear the label of claims this run left unverified."""
        now = datetime.now(UTC)
        labelled = [
            {
                "id": int(v.key),
                "status": v.label,
                "reason": v.reason,
                "verifier_model": choice.model,
                "verifier_alias": choice.alias,
                "verifier_effort": choice.effort,
                "verifier_prompt_version": prompt_version,
                "verify_id": verify_id,
                "verified_at": now,
            }
            for v in verdicts
        ]
        cleared = [
            {
                "id": int(key),
                "status": None,
                "reason": None,
                "verifier_model": None,
                "verifier_alias": None,
                "verifier_effort": None,
                "verifier_prompt_version": None,
                "verify_id": None,
                "verified_at": None,
            }
            for key in unverified
        ]
        with Session(self.engine) as session, session.begin():
            for rows in (labelled, cleared):
                if rows:
                    session.execute(update(Claim), rows)


class DbAskStore:
    """Runs as each model call ends; the ask once it is answered."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def record_run(self, job_id: str, repo_id: int | None, record: RunRecord) -> None:
        record_run(self.engine, job_id, repo_id, record)

    def save_ask(self, result: AskResult, source: str) -> None:
        checked = result.checked.as_json()
        with Session(self.engine) as session, session.begin():
            session.add(
                Ask(
                    ask_id=result.ask_id,
                    repo_id=result.repo_id,
                    source=source,
                    question=result.question,
                    answer=checked["markdown"],
                    draft=checked["draft"],
                    status=checked["status"],
                    citations=checked["citations"],
                    dropped=checked["dropped"],
                    uncited=checked["uncited"],
                    truncated=checked["truncated"],
                    steps=result.steps,
                    tool_calls=[
                        {
                            "step": c.step,
                            "name": c.name,
                            "args": c.args,
                            "chars": c.chars,
                            "error": c.error,
                        }
                        for c in result.tool_calls
                    ],
                    alias=result.alias,
                    model=result.model,
                    effort=result.effort,
                    prompt_version=result.prompt_version,
                    tokens_in=result.tokens_in,
                    tokens_out=result.tokens_out,
                    cost_usd=result.cost_usd,
                    seconds=result.seconds,
                    first_token_seconds=result.first_token_seconds,
                )
            )
