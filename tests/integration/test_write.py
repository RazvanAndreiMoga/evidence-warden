"""C8: `write` against the Compose Postgres, with a fake model (free, runs in CI).

The tests use their own database, `warden_test_write`, and never touch development data.
"""

import json
import threading
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import litellm
import psycopg
import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, delete, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from evidence_warden.agents.context import RepoView, load_repo_view
from evidence_warden.agents.pipeline import WriteReport, write_repository
from evidence_warden.agents.store import DbWriteStore
from evidence_warden.agents.structured import ModelChoice
from evidence_warden.config import Settings
from evidence_warden.db import session as db
from evidence_warden.db.models import EMBED_DIM, Base, Claim, Page, Plan, Repo, Run
from evidence_warden.index.embed import CachedEmbedder, MemoryStore
from evidence_warden.index.pipeline import index_repository
from evidence_warden.llm import Embeddings, InputType
from evidence_warden.obs.costs import cost_report
from evidence_warden.render import load_pages, write_pages
from support.demo_repo import TEXTS
from support.gitrepo import file_url, make_repo

pytestmark = pytest.mark.integration

TEST_DB = "warden_test_write"
CHOICE = ModelChoice("cheap", "test/model", "low")
COST = 0.25

PLAN = json.dumps(
    {
        "pages": [
            {"kind": k, "title": t, "focus": "F.", "paths": p, "symbols": []}
            for k, t, p in [
                ("overview", "Overview", []),
                ("architecture", "Architecture", []),
                ("module", "Core", ["src/demo/core.py"]),
                ("testing", "Testing", []),
            ]
        ]
    }
)
GOOD = {
    "text": "`load` returns the result of `Loader.run`.",
    "kind": "behavior",
    "citations": [{"path": "src/demo/core.py", "start": 20, "end": 22}],
}
BAD = {
    "text": "Settings come from a file.",
    "kind": "configuration",
    "citations": [{"path": "src/demo/settings.py", "start": 1, "end": 3}],
}


def unit_vectors(texts: Sequence[str], input_type: InputType) -> Embeddings:
    return Embeddings([[1.0] + [0.0] * (EMBED_DIM - 1) for _ in texts], tokens=0)


class FakeModel:
    """Plans PLAN; drafts one good and one bad claim; repairs never fix anything."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls = 0

    def __call__(
        self, alias: str, messages: Sequence[Mapping[str, Any]], **params: Any
    ) -> litellm.ModelResponse:
        name = params["response_format"]["json_schema"]["name"]
        with self.lock:
            self.calls += 1
        task = messages[-1]["content"][-1]["text"]
        if name == "PagePlan":
            content = PLAN
        elif "\nfailed:\n" in task:  # a repair that fixes nothing
            content = json.dumps({"title": "", "sections": [], "repaired": [], "dropped": []})
        else:
            content = json.dumps(
                {
                    "title": "Page",
                    "sections": [{"heading": "S", "claims": [GOOD, BAD]}],
                    "repaired": [],
                    "dropped": [],
                }
            )
        response = litellm.ModelResponse(
            choices=[{"index": 0, "message": {"role": "assistant", "content": content}}],
            usage=litellm.Usage(prompt_tokens=100, completion_tokens=10, total_tokens=110),
        )
        response._hidden_params["response_cost"] = COST
        return response


@pytest.fixture(scope="module")
def engine(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Engine]:
    admin = Settings().database_url.get_secret_value()
    url = make_url(admin).set(database=TEST_DB).render_as_string(hide_password=False)
    with psycopg.connect(admin, autocommit=True, connect_timeout=5) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {TEST_DB}")
    db.upgrade(url)
    engine = db.get_engine(url=url)
    remote = make_repo(tmp_path_factory.mktemp("remote") / "demo", dict(TEXTS))
    index_repository(
        "acme/demo",
        engine=engine,
        embedder=CachedEmbedder(unit_vectors, "fake/unit", MemoryStore()),
        cache_dir=tmp_path_factory.mktemp("cache"),
        configs={},
        remote=file_url(remote),
    )
    yield engine
    engine.dispose()
    with psycopg.connect(admin, autocommit=True, connect_timeout=5) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")


@pytest.fixture(scope="module")
def view(engine: Engine) -> RepoView:
    return load_repo_view(engine, "acme/demo")


def write(engine: Engine, view: RepoView, **kwargs: Any) -> WriteReport:
    return write_repository(
        view, choice=CHOICE, store=DbWriteStore(engine), complete=FakeModel(), **kwargs
    )


@pytest.fixture(scope="module")
def first(engine: Engine, view: RepoView) -> WriteReport:
    return write(engine, view)


def count(engine: Engine, model: type[Base], *where: Any) -> int:
    with Session(engine) as session:
        return int(session.scalar(select(func.count()).select_from(model).where(*where)) or 0)


def test_migration_0002_matches_the_models(engine: Engine) -> None:
    with engine.connect() as conn:
        assert compare_metadata(MigrationContext.configure(conn), Base.metadata) == []


def test_the_view_is_the_indexed_commit(view: RepoView) -> None:
    assert view.name == "acme/demo"
    assert view.repo_id is not None
    assert view.files["src/demo/core.py"][19] == "def load(path):"
    assert view.symbols
    assert any(e.kind == "calls" for e in view.edges)


def test_write_stores_the_plan_pages_claims_and_runs(engine: Engine, first: WriteReport) -> None:
    assert first.failed() == []
    slugs = ["overview", "architecture", "core", "testing"]
    assert [o.spec.slug for o in first.outcomes] == slugs
    with Session(engine) as session:
        plan = session.scalars(select(Plan).where(Plan.write_id == first.write_id)).one()
        assert [p["slug"] for p in plan.pages] == slugs
        pages = session.scalars(select(Page).order_by(Page.position)).all()
        assert [p.slug for p in pages] == slugs
        page = pages[2]
        assert (page.write_id, page.writer_alias, page.writer_model, page.effort) == (
            first.write_id,
            "cheap",
            "test/model",
            "low",
        )
        assert page.stats["valid_at_draft"] == 1
        assert page.stats["valid_after_round"] == [1, 1]
        claims = session.scalars(
            select(Claim).where(Claim.page_id == page.id).order_by(Claim.position)
        ).all()
        assert [(c.citation_valid, c.repair_round, c.status) for c in claims] == [
            (True, 0, None),
            (False, 2, None),
        ]
        assert claims[1].check_errors[0]["check"] == "path"
        assert claims[0].citations == [{"path": "src/demo/core.py", "start": 20, "end": 22}]
        runs = session.scalars(select(Run).where(Run.job_id == first.write_id)).all()
        kinds = sorted(r.kind for r in runs)
        assert kinds == ["draft"] * 4 + ["plan"] + ["repair"] * 8
        assert all(r.page_id is not None for r in runs if r.kind != "plan")
        assert all(r.langfuse_trace_id and len(r.langfuse_trace_id) == 32 for r in runs)
        assert {(r.tokens_in, r.tokens_out, r.cost_usd) for r in runs} == {(100, 10, COST)}


def test_writing_again_replaces_pages_but_keeps_runs(
    engine: Engine, view: RepoView, first: WriteReport
) -> None:
    runs_before = count(engine, Run)
    second = write(engine, view)
    assert count(engine, Page) == 4
    assert count(engine, Page, Page.write_id == second.write_id) == 4
    assert count(engine, Claim) == 8
    assert count(engine, Run) == runs_before + 13
    assert count(engine, Run, Run.job_id == first.write_id) == 13
    assert count(engine, Run, Run.job_id == first.write_id, Run.page_id.is_not(None)) == 0

    report = cost_report(engine, "acme/demo")
    by_write = {j.job_id: j for j in report.jobs}
    assert by_write[first.write_id].cost_usd == pytest.approx(13 * COST)
    assert by_write[first.write_id].live == 0
    assert by_write[second.write_id].live == 4
    assert (by_write[second.write_id].calls, by_write[second.write_id].failed_calls) == (13, 0)
    assert by_write[second.write_id].aliases == "cheap"
    assert report.live_write_usd == pytest.approx(13 * COST)
    assert report.live_verify_usd == 0
    assert report.total_usd == pytest.approx(sum(j.cost_usd for j in report.jobs))
    assert {j.kind for j in report.jobs} == {"write"}


def test_pages_rewrites_only_the_named_pages_from_the_stored_plan(
    engine: Engine, view: RepoView, first: WriteReport
) -> None:
    plans_before = count(engine, Plan)
    report = write(engine, view, pages=["core"])
    assert [o.spec.slug for o in report.outcomes] == ["core"]
    assert count(engine, Plan) == plans_before
    assert count(engine, Page) == 4
    assert count(engine, Page, Page.write_id == report.write_id) == 1


def test_render_publishes_only_valid_claims(
    engine: Engine, first: WriteReport, tmp_path: Path
) -> None:
    repo, pages = load_pages(engine, "acme/demo")
    assert repo.url == "https://github.com/acme/demo"
    written = write_pages(repo, pages, tmp_path)
    core = (tmp_path / "acme" / "demo" / "core.md").read_text(encoding="utf-8")
    assert len(written) == 5
    assert f"/blob/{repo.commit}/src/demo/core.py#L20-L22" in core
    assert "Settings come from a file" not in core
    assert "**AI-generated.**" in core


def test_deleting_a_repository_keeps_its_runs(engine: Engine, first: WriteReport) -> None:
    runs = count(engine, Run)
    with Session(engine) as session, session.begin():
        session.execute(delete(Repo))
    assert count(engine, Page) == 0
    assert count(engine, Run) == runs
    assert count(engine, Run, Run.repo_id.is_not(None)) == 0
