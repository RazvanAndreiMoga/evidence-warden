"""Spec m7-ui-deploy G7: loading the site's database, between two databases of our own."""

from collections.abc import Iterator

import psycopg
import pytest
from psycopg import errors, sql
from sqlalchemy import Engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from test_verify import VERIFIER, WRITER, unit_vectors
from test_verify import FakeModel as WriteModel

from evidence_warden.agents.context import load_repo_view
from evidence_warden.agents.pipeline import write_repository
from evidence_warden.agents.store import DbVerifyStore, DbWriteStore
from evidence_warden.agents.verifier import verify_repository
from evidence_warden.config import Settings
from evidence_warden.db import session as db
from evidence_warden.db.models import Repo
from evidence_warden.guard.limits import Caps, DbLimits
from evidence_warden.index.embed import CachedEmbedder, MemoryStore
from evidence_warden.index.pipeline import index_repository
from evidence_warden.index.search import search
from evidence_warden.site.export import load_site_repos, page_json
from evidence_warden.site.load import (
    CONTENT_TABLES,
    PRIVATE_TABLES,
    LoadError,
    load_site,
)
from support.demo_repo import TEXTS
from support.gitrepo import file_url, make_repo

pytestmark = pytest.mark.integration

HOME, SITE, ROLE = "warden_test_site_home", "warden_test_site", "warden_test_api"
PASSWORD = "not-a-real-password-for-tests-only"  # pragma: allowlist secret


def admin_url() -> str:
    return Settings().database_url.get_secret_value()


def url_of(database: str) -> str:
    return make_url(admin_url()).set(database=database).render_as_string(hide_password=False)


def api_url() -> str:
    url = make_url(url_of(SITE)).set(username=ROLE, password=PASSWORD)
    return url.render_as_string(hide_password=False)


def drop() -> None:
    with psycopg.connect(admin_url(), autocommit=True, connect_timeout=5) as conn:
        for name in (HOME, SITE):
            conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        conn.execute(f"DROP ROLE IF EXISTS {ROLE}")


@pytest.fixture(scope="module")
def home(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Engine]:
    """A database with one written and checked repository, and an empty one for the site."""
    drop()
    with psycopg.connect(admin_url(), autocommit=True) as conn:
        for name in (HOME, SITE):
            conn.execute(f"CREATE DATABASE {name}")
    db.upgrade(url_of(HOME))
    engine = db.get_engine(url=url_of(HOME))
    remote = make_repo(tmp_path_factory.mktemp("remote") / "demo", dict(TEXTS))
    index_repository(
        "acme/demo",
        engine=engine,
        embedder=CachedEmbedder(unit_vectors, "fake/unit", MemoryStore()),
        cache_dir=tmp_path_factory.mktemp("cache"),
        configs={},
        remote=file_url(remote),
    )
    view = load_repo_view(engine, "acme/demo")
    write_repository(view, choice=WRITER, store=DbWriteStore(engine), complete=WriteModel())
    verify_repository(view, choice=VERIFIER, store=DbVerifyStore(engine), complete=WriteModel())
    yield engine
    engine.dispose()
    drop()


@pytest.fixture(scope="module")
def loaded(home: Engine) -> Iterator[Engine]:
    report = load_site(url_of(HOME), url_of(SITE), PASSWORD, role=ROLE)
    assert report.role_created
    assert set(report.rows) == set(CONTENT_TABLES)
    assert all(rows > 0 for rows in report.rows.values()), report.rows
    engine = db.get_engine(url=api_url())
    yield engine
    engine.dispose()


def rows(url: str, table: str, order: str = "id") -> list[tuple[object, ...]]:
    with psycopg.connect(url) as conn:
        query = sql.SQL("SELECT * FROM {} ORDER BY {}").format(*map(sql.Identifier, (table, order)))
        return conn.execute(query).fetchall()


def test_a_first_load_needs_a_password_for_the_role(home: Engine) -> None:
    with pytest.raises(LoadError, match="give it a password"):
        load_site(url_of(HOME), url_of(SITE), role=ROLE)
    with pytest.raises(LoadError, match="at least"):
        load_site(url_of(HOME), url_of(SITE), "short", role=ROLE)
    assert rows(url_of(SITE), "repos") == []  # rolled back


def test_the_content_is_equal_and_nothing_private_is_copied(loaded: Engine) -> None:
    for table in CONTENT_TABLES:
        assert rows(url_of(SITE), table) == rows(url_of(HOME), table), table
    for table in PRIVATE_TABLES:
        key = "key" if table == "embedding_cache" else "id"
        assert rows(url_of(SITE), table, key) == [], table
    assert rows(url_of(HOME), "runs")


def test_a_second_load_replaces_the_first_and_keeps_the_spending(
    home: Engine, loaded: Engine
) -> None:
    limits = DbLimits(loaded, Caps(0.7, 21.0), b"test key")
    limits.reserve("a" * 32, "acme/demo")
    limits.admit("ask", "203.0.113.7:1")
    with Session(home) as session, session.begin():
        session.scalars(select(Repo)).one().ref = "v2"
    report = load_site(url_of(HOME), url_of(SITE), role=ROLE)
    assert not report.role_created
    assert rows(url_of(SITE), "repos") == rows(url_of(HOME), "repos")
    with psycopg.connect(url_of(SITE)) as conn:
        assert conn.execute("SELECT ref FROM repos").fetchall() == [("v2",)]
        assert conn.execute("SELECT count(*) FROM api_spend").fetchone() == (1,)
        # The next row gets a free id.
        nextval = "SELECT nextval(pg_get_serial_sequence('repos', 'id')) > max(id) FROM repos"
        assert conn.execute(nextval).fetchone() == (True,)


def test_the_api_role_reads_content_and_cant_change_it(loaded: Engine) -> None:
    db.require_schema(loaded)
    result = search(
        loaded,
        "acme/demo",
        "load",
        embed_query=lambda q: unit_vectors([q], "query").vectors[0],
        embed_model="fake/unit",
        k=3,
    )
    assert result.hits
    [site] = load_site_repos(loaded)
    assert page_json(site, site.pages[0])["cites"]
    for statement in (
        "UPDATE claims SET text = 'x'",
        "DELETE FROM repos",
        "INSERT INTO files (repo_id, path) VALUES (1, 'x')",
        "TRUNCATE chunks",
        "DELETE FROM api_spend",
        "SELECT * FROM asks",
        "SELECT * FROM runs",
        "CREATE TABLE mine (id int)",
        "DROP TABLE claims",
    ):
        with psycopg.connect(api_url()) as conn, pytest.raises(errors.InsufficientPrivilege):
            conn.execute(statement)
    with psycopg.connect(api_url()) as conn:
        assert conn.execute("SHOW statement_timeout").fetchone() == ("20s",)


def test_a_load_never_reaches_a_working_database(home: Engine) -> None:
    before = rows(url_of(HOME), "claims")
    with pytest.raises(LoadError, match="holds the content"):
        load_site(url_of(HOME), url_of(HOME), PASSWORD, role=ROLE)
    # The other way round: a target that has runs of its own.
    with pytest.raises(LoadError, match="isn't a site database"):
        load_site(url_of(SITE), url_of(HOME), PASSWORD, role=ROLE)
    assert rows(url_of(HOME), "claims") == before
    assert before
