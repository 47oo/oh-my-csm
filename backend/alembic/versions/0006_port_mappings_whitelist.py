"""Add port_mappings, whitelist_groups, whitelist_entries, and port_mapping_whitelist_groups tables.

Revision ID: 0006_port_mappings_whitelist
Revises: 0005_session_version
Create Date: 2026-12-15 10:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0006_port_mappings_whitelist"
down_revision: str | None = "0005_session_version"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    pk_type = sa.BigInteger() if is_pg else sa.Integer()
    json_type = postgresql.JSONB(astext_type=sa.Text()) if is_pg else sa.JSON()
    cidr_type = postgresql.CIDR() if is_pg else sa.String(length=64)

    op.create_table(
        "port_mappings",
        sa.Column("id", pk_type, autoincrement=True, nullable=False),
        sa.Column("group_id", sa.BigInteger(), nullable=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("env", sa.String(length=32), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="in_use"),
        sa.Column(
            "access_policy", sa.String(length=32), nullable=False, server_default="whitelist_only"
        ),
        sa.Column("gateway_device_id", sa.BigInteger(), nullable=True),
        sa.Column("gateway_name", sa.String(length=128), nullable=True),
        sa.Column("public_ip_id", sa.BigInteger(), nullable=True),
        sa.Column("public_ip_text", sa.String(length=255), nullable=True),
        sa.Column("protocol", sa.String(length=16), nullable=False, server_default="tcp"),
        sa.Column("public_port_start", sa.Integer(), nullable=False),
        sa.Column("public_port_end", sa.Integer(), nullable=False),
        sa.Column("private_ip_id", sa.BigInteger(), nullable=True),
        sa.Column("private_ip_text", sa.String(length=255), nullable=True),
        sa.Column("private_port_start", sa.Integer(), nullable=False),
        sa.Column("private_port_end", sa.Integer(), nullable=False),
        sa.Column("private_device_id", sa.BigInteger(), nullable=True),
        sa.Column("private_cluster_id", sa.BigInteger(), nullable=True),
        sa.Column("service_id", sa.BigInteger(), nullable=True),
        sa.Column("owner", sa.String(length=64), nullable=True),
        sa.Column("ticket_no", sa.String(length=128), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("extra_attrs", json_type, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.CheckConstraint(
            "public_port_start >= 1 AND public_port_start <= 65535 "
            "AND public_port_end >= public_port_start AND public_port_end <= 65535",
            name="ck_port_mappings_public_port_range",
        ),
        sa.CheckConstraint(
            "private_port_start >= 1 AND private_port_start <= 65535 "
            "AND private_port_end >= private_port_start AND private_port_end <= 65535",
            name="ck_port_mappings_private_port_range",
        ),
        sa.ForeignKeyConstraint(["group_id"], ["ops_groups.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["gateway_device_id"], ["devices.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["public_ip_id"], ["ip_addresses.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["private_ip_id"], ["ip_addresses.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["private_device_id"], ["devices.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["private_cluster_id"], ["clusters.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["service_id"], ["services.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["updated_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id", name="pk_port_mappings"),
    )
    op.create_index("ix_port_mappings_group_id", "port_mappings", ["group_id"])
    op.create_index("ix_port_mappings_name", "port_mappings", ["name"])
    op.create_index("ix_port_mappings_env", "port_mappings", ["env"])
    op.create_index("ix_port_mappings_gateway_device_id", "port_mappings", ["gateway_device_id"])
    op.create_index("ix_port_mappings_public_ip_id", "port_mappings", ["public_ip_id"])
    op.create_index("ix_port_mappings_public_ip_text", "port_mappings", ["public_ip_text"])
    op.create_index("ix_port_mappings_private_ip_id", "port_mappings", ["private_ip_id"])
    op.create_index("ix_port_mappings_private_ip_text", "port_mappings", ["private_ip_text"])
    op.create_index("ix_port_mappings_private_device_id", "port_mappings", ["private_device_id"])
    op.create_index("ix_port_mappings_private_cluster_id", "port_mappings", ["private_cluster_id"])
    op.create_index("ix_port_mappings_service_id", "port_mappings", ["service_id"])
    op.create_index("ix_port_mappings_ticket_no", "port_mappings", ["ticket_no"])
    op.create_index("ix_port_mappings_expires_at", "port_mappings", ["expires_at"])
    op.create_index("ix_port_mappings_deleted_at", "port_mappings", ["deleted_at"])
    op.create_index(
        "ix_port_mappings_public_port",
        "port_mappings",
        ["public_port_start", "public_port_end"],
    )

    op.create_table(
        "whitelist_groups",
        sa.Column("id", pk_type, autoincrement=True, nullable=False),
        sa.Column("group_id", sa.BigInteger(), nullable=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("code", sa.String(length=64), nullable=True),
        sa.Column("owner", sa.String(length=64), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("extra_attrs", json_type, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("updated_by", sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(["group_id"], ["ops_groups.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["updated_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id", name="pk_whitelist_groups"),
    )
    op.create_index("ix_whitelist_groups_group_id", "whitelist_groups", ["group_id"])
    op.create_index("ix_whitelist_groups_name", "whitelist_groups", ["name"])
    op.create_index("ix_whitelist_groups_code", "whitelist_groups", ["code"])
    op.create_index("ix_whitelist_groups_deleted_at", "whitelist_groups", ["deleted_at"])
    if is_pg:
        op.execute(
            "CREATE UNIQUE INDEX uq_whitelist_groups_scope_name_active "
            "ON whitelist_groups (COALESCE(group_id, 0), name) WHERE deleted_at IS NULL"
        )

    op.create_table(
        "whitelist_entries",
        sa.Column("id", pk_type, autoincrement=True, nullable=False),
        sa.Column("port_mapping_id", sa.BigInteger(), nullable=True),
        sa.Column("whitelist_group_id", sa.BigInteger(), nullable=True),
        sa.Column("source_cidr", cidr_type, nullable=False),
        sa.Column("label", sa.String(length=128), nullable=True),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("ticket_no", sa.String(length=128), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("description", sa.String(length=255), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "(port_mapping_id IS NOT NULL AND whitelist_group_id IS NULL) "
            "OR (port_mapping_id IS NULL AND whitelist_group_id IS NOT NULL)",
            name="ck_whitelist_entries_single_owner",
        ),
        sa.ForeignKeyConstraint(["port_mapping_id"], ["port_mappings.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["whitelist_group_id"], ["whitelist_groups.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_whitelist_entries"),
    )
    op.create_index("ix_whitelist_entries_port_mapping_id", "whitelist_entries", ["port_mapping_id"])
    op.create_index(
        "ix_whitelist_entries_whitelist_group_id", "whitelist_entries", ["whitelist_group_id"]
    )
    op.create_index("ix_whitelist_entries_source_cidr", "whitelist_entries", ["source_cidr"])
    op.create_index("ix_whitelist_entries_expires_at", "whitelist_entries", ["expires_at"])

    op.create_table(
        "port_mapping_whitelist_groups",
        sa.Column("port_mapping_id", sa.BigInteger(), nullable=False),
        sa.Column("whitelist_group_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["port_mapping_id"], ["port_mappings.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["whitelist_group_id"], ["whitelist_groups.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint(
            "port_mapping_id", "whitelist_group_id", name="pk_port_mapping_whitelist_groups"
        ),
    )
    op.create_index(
        "ix_pm_wg_whitelist_group_id",
        "port_mapping_whitelist_groups",
        ["whitelist_group_id"],
    )


def downgrade() -> None:
    op.drop_table("port_mapping_whitelist_groups")
    op.drop_table("whitelist_entries")
    op.drop_table("whitelist_groups")
    op.drop_table("port_mappings")
