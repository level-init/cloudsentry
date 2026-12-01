"""Store prediction correction factors by category and workload type.

Revision ID: 0022_learning_correction_factors
Revises: 0021_verification_accuracy
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0022_learning_correction_factors"
down_revision: str | None = "0021_verification_accuracy"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "correction_factors",
        sa.Column("category", sa.String(), primary_key=True),
        sa.Column("workload_type", sa.String(), primary_key=True),
        sa.Column("factor", sa.Float(), nullable=False),
        sa.Column("sample_count", sa.Integer(), nullable=False),
        sa.Column("last_accuracy", sa.Float(), nullable=True),
        sa.Column("last_verification_id", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("correction_factors")
