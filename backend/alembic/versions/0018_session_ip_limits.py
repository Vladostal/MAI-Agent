"""Track creator IP for a rolling session creation limit.

Revision ID: 0018_session_ip_limits
Revises: 0014_drop_external_data
"""

import sqlalchemy as sa
from alembic import op

revision = "0018_session_ip_limits"
down_revision = "0014_drop_external_data"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_sessions", sa.Column("created_by_ip", sa.String(45), nullable=True))
    op.create_index("ix_agent_sessions_created_by_ip", "agent_sessions", ["created_by_ip"])


def downgrade() -> None:
    op.drop_index("ix_agent_sessions_created_by_ip", table_name="agent_sessions")
    op.drop_column("agent_sessions", "created_by_ip")
