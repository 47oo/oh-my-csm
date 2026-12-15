"""Port Mapping (DNAT) and Whitelist models."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.base import BigIntPK, TimestampSoftDeleteMixin, utcnow
from app.models.types import CidrType


class PortMapping(TimestampSoftDeleteMixin, Base):
    __tablename__ = "port_mappings"

    group_id: Mapped[int | None] = mapped_column(
        BigIntPK, ForeignKey("ops_groups.id", ondelete="SET NULL"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    env: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="in_use")
    access_policy: Mapped[str] = mapped_column(
        String(32), nullable=False, default="whitelist_only"
    )  # whitelist_only | public_open

    gateway_device_id: Mapped[int | None] = mapped_column(
        BigIntPK, ForeignKey("devices.id", ondelete="SET NULL"), nullable=True, index=True
    )
    gateway_name: Mapped[str | None] = mapped_column(String(128), nullable=True)

    public_ip_id: Mapped[int | None] = mapped_column(
        BigIntPK, ForeignKey("ip_addresses.id", ondelete="SET NULL"), nullable=True, index=True
    )
    public_ip_text: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    protocol: Mapped[str] = mapped_column(
        String(16), nullable=False, default="tcp"
    )  # tcp | udp | tcp_udp
    public_port_start: Mapped[int] = mapped_column(Integer, nullable=False)
    public_port_end: Mapped[int] = mapped_column(Integer, nullable=False)

    private_ip_id: Mapped[int | None] = mapped_column(
        BigIntPK, ForeignKey("ip_addresses.id", ondelete="SET NULL"), nullable=True, index=True
    )
    private_ip_text: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    private_port_start: Mapped[int] = mapped_column(Integer, nullable=False)
    private_port_end: Mapped[int] = mapped_column(Integer, nullable=False)

    private_device_id: Mapped[int | None] = mapped_column(
        BigIntPK, ForeignKey("devices.id", ondelete="SET NULL"), nullable=True, index=True
    )
    private_cluster_id: Mapped[int | None] = mapped_column(
        BigIntPK, ForeignKey("clusters.id", ondelete="SET NULL"), nullable=True, index=True
    )
    service_id: Mapped[int | None] = mapped_column(
        BigIntPK, ForeignKey("services.id", ondelete="SET NULL"), nullable=True, index=True
    )

    owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ticket_no: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    whitelist_entries: Mapped[list[WhitelistEntry]] = relationship(
        "WhitelistEntry",
        back_populates="port_mapping",
        cascade="all, delete-orphan",
    )
    whitelist_group_links: Mapped[list[PortMappingWhitelistGroup]] = relationship(
        "PortMappingWhitelistGroup",
        back_populates="port_mapping",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint(
            "public_port_start >= 1 AND public_port_start <= 65535 "
            "AND public_port_end >= public_port_start AND public_port_end <= 65535",
            name="ck_port_mappings_public_port_range",
        ),
        CheckConstraint(
            "private_port_start >= 1 AND private_port_start <= 65535 "
            "AND private_port_end >= private_port_start AND private_port_end <= 65535",
            name="ck_port_mappings_private_port_range",
        ),
        Index("ix_port_mappings_public_port", "public_port_start", "public_port_end"),
    )


class WhitelistGroup(TimestampSoftDeleteMixin, Base):
    __tablename__ = "whitelist_groups"

    group_id: Mapped[int | None] = mapped_column(
        BigIntPK, ForeignKey("ops_groups.id", ondelete="SET NULL"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    code: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    entries: Mapped[list[WhitelistEntry]] = relationship(
        "WhitelistEntry",
        back_populates="whitelist_group",
        cascade="all, delete-orphan",
    )
    mapping_links: Mapped[list[PortMappingWhitelistGroup]] = relationship(
        "PortMappingWhitelistGroup",
        back_populates="whitelist_group",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        Index(
            "uq_whitelist_groups_scope_name_active",
            func.coalesce(group_id, 0),
            name,
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
            sqlite_where=text("deleted_at IS NULL"),
        ),
    )


class WhitelistEntry(Base):
    __tablename__ = "whitelist_entries"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    port_mapping_id: Mapped[int | None] = mapped_column(
        BigIntPK, ForeignKey("port_mappings.id", ondelete="CASCADE"), nullable=True, index=True
    )
    whitelist_group_id: Mapped[int | None] = mapped_column(
        BigIntPK, ForeignKey("whitelist_groups.id", ondelete="CASCADE"), nullable=True, index=True
    )
    source_cidr: Mapped[str] = mapped_column(CidrType, nullable=False, index=True)
    label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    ticket_no: Mapped[str | None] = mapped_column(String(128), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=utcnow
    )

    port_mapping: Mapped[PortMapping | None] = relationship(
        "PortMapping", back_populates="whitelist_entries"
    )
    whitelist_group: Mapped[WhitelistGroup | None] = relationship(
        "WhitelistGroup", back_populates="entries"
    )

    __table_args__ = (
        CheckConstraint(
            "(port_mapping_id IS NOT NULL AND whitelist_group_id IS NULL) "
            "OR (port_mapping_id IS NULL AND whitelist_group_id IS NOT NULL)",
            name="ck_whitelist_entries_single_owner",
        ),
    )


class PortMappingWhitelistGroup(Base):
    __tablename__ = "port_mapping_whitelist_groups"

    port_mapping_id: Mapped[int] = mapped_column(
        BigIntPK, ForeignKey("port_mappings.id", ondelete="CASCADE"), primary_key=True
    )
    whitelist_group_id: Mapped[int] = mapped_column(
        BigIntPK, ForeignKey("whitelist_groups.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    port_mapping: Mapped[PortMapping] = relationship(
        "PortMapping", back_populates="whitelist_group_links"
    )
    whitelist_group: Mapped[WhitelistGroup] = relationship(
        "WhitelistGroup", back_populates="mapping_links"
    )

    __table_args__ = (Index("ix_pm_wg_whitelist_group_id", "whitelist_group_id"),)
