"""Add tpm_limit and daily_usd_budget to api_keys.

Revision ID: 0002_rate_limits
Revises: 0001_initial
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002_rate_limits"
down_revision: str | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "api_keys",
        sa.Column("tpm_limit", sa.Integer(), nullable=False, server_default="100000"),
    )
    op.add_column(
        "api_keys",
        sa.Column("daily_usd_budget", sa.Float(), nullable=False, server_default="10.0"),
    )


def downgrade() -> None:
    op.drop_column("api_keys", "daily_usd_budget")
    op.drop_column("api_keys", "tpm_limit")
