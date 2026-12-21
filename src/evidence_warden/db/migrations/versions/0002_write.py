"""Writing tables: plans, pages, claims, runs (spec: m2-write).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-21
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _id() -> sa.Column[int]:
    return sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True)


def _created_at() -> sa.Column[object]:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "plans",
        _id(),
        sa.Column(
            "repo_id",
            sa.BigInteger(),
            sa.ForeignKey("repos.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("write_id", sa.String(32), nullable=False),
        sa.Column("prompt_version", sa.String(64), nullable=False),
        sa.Column("pages", postgresql.JSONB(), nullable=False),
        _created_at(),
    )
    op.create_index("ix_plans_repo_id", "plans", ["repo_id"])
    op.create_index("ix_plans_write_id", "plans", ["write_id"])

    op.create_table(
        "pages",
        _id(),
        sa.Column(
            "repo_id",
            sa.BigInteger(),
            sa.ForeignKey("repos.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("write_id", sa.String(32), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("focus", sa.Text(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("writer_alias", sa.String(16), nullable=False),
        sa.Column("writer_model", sa.Text(), nullable=False),
        sa.Column("effort", sa.String(8), nullable=True),
        sa.Column("prompt_version", sa.String(64), nullable=False),
        sa.Column("stats", postgresql.JSONB(), nullable=False),
        _created_at(),
        sa.UniqueConstraint("repo_id", "slug"),
    )
    op.create_index("ix_pages_repo_id", "pages", ["repo_id"])
    op.create_index("ix_pages_write_id", "pages", ["write_id"])

    op.create_table(
        "claims",
        _id(),
        sa.Column(
            "page_id",
            sa.BigInteger(),
            sa.ForeignKey("pages.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("section", sa.Text(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("citations", postgresql.JSONB(), nullable=False),
        sa.Column("citation_valid", sa.Boolean(), nullable=False),
        sa.Column("check_errors", postgresql.JSONB(), nullable=False),
        sa.Column("repair_round", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=True),
        sa.Column("verifier_model", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_claims_page_id", "claims", ["page_id"])

    op.create_table(
        "runs",
        _id(),
        sa.Column("write_id", sa.String(32), nullable=True),
        sa.Column(
            "repo_id",
            sa.BigInteger(),
            sa.ForeignKey("repos.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "page_id",
            sa.BigInteger(),
            sa.ForeignKey("pages.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("page_slug", sa.Text(), nullable=True),
        sa.Column("model_alias", sa.String(16), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("effort", sa.String(8), nullable=True),
        sa.Column("prompt_version", sa.String(64), nullable=True),
        sa.Column("tokens_in", sa.Integer(), nullable=False),
        sa.Column("tokens_out", sa.Integer(), nullable=False),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=False),
        sa.Column("cache_write_tokens", sa.Integer(), nullable=False),
        sa.Column("cost_usd", sa.Float(), nullable=False),
        sa.Column("seconds", sa.Float(), nullable=False),
        sa.Column("langfuse_trace_id", sa.String(32), nullable=True),
        sa.Column("ok", sa.Boolean(), nullable=False),
        _created_at(),
    )
    op.create_index("ix_runs_write_id", "runs", ["write_id"])
    op.create_index("ix_runs_repo_id", "runs", ["repo_id"])
    op.create_index("ix_runs_page_id", "runs", ["page_id"])


def downgrade() -> None:
    for table in ("runs", "claims", "pages", "plans"):
        op.drop_table(table)
