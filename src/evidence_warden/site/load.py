"""Copy the content tables to the live database (spec: docs/specs/m7-ui-deploy.md, scope 5).

One transaction replaces everything, so a visitor sees the old content or the new one. Questions,
runs, plans and caches stay at home. The API gets a role that can read the content and write only
the two limit tables.
"""

import secrets
from dataclasses import dataclass

import psycopg
from psycopg import sql
from sqlalchemy import make_url

from evidence_warden.db.models import Base
from evidence_warden.db.session import get_engine, require_schema, upgrade

CONTENT_TABLES = ("repos", "files", "symbols", "edges", "chunks", "pages", "claims")
"""Parents first."""
PRIVATE_TABLES = ("asks", "runs", "plans", "eval_results", "embedding_cache")
"""A site database has none of these rows."""
API_ROLE = "warden_api"
MIN_PASSWORD = 24
STATEMENT_TIMEOUT = "20s"


class LoadError(RuntimeError):
    pass


@dataclass(frozen=True)
class LoadReport:
    rows: dict[str, int]
    role_created: bool


def pooled_url(target_url: str, password: str, role: str = API_ROLE) -> str:
    """The API's address of the database: its own role, through Neon's connection pooler."""
    url = make_url(target_url).set(username=role, password=password)
    endpoint, dot, rest = (url.host or "").partition(".")
    if rest.endswith("neon.tech") and not endpoint.endswith("-pooler"):
        url = url.set(host=f"{endpoint}-pooler{dot}{rest}")
    return url.render_as_string(hide_password=False)


def _columns(table: str) -> sql.Composed:
    """The columns that hold data: Postgres computes the others itself."""
    names = [c.name for c in Base.metadata.tables[table].columns if c.computed is None]
    return sql.SQL(", ").join(map(sql.Identifier, names))


def load_site(
    source_url: str, target_url: str, api_password: str | None = None, *, role: str = API_ROLE
) -> LoadReport:
    """Bring the target to the latest migration, replace its content, and set up the API's role.

    `api_password` is needed the first time, when the role doesn't exist yet.
    """
    if api_password is not None and len(api_password) < MIN_PASSWORD:
        raise LoadError(f"the API role's password needs at least {MIN_PASSWORD} characters")
    require_schema(get_engine(url=source_url))
    upgrade(target_url)
    with psycopg.connect(source_url) as source, psycopg.connect(target_url) as target:
        _check_target(source, target)
        # A consistent copy, even if something is written here meanwhile.
        source.rollback()
        source.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        source.read_only = True
        for table in reversed(CONTENT_TABLES):
            # Not TRUNCATE: that would lock out visitors until the end of the load.
            target.execute(sql.SQL("DELETE FROM {}").format(sql.Identifier(table)))
        rows = {table: _copy(source, target, table) for table in CONTENT_TABLES}
        created = _grant(target, role, api_password)
    # Removes the old rows and refreshes the planner's statistics, for the vector index too.
    with psycopg.connect(target_url, autocommit=True) as target:
        for table in CONTENT_TABLES:
            target.execute(sql.SQL("VACUUM (ANALYZE) {}").format(sql.Identifier(table)))
    return LoadReport(rows, created)


def _check_target(source: psycopg.Connection, target: psycopg.Connection) -> None:
    """The load deletes, so it must never reach the source or another working database."""
    key = secrets.randbits(62)
    source.execute("SELECT pg_advisory_xact_lock(%s)", (key,))
    row = target.execute("SELECT pg_try_advisory_xact_lock(%s)", (key,)).fetchone()
    if row is None or not row[0]:
        raise LoadError("the target is the database that holds the content: nothing was changed")
    for table in PRIVATE_TABLES:
        query = sql.SQL("SELECT EXISTS (SELECT 1 FROM {})").format(sql.Identifier(table))
        row = target.execute(query).fetchone()
        if row is None or row[0]:
            raise LoadError(
                f"the target has rows in {table}, so it isn't a site database: nothing was changed"
            )


def _copy(source: psycopg.Connection, target: psycopg.Connection, table: str) -> int:
    name, columns = sql.Identifier(table), _columns(table)
    read = sql.SQL("COPY (SELECT {} FROM {} ORDER BY id) TO STDOUT").format(columns, name)
    write = sql.SQL("COPY {} ({}) FROM STDIN").format(name, columns)
    with source.cursor() as out, target.cursor() as into:
        with out.copy(read) as reading, into.copy(write) as writing:
            for block in reading:
                writing.write(block)
        rows = into.rowcount
    target.execute(
        sql.SQL(
            "SELECT setval(pg_get_serial_sequence({}, 'id'), (SELECT coalesce(max(id), 1) FROM {}))"
        ).format(sql.Literal(table), name)
    )
    return rows


def _grant(target: psycopg.Connection, name: str, password: str | None) -> bool:
    """Create the role if needed, and give it these rights and no others."""
    role = sql.Identifier(name)
    exists = target.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,)).fetchone()
    if password is not None:
        verb = sql.SQL("ALTER" if exists else "CREATE")
        target.execute(
            sql.SQL("{} ROLE {} LOGIN PASSWORD {}").format(verb, role, sql.Literal(password))
        )
    elif not exists:
        raise LoadError(f"the role {name} doesn't exist yet: give it a password")
    content = sql.SQL(", ").join(map(sql.Identifier, (*CONTENT_TABLES, "alembic_version")))
    for statement in (
        "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {role}",
        "REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {role}",
        "GRANT USAGE ON SCHEMA public TO {role}",
        "GRANT SELECT ON {content} TO {role}",
        "GRANT SELECT, INSERT, UPDATE ON api_spend TO {role}",
        "GRANT USAGE ON SEQUENCE api_spend_id_seq TO {role}",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON api_rate TO {role}",
        "ALTER ROLE {role} SET statement_timeout = {timeout}",
        "ALTER ROLE {role} SET idle_in_transaction_session_timeout = {timeout}",
    ):
        target.execute(
            sql.SQL(statement).format(
                role=role, content=content, timeout=sql.Literal(STATEMENT_TIMEOUT)
            )
        )
    return exists is None
