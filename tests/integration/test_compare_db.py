"""F1: `warden compare` reads the stored plan, records its calls in `runs` and leaves the
published pages alone. Its own database, `warden_test_compare`; a fake model, free, runs in CI."""

import json
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from evidence_warden import cli_compare, llm
from evidence_warden.agents.context import load_repo_view
from evidence_warden.agents.planner import PageSpec
from evidence_warden.agents.store import DbWriteStore
from evidence_warden.cli import app
from evidence_warden.config import Settings
from evidence_warden.db.models import EMBED_DIM, Page, Run
from evidence_warden.evals.comparison import (
    labels_path,
    pages_path,
    read_page_labels,
    read_pages,
    verify_pages,
    write_pages,
)
from evidence_warden.evals.gate import gate_database
from evidence_warden.index.embed import CachedEmbedder, MemoryStore
from evidence_warden.index.pipeline import index_repository
from evidence_warden.llm import Embeddings
from support.demo_repo import TEXTS
from support.fake_llm import FakeStructured, text_of
from support.gitrepo import file_url, make_repo

pytestmark = pytest.mark.integration

CLAIM = {
    "text": "`load` returns the result of `Loader.run`.",
    "kind": "behavior",
    "citations": [{"path": "src/demo/core.py", "start": 20, "end": 22}],
}


def embedder() -> CachedEmbedder:
    return CachedEmbedder(
        lambda texts, _: Embeddings([[1.0] + [0.0] * (EMBED_DIM - 1) for _ in texts], tokens=0),
        "fake/unit",
        MemoryStore(),
    )


@pytest.fixture(scope="module")
def engine(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Engine]:
    admin = Settings().database_url.get_secret_value()
    remote = make_repo(tmp_path_factory.mktemp("remote") / "demo", dict(TEXTS))
    with gate_database(admin, "warden_test_compare") as engine:
        index_repository(
            "acme/demo",
            engine=engine,
            embedder=embedder(),
            cache_dir=tmp_path_factory.mktemp("cache"),
            configs={},
            remote=file_url(remote),
        )
        view = load_repo_view(engine, "acme/demo")
        spec = PageSpec(
            slug="core",
            kind="module",
            title="Core",
            focus="F.",
            position=0,
            paths=["src/demo/core.py"],
            symbols=[],
        )
        DbWriteStore(engine).save_plan(view.repo_id, "w" * 32, [spec], "v1")
        yield engine


def reply(number: int, messages: list[dict[str, Any]]) -> str:
    if "c1: " in text_of(messages)[-400:]:
        return json.dumps({"labels": [{"id": "c1", "reason": "Yes.", "label": "confirmed"}]})
    sections = [{"heading": "S", "claims": [CLAIM]}]
    return json.dumps({"title": "Core", "sections": sections, "repaired": [], "dropped": []})


def test_write_then_verify(engine: Engine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    model = FakeStructured(reply, cost=0.25)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_compare, "get_engine", lambda _: engine)
    monkeypatch.setattr(cli_compare, "db_embedder", lambda *_: embedder())
    monkeypatch.setattr(cli_compare, "write_pages", partial(write_pages, complete=model))
    monkeypatch.setattr(cli_compare, "verify_pages", partial(verify_pages, complete=model))
    monkeypatch.setattr(llm, "alias_model", lambda alias, **_: f"test/{alias}")
    args = ["--writer", "open", "--repo", "acme/demo"]

    written = CliRunner().invoke(app, ["compare", "write", *args])
    assert written.exit_code == 0, written.output
    assert "$0.2500 spent" in written.output
    checked = CliRunner().invoke(app, ["compare", "verify", *args])
    assert checked.exit_code == 0, checked.output

    (row,) = read_pages(pages_path("open", "acme/demo"))
    assert (row.slug, row.model, len(row.claims)) == ("core", "test/open", 1)
    assert read_page_labels(labels_path("open", "acme/demo"))["core/c1"].label == "confirmed"
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Page)) == 0
        runs = session.scalars(select(Run).order_by(Run.id)).all()
        assert [(r.kind, r.model_alias, r.page_id) for r in runs] == [
            ("draft", "open", None),
            ("verify", "verifier", None),
        ]


def test_only_the_compared_writers_can_run() -> None:
    result = CliRunner().invoke(app, ["compare", "write", "--writer", "judge"])
    assert result.exit_code == 1
    assert "judge is not a writer" in result.output
