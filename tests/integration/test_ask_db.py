"""m4-ask-mcp A8: the tools, the Ask agent and its records against the Compose Postgres, with a
fake model and fake embeddings (free, runs in CI).

The tests use their own database, `warden_test_ask`, and never touch development data.
"""

from collections.abc import Iterator

import psycopg
import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from test_verify import VERIFIER, WRITER, unit_vectors
from test_verify import FakeModel as WriteModel

from evidence_warden.agents.ask import AnswerEvent, Asker, AskEvent, AskResult, ErrorEvent
from evidence_warden.agents.context import RepoView, load_repo_view
from evidence_warden.agents.pipeline import write_repository
from evidence_warden.agents.store import DbAskStore, DbVerifyStore, DbWriteStore
from evidence_warden.agents.structured import ModelChoice
from evidence_warden.agents.verifier import verify_repository
from evidence_warden.config import Settings
from evidence_warden.db import session as db
from evidence_warden.db.models import Ask, Base, Run
from evidence_warden.golden import GoldenItem, check_index
from evidence_warden.index.embed import CachedEmbedder, MemoryStore
from evidence_warden.index.pipeline import index_repository
from evidence_warden.mcp_server.server import DbToolRegistry
from evidence_warden.obs.costs import cost_report
from evidence_warden.tools.db import repo_tools
from evidence_warden.tools.repo import RepoTools
from support.demo_repo import TEXTS
from support.fake_ask import Clock, FakeModel, Step
from support.gitrepo import file_url, make_repo

pytestmark = pytest.mark.integration

TEST_DB = "warden_test_ask"
CHOICE = ModelChoice("asker", "test/asker", "medium")
READ = ("read_lines", {"path": "src/demo/core.py", "start": 20, "end": 22})
ANSWER = Step(text=["`load` returns what ", "`Loader.run` returns [src/demo/core.py:20-22]."])


def embedder() -> CachedEmbedder:
    return CachedEmbedder(unit_vectors, "fake/unit", MemoryStore())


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
        embedder=embedder(),
        cache_dir=tmp_path_factory.mktemp("cache"),
        configs={},
        remote=file_url(remote),
    )
    view = load_repo_view(engine, "acme/demo")
    write_repository(view, choice=WRITER, store=DbWriteStore(engine), complete=WriteModel())
    verify_repository(view, choice=VERIFIER, store=DbVerifyStore(engine), complete=WriteModel())
    yield engine
    engine.dispose()
    with psycopg.connect(admin, autocommit=True, connect_timeout=5) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")


@pytest.fixture(scope="module")
def view(engine: Engine) -> RepoView:
    return load_repo_view(engine, "acme/demo")


@pytest.fixture(scope="module")
def tools(engine: Engine, view: RepoView) -> RepoTools:
    cached = embedder()
    return repo_tools(engine, view, lambda: cached)


def ask(
    engine: Engine, tools: RepoTools, model: FakeModel, question: str = "What does load do?"
) -> tuple[str, list[AskEvent]]:
    store = DbAskStore(engine)
    ask_id = f"ask-{len(model.steps)}-{model.fail_at}-{question[:8]}"
    agent = Asker(
        tools,
        CHOICE,
        lambda run: store.record_run(ask_id, tools.view.repo_id, run),
        stream=model.stream,
        collect=model.collect,
        clock=Clock(),
    )
    events = list(agent.run(question, ask_id=ask_id))
    for event in events:
        if isinstance(event, AnswerEvent):
            store.save_ask(event.result, "cli")
    return ask_id, events


def result_of(events: list[AskEvent]) -> AskResult:
    answers = [e.result for e in events if isinstance(e, AnswerEvent)]
    assert len(answers) == 1
    return answers[0]


def test_migration_0004_matches_the_models(engine: Engine) -> None:
    with engine.connect() as conn:
        assert compare_metadata(MigrationContext.configure(conn), Base.metadata) == []
        columns = {c["name"] for c in inspect(conn).get_columns("asks")}
    assert {"ask_id", "question", "answer", "draft", "status", "citations", "tool_calls"} <= (
        columns
    )


def test_the_tools_read_the_index_and_the_published_pages(tools: RepoTools) -> None:
    search = tools.search_code("Loader run", 3)
    assert not search.error
    assert "src/demo/" in search.text
    assert search.shown
    pages = tools.list_pages()
    assert not pages.error
    assert "- core: 'Page' (module;" in pages.text
    claims = tools.get_claims(path="src/demo/core.py", status="confirmed")
    assert not claims.error
    assert "✅ confirmed · page core · src/demo/core.py:20-22" in claims.text
    everything = tools.get_claims(limit=50).text
    assert "unchanged" not in everything  # contradicted: left out, like on the pages
    assert "Settings come from a file" not in everything  # failed its checks: not published
    assert tools.get_claims(status="contradicted").error  # not a status the tool serves


def test_the_registry_lists_the_repository_and_reuses_its_tools(engine: Engine) -> None:
    registry = DbToolRegistry(engine, embedder)
    [summary] = registry.repos()
    assert (summary.name, summary.pages) == ("acme/demo", 4)
    assert registry.tools("demo") is registry.tools("acme/demo")


def test_an_ask_is_stored_with_one_run_per_model_call(engine: Engine, tools: RepoTools) -> None:
    ask_id, events = ask(engine, tools, FakeModel([Step(calls=[READ]), ANSWER]))
    result = result_of(events)
    assert result.checked.status == "grounded"
    with Session(engine) as session:
        row = session.scalars(select(Ask).where(Ask.ask_id == ask_id)).one()
        runs = session.scalars(select(Run).where(Run.job_id == ask_id)).all()
    assert (row.source, row.status, row.steps, row.alias, row.effort) == (
        "cli",
        "grounded",
        2,
        "asker",
        "medium",
    )
    assert row.model == "provider/answering-model"
    assert row.repo_id == tools.view.repo_id
    assert row.question == "What does load do?"
    assert "[^1]" in row.answer
    assert row.citations == [
        {
            "n": 1,
            "path": "src/demo/core.py",
            "start": 20,
            "end": 22,
            "url": row.citations[0]["url"],
        }
    ]
    assert row.citations[0]["url"].endswith("/src/demo/core.py#L20-L22")
    assert [c["name"] for c in row.tool_calls] == ["read_lines"]
    assert row.cost_usd == pytest.approx(0.02)
    assert row.tokens_in == 2000
    assert row.first_token_seconds is not None
    assert len(runs) == 2
    assert {(r.kind, r.ok, r.model_alias) for r in runs} == {("ask", True, "asker")}
    assert len({r.langfuse_trace_id for r in runs}) == 1


def test_a_failed_call_is_recorded_and_no_ask_is_saved(engine: Engine, tools: RepoTools) -> None:
    ask_id, events = ask(engine, tools, FakeModel([ANSWER], fail_at=0), "Will this fail?")
    assert isinstance(events[-1], ErrorEvent)
    with Session(engine) as session:
        assert session.scalars(select(Ask).where(Ask.ask_id == ask_id)).first() is None
        [run] = session.scalars(select(Run).where(Run.job_id == ask_id)).all()
    assert (run.kind, run.ok) == ("ask", False)


def test_costs_sum_the_asks_instead_of_listing_them(engine: Engine, tools: RepoTools) -> None:
    before = cost_report(engine, "acme/demo")
    ask(engine, tools, FakeModel([ANSWER]), "How is a Loader built?")
    after = cost_report(engine, "acme/demo")
    assert after.asks == before.asks + 1
    assert after.ask_usd == pytest.approx(before.ask_usd + 0.01)
    assert after.total_usd == pytest.approx(before.total_usd + 0.01)
    assert all(j.kind != "ask" for j in after.jobs)
    assert [j.job_id for j in after.jobs] == [j.job_id for j in before.jobs]


def test_golden_check_reports_items_that_do_not_fit_the_index(
    engine: Engine, view: RepoView
) -> None:
    item = GoldenItem.model_validate(
        {
            "id": "demo-01",
            "repo": "acme/demo",
            "commit": view.commit,
            "question": "What does load return?",
            "answerable": True,
            "reference_answer": "The result of `Loader.run`.",
            "files": ["src/demo/core.py", "src/demo/gone.py"],
            "evidence": [{"path": "src/demo/core.py", "start": 20, "end": 22}],
            "source": "https://github.com/acme/demo/issues/7",
        }
    )
    assert check_index(engine, "acme/demo", [item]) == [
        "demo-01: src/demo/gone.py is not an indexed file"
    ]
    fits = item.model_copy(update={"files": ("src/demo/core.py",)})
    assert check_index(engine, "acme/demo", [fits]) == []
    [problem] = check_index(engine, "acme/missing", [fits])
    assert problem.startswith("acme/missing: ")
