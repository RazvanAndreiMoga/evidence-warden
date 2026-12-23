"""m3-verify C8: `verify` against the Compose Postgres, with a fake model (free, runs in CI).

The tests use their own database, `warden_test_verify`, and never touch development data.
"""

import json
import re
import threading
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import litellm
import psycopg
import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, func, inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from evidence_warden.agents.context import RepoView, load_repo_view
from evidence_warden.agents.pipeline import write_repository
from evidence_warden.agents.schemas import Citation
from evidence_warden.agents.store import DbVerifyStore, DbWriteStore, record_run
from evidence_warden.agents.structured import ModelChoice, RunRecord
from evidence_warden.agents.verifier import VerifyReport, verify_repository
from evidence_warden.calibration.dataset import CalibrationError, Item
from evidence_warden.calibration.run import saved_run
from evidence_warden.config import Settings
from evidence_warden.db import session as db
from evidence_warden.db.models import EMBED_DIM, Base, Claim, Page, Run
from evidence_warden.index.embed import CachedEmbedder, MemoryStore
from evidence_warden.index.pipeline import index_repository
from evidence_warden.llm import Embeddings, InputType
from evidence_warden.obs.costs import cost_report
from evidence_warden.render import load_pages, render_page
from support.demo_repo import TEXTS
from support.gitrepo import file_url, make_repo

pytestmark = pytest.mark.integration

TEST_DB = "warden_test_verify"
WRITER = ModelChoice("cheap", "test/writer", "low")
VERIFIER = ModelChoice("verifier", "test/verifier", "medium")
COST = 0.01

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
TRUE = {
    "text": "`load` returns the result of `Loader.run`.",
    "kind": "behavior",
    "citations": [{"path": "src/demo/core.py", "start": 20, "end": 22}],
}
FALSE = {
    "text": "`Loader.run` returns `self.path` unchanged.",
    "kind": "behavior",
    "citations": [{"path": "src/demo/core.py", "start": 16, "end": 17}],
}
INVALID = {
    "text": "Settings come from a file.",
    "kind": "configuration",
    "citations": [{"path": "src/demo/settings.py", "start": 1, "end": 3}],
}


def unit_vectors(texts: Sequence[str], input_type: InputType) -> Embeddings:
    return Embeddings([[1.0] + [0.0] * (EMBED_DIM - 1) for _ in texts], tokens=0)


class FakeModel:
    """Plans PLAN; drafts a true, a false and an invalid claim; never repairs anything.
    As the verifier, calls a claim contradicted if it says "unchanged", unless `silent`."""

    def __init__(self, *, silent: bool = False) -> None:
        self.lock = threading.Lock()
        self.silent = silent
        self.verify_calls = 0

    def __call__(
        self, alias: str, messages: Sequence[Mapping[str, Any]], **params: Any
    ) -> litellm.ModelResponse:
        name = params["response_format"]["json_schema"]["name"]
        task = messages[-1]["content"][-1]["text"]
        if name == "PagePlan":
            content = PLAN
        elif name == "VerifierOutput":
            with self.lock:
                self.verify_calls += 1
            labels = [
                {
                    "id": local,
                    "label": "contradicted" if "unchanged" in text else "confirmed",
                    "reason": "The cited lines decide it.",
                }
                for local, text in re.findall(r"^- (c\d+): (.*)$", task, flags=re.M)
            ]
            content = json.dumps({"labels": [] if self.silent else labels})
        elif "\nfailed:\n" in task:
            content = json.dumps({"title": "", "sections": [], "repaired": [], "dropped": []})
        else:
            content = json.dumps(
                {
                    "title": "Page",
                    "sections": [{"heading": "S", "claims": [TRUE, FALSE, INVALID]}],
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


def write(engine: Engine, view: RepoView, **kwargs: Any) -> None:
    write_repository(
        view, choice=WRITER, store=DbWriteStore(engine), complete=FakeModel(), **kwargs
    )


def verify(engine: Engine, view: RepoView, model: FakeModel | None = None) -> VerifyReport:
    return verify_repository(
        view, choice=VERIFIER, store=DbVerifyStore(engine), complete=model or FakeModel()
    )


def statuses(engine: Engine, slug: str | None = None) -> list[tuple[str, str | None]]:
    query = select(Claim.text, Claim.status).join(Page, Claim.page_id == Page.id)
    if slug is not None:
        query = query.where(Page.slug == slug)
    with Session(engine) as session:
        return [(t, s) for t, s in session.execute(query.order_by(Page.slug, Claim.position))]


def test_migration_0003_matches_the_models(engine: Engine) -> None:
    with engine.connect() as conn:
        assert compare_metadata(MigrationContext.configure(conn), Base.metadata) == []
        columns = {c["name"] for c in inspect(conn).get_columns("runs")}
    assert "job_id" in columns
    assert "write_id" not in columns


def test_verify_stores_a_label_for_every_published_claim(engine: Engine, view: RepoView) -> None:
    write(engine, view)
    report = verify(engine, view)
    assert report.counts() == {"confirmed": 4, "contradicted": 4}
    by_text: dict[str, set[str | None]] = {}
    for text, status in statuses(engine):
        by_text.setdefault(text, set()).add(status)
    assert by_text == {
        TRUE["text"]: {"confirmed"},
        FALSE["text"]: {"contradicted"},
        INVALID["text"]: {None},  # failed its citation checks: never verified
    }
    with Session(engine) as session:
        claim = session.scalars(select(Claim).where(Claim.status == "confirmed")).first()
        assert claim is not None
        assert (claim.verify_id, claim.verifier_alias, claim.verifier_model) == (
            report.verify_id,
            "verifier",
            "test/verifier",
        )
        assert claim.verifier_effort == "medium"
        assert claim.verifier_prompt_version is not None
        assert len(claim.verifier_prompt_version) == 12
        assert claim.verified_at is not None
        runs = session.scalars(select(Run).where(Run.job_id == report.verify_id)).all()
    assert {r.kind for r in runs} == {"verify"}
    assert len(runs) == report.result.batches


def test_render_leaves_out_contradicted_claims_and_shows_badges(
    engine: Engine, view: RepoView
) -> None:
    write(engine, view)
    verify(engine, view)
    repo, pages = load_pages(engine, "acme/demo")
    text = render_page(repo, next(p for p in pages if p.slug == "core"))
    assert f"{TRUE['text']}[^1] ✅" in text
    assert "unchanged" not in text
    assert "`test/verifier`" in text


def test_rewriting_a_page_leaves_its_new_claims_unverified(engine: Engine, view: RepoView) -> None:
    write(engine, view)
    verify(engine, view)
    write(engine, view, pages=["core"])
    assert {s for _, s in statuses(engine, "core")} == {None}
    assert {s for _, s in statuses(engine, "overview")} == {"confirmed", "contradicted", None}


def test_costs_list_the_verification_and_count_its_live_labels(
    engine: Engine, view: RepoView
) -> None:
    write(engine, view)
    report = verify(engine, view)
    costs = cost_report(engine, "acme/demo")
    job = next(j for j in costs.jobs if j.job_id == report.verify_id)
    assert job.kind == "verify"
    assert job.live == 8
    assert job.aliases == "verifier"
    assert job.cost_usd == pytest.approx(COST * report.result.batches)
    assert costs.live_verify_usd == pytest.approx(job.cost_usd)
    write(engine, view, pages=["core"])
    costs = cost_report(engine, "acme/demo")
    assert next(j for j in costs.jobs if j.job_id == report.verify_id).live == 6


def test_claims_a_run_cannot_label_are_left_unverified(engine: Engine, view: RepoView) -> None:
    write(engine, view)
    verify(engine, view)
    model = FakeModel(silent=True)
    report = verify(engine, view, model)
    assert report.counts() == {"unverified": 8}
    assert sorted(report.result.missing)
    assert model.verify_calls == 2 * report.result.batches  # each batch is asked twice
    with Session(engine) as session:
        labelled = session.scalar(
            select(func.count()).select_from(Claim).where(Claim.status.is_not(None))
        )
    assert labelled == 0


def test_a_saved_calibration_run_is_rebuilt_from_its_labels_and_newest_runs(
    engine: Engine, view: RepoView, tmp_path: Path
) -> None:
    def record(job: str, cost: float, version: str) -> None:
        record_run(
            engine,
            job,
            view.repo_id,
            RunRecord(
                "calibrate", None, "verifier", "test/verifier", "high", version,
                10, 5, 0, 0, cost, 1.0, "", True,
            ),
        )  # fmt: skip

    record("old-job", 0.5, "v-old")
    record("new-job", 0.25, "v-new")
    record("new-job", 0.25, "v-new")
    cites = (Citation(path="src/demo/core.py", start=20, end=22),)
    items = [Item(f"cal-{n}", "acme/demo", view.commit, "core", "page", "c", cites) for n in (1, 2)]
    path = tmp_path / "verifier-high.jsonl"
    path.write_text('{"item": "cal-1", "label": "confirmed", "reason": "r"}\n', encoding="utf-8")
    run = saved_run(engine, items, path, "verifier", "high")
    assert run.prompt_version == "v-new"
    assert run.cost_usd == pytest.approx(0.5)
    assert len(run.records) == 2
    assert run.choice == ModelChoice("verifier", "test/verifier", "high")
    assert run.missing == ["cal-2"]
    with pytest.raises(CalibrationError, match="no calibration runs recorded for verifier"):
        saved_run(engine, items, path, "verifier", "low")
