"""Verification columns on claims; runs.write_id becomes runs.job_id (spec: m3-verify).

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-21
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("claims", sa.Column("verify_id", sa.String(32), nullable=True))
    op.add_column("claims", sa.Column("verifier_alias", sa.String(16), nullable=True))
    op.add_column("claims", sa.Column("verifier_effort", sa.String(8), nullable=True))
    op.add_column("claims", sa.Column("verifier_prompt_version", sa.String(64), nullable=True))
    op.create_index("ix_claims_verify_id", "claims", ["verify_id"])
    op.alter_column("runs", "write_id", new_column_name="job_id")
    op.execute("ALTER INDEX ix_runs_write_id RENAME TO ix_runs_job_id")


def downgrade() -> None:
    op.execute("ALTER INDEX ix_runs_job_id RENAME TO ix_runs_write_id")
    op.alter_column("runs", "job_id", new_column_name="write_id")
    op.drop_index("ix_claims_verify_id", table_name="claims")
    for column in ("verifier_prompt_version", "verifier_effort", "verifier_alias", "verify_id"):
        op.drop_column("claims", column)
