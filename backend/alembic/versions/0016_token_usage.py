"""Persist token counters and in-flight reservations in the service database."""

import sqlalchemy as sa
from alembic import op

revision = "0016_token_usage"
down_revision = "0014_drop_external_data"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "token_usage",
        sa.Column("scope", sa.String(8), nullable=False),
        sa.Column("subject", sa.String(64), nullable=False),
        sa.Column("period", sa.Date(), nullable=False),
        sa.Column("tokens", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("scope", "subject", "period"),
        sa.CheckConstraint("tokens >= 0", name="ck_token_usage_nonnegative"),
    )


def downgrade() -> None:
    op.drop_table("token_usage")
