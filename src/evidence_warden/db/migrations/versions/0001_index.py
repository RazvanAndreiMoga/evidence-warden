"""Index tables: repos, files, symbols, edges, chunks, embedding_cache (spec: m1-index).

Revision ID: 0001
Revises:
Create Date: 2026-12-20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DIM = 1024  # frozen here on purpose: a new size needs a new migration


def _id() -> sa.Column[int]:
    return sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True)


def _fk(name: str, table: str, *, nullable: bool = False) -> sa.Column[int]:
    return sa.Column(
        name,
        sa.BigInteger(),
        sa.ForeignKey(f"{table}.id", ondelete="CASCADE"),
        nullable=nullable,
    )


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "repos",
        _id(),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("ref", sa.Text(), nullable=True),
        sa.Column("commit_sha", sa.String(40), nullable=False),
        sa.Column("embed_model", sa.Text(), nullable=False),
        sa.Column("stats", postgresql.JSONB(), nullable=False),
        sa.Column(
            "indexed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("url", "commit_sha"),
    )
    op.create_index("ix_repos_name", "repos", ["name"])

    op.create_table(
        "files",
        _id(),
        _fk("repo_id", "repos"),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("sha", sa.String(40), nullable=False),
        sa.Column("language", sa.String(16), nullable=False),
        sa.Column("loc", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("redactions", sa.Integer(), nullable=False),
        sa.Column("parse_error", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("repo_id", "path"),
    )
    op.create_index("ix_files_repo_id", "files", ["repo_id"])

    op.create_table(
        "symbols",
        _id(),
        _fk("repo_id", "repos"),
        _fk("file_id", "files"),
        _fk("parent_id", "symbols", nullable=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("qualname", sa.Text(), nullable=False),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.Column("signature", sa.Text(), nullable=True),
        sa.Column("docstring", sa.Text(), nullable=True),
    )
    op.create_index("ix_symbols_file_id", "symbols", ["file_id"])
    op.create_index("ix_symbols_repo_qualname", "symbols", ["repo_id", "qualname"])
    op.create_index("ix_symbols_repo_name", "symbols", ["repo_id", "name"])

    op.create_table(
        "edges",
        _id(),
        _fk("repo_id", "repos"),
        _fk("src_symbol_id", "symbols"),
        _fk("dst_symbol_id", "symbols", nullable=True),
        sa.Column("dst_name", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("line", sa.Integer(), nullable=True),
        sa.Column("resolution", sa.String(8), nullable=True),
    )
    op.create_index("ix_edges_repo_id", "edges", ["repo_id"])
    op.create_index("ix_edges_src_symbol_id", "edges", ["src_symbol_id"])
    op.create_index("ix_edges_dst_symbol_id", "edges", ["dst_symbol_id"])

    op.create_table(
        "chunks",
        _id(),
        _fk("repo_id", "repos"),
        _fk("file_id", "files"),
        _fk("symbol_id", "symbols", nullable=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("search_text", sa.Text(), nullable=False),
        sa.Column(
            "tsv",
            postgresql.TSVECTOR(),
            sa.Computed("to_tsvector('english', search_text)", persisted=True),
            nullable=False,
        ),
        sa.Column("embedding", Vector(DIM), nullable=False),
    )
    op.create_index("ix_chunks_repo_id", "chunks", ["repo_id"])
    op.create_index("ix_chunks_file_id", "chunks", ["file_id"])
    op.create_index("ix_chunks_symbol_id", "chunks", ["symbol_id"])
    op.create_index("ix_chunks_tsv", "chunks", ["tsv"], postgresql_using="gin")
    op.create_index(
        "ix_chunks_embedding",
        "chunks",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_with={"m": 16, "ef_construction": 64},
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )

    op.create_table(
        "embedding_cache",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("input_type", sa.String(16), nullable=False),
        sa.Column("embedding", Vector(DIM), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )


def downgrade() -> None:
    for table in ("embedding_cache", "chunks", "edges", "symbols", "files", "repos"):
        op.drop_table(table)
    # The extension stays: other database objects may use it, and dropping it needs superuser.
