"""m5-evals E9: rewrites, eval results and their costs against the Compose Postgres (free).

The tests use their own database, `warden_test_evals`, and never touch development data.
"""

import json
import re
from collections import Counter
from collections.abc import Iterator, Sequence
from typing import Any

import psycopg
import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from evidence_warden.agents.context import RepoView, load_repo_view
from evidence_warden.agents.rewriter import RewriteReport, rewrite_repository
from evidence_warden.agents.store import DbVerifyStore
from evidence_warden.agents.structured import ModelChoice
from evidence_warden.config import Settings
from evidence_warden.db import session as db
from evidence_warden.db.models import EMBED_DIM, Base, Claim, EvalResult, Page
from evidence_warden.evals.results import Metric, SuiteResult, save_to_db
from evidence_warden.evals.suites import citations, claims, cost
from evidence_warden.index.embed import CachedEmbedder, MemoryStore
from evidence_warden.index.pipeline import index_repository
from evidence_warden.llm import Embeddings, InputType
from evidence_warden.obs.costs import cost_report
from evidence_warden.render import load_pages, render_page
from support.demo_repo import TEXTS
from support.fake_llm import FakeStructured, text_of
from support.gitrepo import file_url, make_repo

pytestmark = pytest.mark.integration

TEST_DB = "warden_test_evals"
WRITER = ModelChoice("writer", "test/writer", "high")
VERIFIER = ModelChoice("verifier", "test/verifier", "medium")
CORE = "src/demo/core.py"


def unit_vectors(texts: Sequence[str], input_type: InputType) -> Embeddings:
    return Embeddings([[1.0] + [0.0] * (EMBED_DIM - 1) for _ in texts], tokens=0)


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


CLAIMS = {
    "`load` returns the result of `run`.": "confirmed",
    "`load` returns nothing.": "contradicted",
    "`load` ignores its path.": "contradicted",
    "`load` is quick.": "plausible",
}


@pytest.fixture
def pages(engine: Engine, view: RepoView) -> None:
    """One verified page with two contradicted claims, and one claim that failed its checks."""
    assert view.repo_id is not None
    with Session(engine) as session, session.begin():
        for old in session.scalars(select(Page)):
            session.delete(old)
        session.flush()
        page = Page(
            repo_id=view.repo_id, write_id="w" * 32, slug="core", title="Core", kind="module",
            focus="F.", position=1, writer_alias="writer", writer_model="test/writer",
            effort="high", prompt_version="p",
            stats={"claims_drafted": 5, "valid_location_at_draft": 4, "valid_at_draft": 3},
        )  # fmt: skip
        session.add(page)
        session.flush()
        cites = [{"path": CORE, "start": 20, "end": 22}]
        session.add_all(
            Claim(
                page_id=page.id, section="S", position=n, text=text, kind="behavior",
                citations=cites, citation_valid=True, status=label, reason=f"First: {label}.",
                verify_id="v" * 32, verifier_alias="verifier", verifier_model="test/verifier",
            )
            for n, (text, label) in enumerate(CLAIMS.items())
        )  # fmt: skip
        session.add(
            Claim(
                page_id=page.id, section="S", position=9, text="Invalid.", kind="behavior",
                citations=[], citation_valid=False,
            )
        )  # fmt: skip


def rewrite(engine: Engine, view: RepoView, rewrite_id: str) -> RewriteReport:
    """`returns nothing` is fixed at once; `ignores its path` stays false in every version."""
    new = {"returns nothing": "`load` returns a value.", "ignores": "`load` still ignores {n}."}

    def reply(number: int, messages: list[dict[str, Any]]) -> str:
        claims = re.findall(
            r"^- (c\d+): (.*)$", messages[1]["content"][1]["text"], flags=re.MULTILINE
        )
        if "You check claims" in text_of(messages):
            labels = [
                {"id": i, "label": "contradicted" if "ignores" in t else "confirmed", "reason": "R"}
                for i, t in claims
            ]
            return json.dumps({"labels": labels})
        rewritten = [
            {"id": i, "text": text.format(n=number)}
            for i, t in claims
            for words, text in new.items()
            if words in t
        ]
        return json.dumps({"rewritten": rewritten, "dropped": []})

    return rewrite_repository(
        view,
        writer=WRITER,
        verifier=VERIFIER,
        store=DbVerifyStore(engine),
        complete=FakeStructured(reply),
        rewrite_id=rewrite_id,
    )


def test_migration_0005_matches_the_models(engine: Engine) -> None:
    with engine.connect() as conn:
        assert compare_metadata(MigrationContext.configure(conn), Base.metadata) == []


@pytest.mark.usefixtures("pages")
def test_a_rewrite_keeps_the_history_and_the_page_shows_the_new_sentence(
    engine: Engine, view: RepoView
) -> None:
    report = rewrite(engine, view, "r" * 32)
    assert [r.sent for r in report.rounds] == [2, 1]
    with Session(engine) as session:
        claims = {c.position: c for c in session.scalars(select(Claim))}
        fixed, stuck = claims[1], claims[2]
        assert fixed.text == "`load` returns a value."
        assert (fixed.status, fixed.reason, fixed.verify_id) == ("confirmed", "R", "r" * 32)
        assert fixed.rewrites == [
            {
                "round": 0,
                "text": "`load` returns nothing.",
                "status": "contradicted",
                "reason": "First: contradicted.",
                "verify_id": "v" * 32,
                "rewrite_id": "r" * 32,
            }
        ]
        assert stuck.status == "contradicted"
        assert [v["round"] for v in stuck.rewrites] == [0, 1]
        assert stuck.rewrites[1]["verify_id"] == "r" * 32
        assert claims[0].rewrites == claims[9].rewrites == []
    repo, rendered = load_pages(engine, "acme/demo")
    text = render_page(repo, rendered[0])
    assert "`load` returns a value.[^1] ✅" in text
    assert "returns nothing" not in text
    assert "ignores" not in text


@pytest.mark.usefixtures("pages")
def test_both_contradicted_rates_stay_known(engine: Engine, view: RepoView) -> None:
    store = DbVerifyStore(engine)
    before = store.first_labels(view.repo_id)
    assert before == Counter(confirmed=1, contradicted=2, plausible=1)
    report = rewrite(engine, view, "r" * 32)
    assert store.first_labels(view.repo_id) == before
    assert report.after == store.current_labels(view.repo_id)
    assert report.after == Counter(confirmed=2, contradicted=1, plausible=1)
    assert store.rewritten_claims(view.repo_id) == 2
    # Two versions each at most: a second run finds nothing left to try.
    assert rewrite(engine, view, "s" * 32).rounds == []


@pytest.mark.usefixtures("pages")
def test_costs_list_a_rewrite_with_the_claims_it_changed(engine: Engine, view: RepoView) -> None:
    report = rewrite(engine, view, "t" * 32)
    costs = cost_report(engine, "acme/demo")
    job = next(j for j in costs.jobs if j.job_id == "t" * 32)
    assert (job.kind, job.live, job.aliases) == ("rewrite", 2, "verifier,writer")
    assert job.cost_usd == pytest.approx(report.cost_usd)
    assert costs.live_rewrite_usd == pytest.approx(job.cost_usd)
    assert costs.live_verify_usd == 0


@pytest.mark.usefixtures("pages")
def test_the_database_suites_measure_the_pages(engine: Engine, view: RepoView) -> None:
    rewrite(engine, view, "u" * 32)
    found = {m.name: m for m in claims(engine, [view]).metrics if m.repo is None}
    assert {name: (m.value, m.n) for name, m in found.items()} == {
        "confirmed": (0.5, 4),
        "contradicted_first": (0.5, 4),
        "contradicted_now": (0.25, 4),
    }
    found = {m.name: m for m in citations(engine, [view]).metrics if m.repo is None}
    # The sentence that stayed false isn't published, so its citations don't count.
    assert (found["published_exist"].value, found["published_exist"].n) == (1.0, 3)
    assert (found["draft_exist"].value, found["draft_valid"].value) == (0.8, 0.6)

    found = {m.name: m for m in cost(engine, [view], [], usd_per_eur=2.0).metrics if not m.repo}
    spent = cost_report(engine, "acme/demo").live_rewrite_usd
    assert found["eur_per_repo"].value == pytest.approx(spent / 2)
    assert found["eur_per_1000"].value == pytest.approx(1000 * spent / 2 / 3)
    assert "eur_per_question" not in found


@pytest.mark.usefixtures("pages")
def test_a_citation_that_left_the_index_is_caught(engine: Engine, view: RepoView) -> None:
    with Session(engine) as session, session.begin():
        claim = session.scalars(select(Claim).where(Claim.position == 0)).one()
        claim.citations = [{"path": CORE, "start": 20, "end": 9_999}]
    found = {m.name: m.value for m in citations(engine, [view]).metrics if m.repo is None}
    assert found["published_exist"] == 0.5


def test_each_metric_is_a_row(engine: Engine) -> None:
    metrics = [
        Metric("claims", "confirmed", None, 0.8, 10, 0.7, 0.9),
        Metric("claims", "confirmed", "acme/demo", 0.8, 1),
    ]
    save_to_db(engine, "e" * 32, {"claims": SuiteResult(metrics)})
    with Session(engine) as session:
        rows = session.scalars(select(EvalResult).order_by(EvalResult.id)).all()
        assert [(r.run_id, r.suite, r.repo, r.metric, r.value, r.n) for r in rows] == [
            ("e" * 32, "claims", None, "confirmed", 0.8, 10),
            ("e" * 32, "claims", "acme/demo", "confirmed", 0.8, 1),
        ]
        assert (rows[0].ci_low, rows[0].ci_high, rows[1].ci_low) == (0.7, 0.9, None)
