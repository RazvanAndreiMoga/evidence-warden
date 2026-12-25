"""Spending and visitor limits of the live site (spec: m7-ui-deploy, scope 3).

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "api_spend",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("ask_id", sa.String(32), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("repo", sa.Text(), nullable=False),
        sa.Column("alias", sa.String(16), nullable=False),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("reserved_usd", sa.Float(), nullable=False),
        sa.Column("cost_usd", sa.Float(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("seconds", sa.Float(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("ask_id"),
    )
    op.create_index("ix_api_spend_day", "api_spend", ["day"])
    op.create_table(
        "api_rate",
        sa.Column("scope", sa.String(16), nullable=False),
        sa.Column("visitor", sa.String(32), nullable=False),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("scope", "visitor", "window_start"),
    )
    op.create_index("ix_api_rate_window_start", "api_rate", ["window_start"])
    # Without it, deleting a repository reads the whole table once per symbol.
    op.create_index("ix_symbols_parent_id", "symbols", ["parent_id"])


def downgrade() -> None:
    op.drop_index("ix_symbols_parent_id", "symbols")
    op.drop_table("api_rate")
    op.drop_table("api_spend")
