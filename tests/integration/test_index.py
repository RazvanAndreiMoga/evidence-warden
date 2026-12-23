"""Spec B9: migrations, the full index pipeline and hybrid search against the Compose Postgres.

A deterministic fake embedder (hashed bag of words) replaces the model, so this runs in CI for free.
The tests use their own database, `warden_test_index`, and never touch development data.
"""

import hashlib
import math
from collections.abc import Iterator, Sequence
from pathlib import Path

import psycopg
import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from evidence_warden.config import Settings
from evidence_warden.db import session as db
from evidence_warden.db.models import EMBED_DIM, Base, Chunk, Edge, File, Repo, Symbol
from evidence_warden.index.chunk import split_identifiers
from evidence_warden.index.embed import CachedEmbedder
from evidence_warden.index.pipeline import IndexSummary, index_repository
from evidence_warden.index.search import SearchError, search
from evidence_warden.index.store import DbEmbeddingStore
from evidence_warden.llm import Embeddings, InputType
from support.gitrepo import commit_files, file_url, make_repo

pytestmark = pytest.mark.integration

TEST_DB = "warden_test_index"
FAKE_MODEL = "fake/hashed-bag-of-words"
FAKE_AWS_KEY = "AKIA" + "Z" * 4 + "Q7XW2" + "LMNOPQ3"  # assembled at run time; see test_redact

REPO_FILES: dict[str, str | bytes] = {
    "README.md": "# Minipkg\n\nA tiny client used to test EvidenceWarden.\n",
    "pyproject.toml": '[project]\nname = "minipkg"\nversion = "0.1.0"\n',
    "docs/guide.md": "# Guide\n\nDocumentation is kept aside and never indexed.\n",
    "data.txt": b"\x00\x01binary",
    "src/minipkg/__init__.py": "from .client import Client\nfrom .retry import *\n",
    "src/minipkg/retry.py": (
        '__all__ = ["backoff_delay"]\n\n\n'
        "def backoff_delay(attempt: int) -> float:\n"
        '    """Exponential backoff with jitter: how long to wait before the next retry."""\n'
        "    return min(60.0, 2.0**attempt)\n"
    ),
    "src/minipkg/client.py": (
        "from .retry import backoff_delay\n\n\n"
        "class Client:\n"
        '    """Sends requests and retries failed ones."""\n\n'
        "    def get(self, url: str) -> str:\n"
        "        delay = backoff_delay(1)\n"
        "        return self._send(url, delay)\n\n"
        "    def _send(self, url: str, delay: float) -> str:\n"
        '        return f"{url} after {delay}"\n'
    ),
    "src/minipkg/settings.py": f'AWS_ACCESS_KEY_ID = "{FAKE_AWS_KEY}"\nREGION = "eu-central-1"\n',
    "tests/test_client.py": (
        "import minipkg\n\n\ndef test_get():\n    assert minipkg.Client().get('/x')\n"
    ),
}


def hashed_bag_of_words(texts: Sequence[str], input_type: InputType) -> Embeddings:
    vectors = []
    for text_ in texts:
        vector = [0.0] * EMBED_DIM
        vector[0] = 1e-3  # never all zeros: cosine distance would be undefined
        for word in split_identifiers(text_).lower().split():
            slot = (
                int.from_bytes(hashlib.blake2b(word.encode(), digest_size=4).digest()) % EMBED_DIM
            )
            vector[slot] += 1.0
        norm = math.sqrt(sum(x * x for x in vector))
        vectors.append([x / norm for x in vector])
    return Embeddings(vectors, tokens=sum(len(t) // 4 for t in texts))


@pytest.fixture(scope="module")
def db_url() -> Iterator[str]:
    admin = Settings().database_url.get_secret_value()
    url = make_url(admin).set(database=TEST_DB).render_as_string(hide_password=False)
    with psycopg.connect(admin, autocommit=True, connect_timeout=5) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {TEST_DB}")
    db.upgrade(url)
    yield url
    db.get_engine(url=url).dispose()
    with psycopg.connect(admin, autocommit=True, connect_timeout=5) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")


@pytest.fixture(scope="module")
def engine(db_url: str) -> Engine:
    return db.get_engine(url=db_url)


@pytest.fixture(scope="module")
def remote(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return make_repo(tmp_path_factory.mktemp("remote") / "minipkg", REPO_FILES)


def run_index(engine: Engine, remote: Path, cache: Path) -> IndexSummary:
    embedder = CachedEmbedder(hashed_bag_of_words, FAKE_MODEL, DbEmbeddingStore(engine))
    return index_repository(
        "test/minipkg",
        engine=engine,
        embedder=embedder,
        cache_dir=cache,
        configs={},
        remote=file_url(remote),
    )


@pytest.fixture(scope="module")
def indexed(engine: Engine, remote: Path, tmp_path_factory: pytest.TempPathFactory) -> IndexSummary:
    return run_index(engine, remote, tmp_path_factory.mktemp("cache"))


def run_search(engine: Engine, query: str, **kwargs: object) -> list[str]:
    result = search(
        engine,
        "test/minipkg",
        query,
        embed_query=lambda q: hashed_bag_of_words([q], "query").vectors[0],
        embed_model=FAKE_MODEL,
        **kwargs,  # type: ignore[arg-type]
    )
    return result.files()


def test_migrations_match_the_models_and_downgrade_cleanly(db_url: str, engine: Engine) -> None:
    with engine.connect() as conn:
        assert compare_metadata(MigrationContext.configure(conn), Base.metadata) == []
    engine.dispose()
    db.downgrade(db_url, "base")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT to_regclass('chunks')")).scalar() is None
    with pytest.raises(db.SchemaMissingError, match="no index tables"):
        db.require_schema(engine)
    engine.dispose()
    db.upgrade(db_url)


def test_require_schema_wants_the_migration_this_code_needs(db_url: str, engine: Engine) -> None:
    db.require_schema(engine)
    engine.dispose()
    db.downgrade(db_url, "0003")
    with pytest.raises(db.SchemaMissingError, match=r"at migration 0003, but .* `make migrate`"):
        db.require_schema(engine)
    engine.dispose()
    db.upgrade(db_url)
    db.require_schema(engine)
    with engine.begin() as conn:
        head = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        conn.execute(text("UPDATE alembic_version SET version_num = 'later'"))
    with pytest.raises(db.SchemaMissingError, match=r"migration later, .* update the code"):
        db.require_schema(engine)
    with engine.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = :head"), {"head": head})


def test_index_fills_every_table(indexed: IndexSummary, engine: Engine) -> None:
    assert indexed.files == 7
    assert indexed.skipped == {"binary_or_not_utf8": 1, "excluded": 1}
    assert indexed.redactions >= 1
    with Session(engine) as session:
        repo = session.scalars(select(Repo)).one()
        assert (repo.name, repo.commit_sha, repo.embed_model) == (
            "test/minipkg",
            indexed.commit,
            FAKE_MODEL,
        )
        assert repo.stats["chunks"] == indexed.chunks
        paths = set(session.scalars(select(File.path)))
        assert "docs/guide.md" not in paths
        assert "src/minipkg/retry.py" in paths
        assert session.scalar(select(func.count()).select_from(Chunk)) == indexed.chunks
        assert session.scalar(select(func.count()).select_from(Symbol)) == indexed.symbols
        call = session.execute(
            select(Symbol.qualname)
            .join(Edge, Edge.dst_symbol_id == Symbol.id)
            .where(Edge.kind == "calls", Edge.dst_name == "backoff_delay")
        ).scalar_one()
        assert call == "minipkg.retry.backoff_delay"


def test_the_planted_key_is_in_no_table(indexed: IndexSummary, engine: Engine) -> None:
    with Session(engine) as session:
        for column in (
            File.content,
            Chunk.text,
            Chunk.search_text,
            Symbol.signature,
            Symbol.docstring,
            Edge.dst_name,
        ):
            hits = session.scalar(select(func.count()).where(column.contains(FAKE_AWS_KEY)))
            assert hits == 0, f"fake key found in {column}"
        settings_py = session.scalars(
            select(File.content).where(File.path == "src/minipkg/settings.py")
        ).one()
        assert settings_py.split("\n")[1] == 'REGION = "eu-central-1"'  # lines did not move


def test_reindexing_the_same_commit_replaces_it_and_uses_the_cache(
    indexed: IndexSummary, engine: Engine, remote: Path, tmp_path: Path
) -> None:
    again = run_index(engine, remote, tmp_path / "cache")
    assert again.commit == indexed.commit
    assert again.embed.cached == again.embed.texts
    assert again.embed.calls == 0
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Repo)) == 1
        assert session.scalar(select(func.count()).select_from(Chunk)) == indexed.chunks


def test_hybrid_search_finds_the_right_file(indexed: IndexSummary, engine: Engine) -> None:
    assert run_search(engine, "how long to wait before retrying, exponential backoff")[0] == (
        "src/minipkg/retry.py"
    )
    assert run_search(engine, "Client sends requests")[0] == "src/minipkg/client.py"


def test_expand_lists_callers_and_callees(indexed: IndexSummary, engine: Engine) -> None:
    result = search(
        engine,
        "minipkg",  # a unique short name works too
        "Client.get",
        embed_query=lambda q: hashed_bag_of_words([q], "query").vectors[0],
        embed_model=FAKE_MODEL,
        expand=True,
    )
    related = {(r.relation, r.qualname) for r in result.related}
    assert ("callee", "minipkg.retry.backoff_delay") in related
    assert ("callee", "minipkg.client.Client._send") in related
    assert ("caller", "tests.test_client.test_get") in related


def test_search_refuses_unknown_repos_and_other_embedding_models(
    indexed: IndexSummary, engine: Engine
) -> None:
    with pytest.raises(SearchError, match="not indexed"):
        search(engine, "nobody/nothing", "x", embed_query=lambda q: [0.0], embed_model=FAKE_MODEL)
    with pytest.raises(SearchError, match="index it again"):
        search(engine, "test/minipkg", "x", embed_query=lambda q: [0.0], embed_model="other/model")


def test_a_new_commit_is_stored_beside_the_old_one(
    indexed: IndexSummary, engine: Engine, remote: Path, tmp_path: Path
) -> None:
    commit_files(remote, {"src/minipkg/extra.py": "def extra():\n    return 1\n"}, "add extra")
    newer = run_index(engine, remote, tmp_path / "cache")
    assert newer.commit != indexed.commit
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Repo)) == 2
    assert "src/minipkg/extra.py" in run_search(engine, "extra", k=50)
