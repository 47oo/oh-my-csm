"""Invalidate JWT sessions when passwords change."""

import sqlalchemy as sa

from alembic import op

revision = "0005_session_version"
down_revision = "0004_cluster_rbac"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users", sa.Column("session_version", sa.Integer(), nullable=False, server_default="0")
    )


def downgrade() -> None:
    op.drop_column("users", "session_version")
