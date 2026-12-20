"""Spec A8: the Compose Postgres has pgvector, at the version Neon runs (ADR-0002)."""

import psycopg
import pytest

from evidence_warden.config import Settings
from evidence_warden.doctor import check_database

pytestmark = pytest.mark.integration

NEON_PGVECTOR = "0.8.7"


@pytest.fixture
def conn() -> psycopg.Connection[tuple[object, ...]]:
    url = Settings().database_url.get_secret_value()
    return psycopg.connect(url, connect_timeout=5, autocommit=True)


def test_doctor_database_check_passes() -> None:
    result = check_database(Settings())
    assert result.ok, result.detail


def test_vector_extension_works(conn: psycopg.Connection[tuple[object, ...]]) -> None:
    with conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        row = conn.execute("SELECT '[1,2,3]'::vector <-> '[1,2,4]'::vector").fetchone()
    assert row is not None
    assert row[0] == pytest.approx(1.0)


def test_versions_match_production(conn: psycopg.Connection[tuple[object, ...]]) -> None:
    with conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        server = conn.execute("SHOW server_version").fetchone()
        vector = conn.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
        vector_row = vector.fetchone()
    assert server is not None
    assert str(server[0]).startswith("16.")
    assert vector_row == (NEON_PGVECTOR,)
