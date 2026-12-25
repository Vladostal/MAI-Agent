"""Store approved semantic answers and cache-only chat transcript entries."""

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

revision = "0016_semantic_cache"
down_revision = "0015_file_upload_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "verified_semantic_answers",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=False),
        sa.Column("campaign_year", sa.Integer(), nullable=False),
        sa.Column("embedding", Vector(1024), nullable=False),
        sa.Column("embedding_model", sa.String(255), nullable=False),
        sa.Column("verified_by", sa.String(255), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("is_test", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_verified_semantic_answers_year", "verified_semantic_answers", ["campaign_year"])
    op.create_table(
        "cached_chat_messages",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], ["agent_sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_cached_chat_messages_session_id", "cached_chat_messages", ["session_id", "id"])


def downgrade() -> None:
    op.drop_index("ix_cached_chat_messages_session_id", table_name="cached_chat_messages")
    op.drop_table("cached_chat_messages")
    op.drop_index("ix_verified_semantic_answers_year", table_name="verified_semantic_answers")
    op.drop_table("verified_semantic_answers")
