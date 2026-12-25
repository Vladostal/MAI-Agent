"""Track Web image-upload attempts for rolling per-session limits."""

import sqlalchemy as sa
from alembic import op

revision: str = "0015_file_upload_events"
down_revision: str = "0014_drop_external_data"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "file_upload_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["session_id"], ["agent_sessions.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_file_upload_events_session_uploaded_at",
        "file_upload_events",
        ["session_id", "uploaded_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_file_upload_events_session_uploaded_at", table_name="file_upload_events")
    op.drop_table("file_upload_events")
