"""Database tables for the index (spec: docs/specs/m1-index.md).

Migrations live in `migrations/`.
"""

from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    Computed,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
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
        BigInteger, ForeignKey("symbols.id", ondelete="CASCADE")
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
