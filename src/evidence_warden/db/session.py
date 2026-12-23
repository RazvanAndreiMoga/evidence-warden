"""Engine and migrations.

`DATABASE_URL` is a plain `postgresql://` URL; SQLAlchemy reaches it through psycopg 3.
"""

from functools import lru_cache
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, create_engine, inspect

from evidence_warden.config import Settings, get_settings

MIGRATIONS = Path(__file__).parent / "migrations"


def sqlalchemy_url(url: str) -> str:
    """`postgresql://…` → `postgresql+psycopg://…` (psycopg 3, not the default psycopg2)."""
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


@lru_cache(maxsize=4)
def _engine(url: str) -> Engine:
    return create_engine(sqlalchemy_url(url), pool_pre_ping=True)


def get_engine(settings: Settings | None = None, *, url: str | None = None) -> Engine:
    settings = settings or get_settings()
    return _engine(url or settings.database_url.get_secret_value())


def alembic_config(url: str) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    # ConfigParser interpolation would choke on a "%" in a URL-encoded password.
    config.set_main_option("sqlalchemy.url", sqlalchemy_url(url).replace("%", "%%"))
    return config


def upgrade(url: str, revision: str = "head") -> None:
    command.upgrade(alembic_config(url), revision)


def downgrade(url: str, revision: str) -> None:
    command.downgrade(alembic_config(url), revision)


class SchemaMissingError(RuntimeError):
    pass


def require_schema(engine: Engine) -> None:
    """Fail with a hint, before any work or model call, unless the database is at the migration
    this code needs. Otherwise a missing table shows up only when a paid answer is saved."""
    if not inspect(engine).has_table("chunks"):
        raise SchemaMissingError("the database has no index tables: run `make migrate` first")
    script = ScriptDirectory(str(MIGRATIONS))
    head = script.get_current_head()
    with engine.connect() as conn:
        current = MigrationContext.configure(conn).get_current_revision()
    if current == head:
        return
    if current is not None and current not in {r.revision for r in script.walk_revisions()}:
        raise SchemaMissingError(
            f"the database is at migration {current}, which this code doesn't know "
            f"(its latest is {head}): update the code"
        )
    raise SchemaMissingError(
        f"the database is at migration {current}, but this code needs {head}: "
        "run `make migrate` first"
    )
