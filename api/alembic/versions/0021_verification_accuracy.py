"""Store savings accuracy and normalization factor on verification results.

Revision ID: 0021_verification_accuracy
Revises: 0020_verification_observation
Create Date: 2026-11-24
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0021_verification_accuracy"
down_revision: str | None = "0020_verification_observation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "verification_results",
        sa.Column("accuracy", sa.Float(), nullable=True),
    )
    op.add_column(
        "verification_results",
        sa.Column("normalization_factor", sa.Float(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("verification_results", "normalization_factor")
    op.drop_column("verification_results", "accuracy")
