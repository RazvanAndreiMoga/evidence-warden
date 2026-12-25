"""Database tables for the index (spec: docs/specs/m1-index.md).

Migrations live in `migrations/`.
"""

from datetime import date, datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    Computed,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

EMBED_DIM = 1024
"""Vector size of the `embed` alias (ADR-0001). Changing it needs a migration."""

TSV_CONFIG = "english"


class Base(DeclarativeBase):
    pass


def _id() -> Mapped[int]:
    return mapped_column(BigInteger, primary_key=True, autoincrement=True)


def _repo_fk() -> Mapped[int]:
    return mapped_column(BigInteger, ForeignKey("repos.id", ondelete="CASCADE"), index=True)


class Repo(Base):
    __tablename__ = "repos"
    __table_args__ = (UniqueConstraint("url", "commit_sha"),)

    id: Mapped[int] = _id()
    url: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text, index=True)
    """`owner/name`."""
    ref: Mapped[str | None] = mapped_column(Text)
    commit_sha: Mapped[str] = mapped_column(String(40))
    embed_model: Mapped[str] = mapped_column(Text)
    stats: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    indexed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class File(Base):
    __tablename__ = "files"
    __table_args__ = (UniqueConstraint("repo_id", "path"),)

    id: Mapped[int] = _id()
    repo_id: Mapped[int] = _repo_fk()
    path: Mapped[str] = mapped_column(Text)
    sha: Mapped[str] = mapped_column(String(40))
    """Git blob SHA at the indexed commit."""
    language: Mapped[str] = mapped_column(String(16))
    loc: Mapped[int] = mapped_column(Integer)
    content: Mapped[str] = mapped_column(Text)
    """The text after secret redaction. Line numbers match the commit."""
    redactions: Mapped[int] = mapped_column(Integer, default=0)
    parse_error: Mapped[bool] = mapped_column(Boolean, default=False)


class Symbol(Base):
    __tablename__ = "symbols"
    __table_args__ = (
        Index("ix_symbols_repo_qualname", "repo_id", "qualname"),
        Index("ix_symbols_repo_name", "repo_id", "name"),
    )

    id: Mapped[int] = _id()
    repo_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("repos.id", ondelete="CASCADE"))
    file_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("files.id", ondelete="CASCADE"), index=True
    )
    parent_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("symbols.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(16))
    """module, class, function or method."""
    name: Mapped[str] = mapped_column(Text)
    qualname: Mapped[str] = mapped_column(Text)
    start_line: Mapped[int] = mapped_column(Integer)
    end_line: Mapped[int] = mapped_column(Integer)
    signature: Mapped[str | None] = mapped_column(Text)
    docstring: Mapped[str | None] = mapped_column(Text)


class Edge(Base):
    __tablename__ = "edges"

    id: Mapped[int] = _id()
    repo_id: Mapped[int] = _repo_fk()
    src_symbol_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("symbols.id", ondelete="CASCADE"), index=True
    )
    dst_symbol_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("symbols.id", ondelete="CASCADE"), index=True
    )
    dst_name: Mapped[str] = mapped_column(Text)
    """The target as written in the code (imports: the absolute dotted name)."""
    kind: Mapped[str] = mapped_column(String(16))
    """contains, imports, calls or inherits."""
    line: Mapped[int | None] = mapped_column(Integer)
    resolution: Mapped[str | None] = mapped_column(String(8))
    """exact, name (unique-name fallback), or NULL when unresolved."""


class Chunk(Base):
    __tablename__ = "chunks"
    __table_args__ = (
        Index(
            "ix_chunks_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        Index("ix_chunks_tsv", "tsv", postgresql_using="gin"),
    )

    id: Mapped[int] = _id()
    repo_id: Mapped[int] = _repo_fk()
    file_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("files.id", ondelete="CASCADE"), index=True
    )
    symbol_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("symbols.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(16))
    """header, function, class, module or text."""
    start_line: Mapped[int] = mapped_column(Integer)
    end_line: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    search_text: Mapped[str] = mapped_column(Text)
    tsv: Mapped[str] = mapped_column(
        TSVECTOR, Computed(f"to_tsvector('{TSV_CONFIG}', search_text)", persisted=True)
    )
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBED_DIM))


class EmbeddingCache(Base):
    __tablename__ = "embedding_cache"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    """sha256 of model, input type and text."""
    model: Mapped[str] = mapped_column(Text)
    input_type: Mapped[str] = mapped_column(String(16))
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBED_DIM))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ---------------------------------------------------------------------------------- M2: writing
# Spec: docs/specs/m2-write.md. Migration 0002.


class Page(Base):
    __tablename__ = "pages"
    __table_args__ = (UniqueConstraint("repo_id", "slug"),)

    id: Mapped[int] = _id()
    repo_id: Mapped[int] = _repo_fk()
    write_id: Mapped[str] = mapped_column(String(32), index=True)
    """The `warden write` invocation that produced the page; its runs share it."""
    slug: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(16))
    """overview, architecture, module, flow, configuration, extension or testing."""
    focus: Mapped[str] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer)
    writer_alias: Mapped[str] = mapped_column(String(16))
    writer_model: Mapped[str] = mapped_column(Text)
    effort: Mapped[str | None] = mapped_column(String(8))
    prompt_version: Mapped[str] = mapped_column(String(64))
    stats: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Claim(Base):
    __tablename__ = "claims"

    id: Mapped[int] = _id()
    page_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("pages.id", ondelete="CASCADE"), index=True
    )
    section: Mapped[str] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(16))
    citations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    """[{path, start, end}], line numbers at the repository's indexed commit."""
    citation_valid: Mapped[bool] = mapped_column(Boolean)
    check_errors: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    """[{check, message, citation}] for each failed citation check (guard/citations.py)."""
    repair_round: Mapped[int] = mapped_column(Integer, default=0)
    """0 if the first draft was valid, otherwise the round that last changed it."""
    status: Mapped[str | None] = mapped_column(String(16))
    """Set by the verifier (M3): confirmed, plausible, unverifiable or contradicted."""
    verifier_model: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verify_id: Mapped[str | None] = mapped_column(String(32), index=True)
    """The `warden verify` invocation that set `status`."""
    verifier_alias: Mapped[str | None] = mapped_column(String(16))
    verifier_effort: Mapped[str | None] = mapped_column(String(8))
    verifier_prompt_version: Mapped[str | None] = mapped_column(String(64))
    rewrites: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=sql_text("'[]'::jsonb")
    )
    """Earlier versions of the sentence, oldest first: [{round, text, status, reason, verify_id,
    rewrite_id}] (m5-evals, scope 1). The first one is the writer's own draft; `rewrite_id` is
    the `warden rewrite` invocation that replaced the version."""


class Plan(Base):
    """A normalised page plan; `warden write --pages` reuses the latest one."""

    __tablename__ = "plans"

    id: Mapped[int] = _id()
    repo_id: Mapped[int] = _repo_fk()
    write_id: Mapped[str] = mapped_column(String(32), index=True)
    prompt_version: Mapped[str] = mapped_column(String(64))
    pages: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[int] = _id()
    job_id: Mapped[str | None] = mapped_column(String(32), index=True)
    """The CLI invocation that made the call: a write, a verify, a calibration step, or one
    question (`asks.ask_id`)."""
    repo_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("repos.id", ondelete="SET NULL"), index=True
    )
    page_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("pages.id", ondelete="SET NULL"), index=True
    )
    kind: Mapped[str] = mapped_column(String(16))
    """plan, draft, repair, verify, rewrite, calibrate, alter, ask or judge."""
    page_slug: Mapped[str | None] = mapped_column(Text)
    model_alias: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(Text)
    effort: Mapped[str | None] = mapped_column(String(8))
    prompt_version: Mapped[str | None] = mapped_column(String(64))
    tokens_in: Mapped[int] = mapped_column(Integer)
    tokens_out: Mapped[int] = mapped_column(Integer)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float)
    seconds: Mapped[float] = mapped_column(Float)
    langfuse_trace_id: Mapped[str | None] = mapped_column(String(32))
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    """False when the call failed or its output failed the schema; it is still paid for."""
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ---------------------------------------------------------------------------------- M4: asking
# Spec: docs/specs/m4-ask-mcp.md, scope 4. Migration 0004.


class Ask(Base):
    """One question to the Ask agent and its checked answer; its model calls are `runs` rows
    with `job_id = ask_id`."""

    __tablename__ = "asks"

    id: Mapped[int] = _id()
    ask_id: Mapped[str] = mapped_column(String(32), unique=True)
    repo_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("repos.id", ondelete="SET NULL"), index=True
    )
    source: Mapped[str] = mapped_column(String(8))
    """cli, api or eval."""
    question: Mapped[str] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text)
    """The checked answer, in Markdown with footnotes."""
    draft: Mapped[str] = mapped_column(Text)
    """The model's own text, before the check."""
    status: Mapped[str] = mapped_column(String(16))
    """grounded, partial, refused or ungrounded (guard/answers.py)."""
    citations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    """[{n, path, start, end, url}]"""
    dropped: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    """[{path, start, end, reason}]"""
    uncited: Mapped[int] = mapped_column(Integer, default=0)
    truncated: Mapped[bool] = mapped_column(Boolean, default=False)
    steps: Mapped[int] = mapped_column(Integer)
    tool_calls: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    """[{step, name, args, chars, error}]"""
    alias: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(Text)
    """The model that answered the last call."""
    effort: Mapped[str | None] = mapped_column(String(8))
    prompt_version: Mapped[str] = mapped_column(String(64))
    tokens_in: Mapped[int] = mapped_column(Integer)
    tokens_out: Mapped[int] = mapped_column(Integer)
    cost_usd: Mapped[float] = mapped_column(Float)
    seconds: Mapped[float] = mapped_column(Float)
    first_token_seconds: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ---------------------------------------------------------------------------------- M5: evals
# Spec: docs/specs/m5-evals.md. Migration 0005.


class EvalResult(Base):
    """One metric of one eval run, for one repository or for all of them."""

    __tablename__ = "eval_results"

    id: Mapped[int] = _id()
    run_id: Mapped[str] = mapped_column(String(32), index=True)
    suite: Mapped[str] = mapped_column(String(16))
    repo: Mapped[str | None] = mapped_column(Text)
    """Null for all repositories together."""
    metric: Mapped[str] = mapped_column(String(48))
    value: Mapped[float] = mapped_column(Float)
    ci_low: Mapped[float | None] = mapped_column(Float)
    ci_high: Mapped[float | None] = mapped_column(Float)
    n: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# --------------------------------------------------------------------------------- M7: live site
# Spec: docs/specs/m7-ui-deploy.md, scope 3. Migration 0006. The only tables the live API writes.


class ApiSpend(Base):
    """What one question on the live site cost. It holds neither the question nor the answer."""

    __tablename__ = "api_spend"

    id: Mapped[int] = _id()
    ask_id: Mapped[str] = mapped_column(String(32), unique=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    """UTC."""
    repo: Mapped[str] = mapped_column(Text)
    alias: Mapped[str] = mapped_column(String(16))
    model: Mapped[str | None] = mapped_column(Text)
    reserved_usd: Mapped[float] = mapped_column(Float)
    cost_usd: Mapped[float | None] = mapped_column(Float)
    """Null until the question is finished; the reservation counts until then."""
    status: Mapped[str] = mapped_column(String(16))
    """open, error, or the status of the answer."""
    seconds: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ApiRate(Base):
    """Requests of one visitor in one window."""

    __tablename__ = "api_rate"

    scope: Mapped[str] = mapped_column(String(16), primary_key=True)
    """ask or mcp, and the window's length in seconds."""
    visitor: Mapped[str] = mapped_column(String(32), primary_key=True)
    """A keyed hash that changes every day; never an address."""
    window_start: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), primary_key=True, index=True
    )
    count: Mapped[int] = mapped_column(Integer)
