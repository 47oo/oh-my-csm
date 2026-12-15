"""Pydantic v2 schemas for Port Mappings (DNAT) and Whitelists."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.schemas.assets import RelatedEntityCard, TagBrief
from app.schemas.common import PageResponse
from app.schemas.system import AuditLogOut

RiskFlag = Literal[
    "wildcard_any",
    "empty_whitelist",
    "mapping_expired",
    "mapping_expiring_soon",
    "entry_expired",
    "entry_expiring_soon",
]
RiskFilter = Literal["any_risk"] | RiskFlag
PortMappingProtocol = Literal["tcp", "udp", "tcp_udp"]
PortMappingAccessPolicy = Literal["whitelist_only", "public_open"]


class WhitelistEntryIn(BaseModel):
    source_cidr: str = Field(..., min_length=1, max_length=64)
    label: str | None = Field(default=None, max_length=128)
    is_enabled: bool = True
    ticket_no: str | None = Field(default=None, max_length=128)
    expires_at: datetime | None = None
    description: str | None = Field(default=None, max_length=255)


class WhitelistEntryOut(BaseModel):
    id: int
    source_cidr: str
    display_cidr: str
    label: str | None = None
    is_enabled: bool = True
    ticket_no: str | None = None
    expires_at: datetime | None = None
    is_expired: bool = False
    is_expiring_soon: bool = False
    is_wildcard_any: bool = False
    description: str | None = None
    created_at: datetime
    updated_at: datetime


class EffectiveWhitelistEntryOut(BaseModel):
    id: int
    source_cidr: str
    display_cidr: str
    label: str | None = None
    is_enabled: bool = True
    ticket_no: str | None = None
    expires_at: datetime | None = None
    is_expired: bool = False
    is_expiring_soon: bool = False
    is_wildcard_any: bool = False
    description: str | None = None
    origin_type: Literal["direct", "group"]
    origin_group_id: int | None = None
    origin_group_name: str | None = None


class WhitelistGroupBrief(BaseModel):
    is_restricted: bool = False
    id: int
    name: str
    code: str | None = None
    group_id: int | None = None
    group_name: str | None = None
    is_public: bool = False
    entry_count: int = 0
    active_entry_count: int = 0


class WhitelistGroupCreate(BaseModel):
    group_id: int | None = None
    name: str = Field(..., min_length=1, max_length=128)
    code: str | None = Field(default=None, max_length=64)
    owner: str | None = Field(default=None, max_length=64)
    description: str | None = None
    extra_attrs: dict[str, Any] = Field(default_factory=dict)
    entries: list[WhitelistEntryIn] = Field(default_factory=list)


class WhitelistGroupUpdate(BaseModel):
    group_id: int | None = None
    name: str | None = Field(default=None, min_length=1, max_length=128)
    code: str | None = Field(default=None, max_length=64)
    owner: str | None = Field(default=None, max_length=64)
    description: str | None = None
    extra_attrs: dict[str, Any] | None = None
    entries: list[WhitelistEntryIn] | None = None


class WhitelistGroupOut(BaseModel):
    id: int
    group_id: int | None = None
    group_name: str | None = None
    is_public: bool = False
    name: str
    code: str | None = None
    owner: str | None = None
    description: str | None = None
    extra_attrs: dict[str, Any] = Field(default_factory=dict)
    entry_count: int = 0
    active_entry_count: int = 0
    mapping_count: int = 0
    has_wildcard_any: bool = False
    expired_entry_count: int = 0
    expiring_soon_entry_count: int = 0
    entries: list[WhitelistEntryOut] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class WhitelistGroupPageOut(PageResponse[WhitelistGroupOut]):
    risk_counts: dict[str, int] = Field(default_factory=dict)


class WhitelistGroupDetailOut(WhitelistGroupOut):
    related_mappings: list[RelatedEntityCard] = Field(default_factory=list)
    recent_audits: list[AuditLogOut] = Field(default_factory=list)


class PortMappingCreate(BaseModel):
    group_id: int | None = None
    name: str = Field(..., min_length=1, max_length=128)
    env: str | None = None
    status: str = "in_use"
    access_policy: PortMappingAccessPolicy = "whitelist_only"

    gateway_device_id: int | None = None
    gateway_name: str | None = Field(default=None, max_length=128)

    public_ip_id: int | None = None
    public_ip_text: str | None = Field(default=None, max_length=255)
    protocol: PortMappingProtocol = "tcp"
    public_port_start: int = Field(..., ge=1, le=65535)
    public_port_end: int | None = Field(default=None, ge=1, le=65535)

    private_ip_id: int | None = None
    private_ip_text: str | None = Field(default=None, max_length=255)
    private_port_start: int | None = Field(default=None, ge=1, le=65535)
    private_port_end: int | None = Field(default=None, ge=1, le=65535)

    private_device_id: int | None = None
    private_cluster_id: int | None = None
    service_id: int | None = None

    owner: str | None = Field(default=None, max_length=64)
    ticket_no: str | None = Field(default=None, max_length=128)
    expires_at: datetime | None = None
    description: str | None = None
    extra_attrs: dict[str, Any] = Field(default_factory=dict)
    tag_ids: list[int] | None = None
    whitelist_group_ids: list[int] = Field(default_factory=list)
    whitelist_entries: list[WhitelistEntryIn] = Field(default_factory=list)


class PortMappingUpdate(BaseModel):
    group_id: int | None = None
    name: str | None = Field(default=None, min_length=1, max_length=128)
    env: str | None = None
    status: str | None = None
    access_policy: PortMappingAccessPolicy | None = None

    gateway_device_id: int | None = None
    gateway_name: str | None = Field(default=None, max_length=128)

    public_ip_id: int | None = None
    public_ip_text: str | None = Field(default=None, max_length=255)
    protocol: PortMappingProtocol | None = None
    public_port_start: int | None = Field(default=None, ge=1, le=65535)
    public_port_end: int | None = Field(default=None, ge=1, le=65535)

    private_ip_id: int | None = None
    private_ip_text: str | None = Field(default=None, max_length=255)
    private_port_start: int | None = Field(default=None, ge=1, le=65535)
    private_port_end: int | None = Field(default=None, ge=1, le=65535)

    private_device_id: int | None = None
    private_cluster_id: int | None = None
    service_id: int | None = None

    owner: str | None = Field(default=None, max_length=64)
    ticket_no: str | None = Field(default=None, max_length=128)
    expires_at: datetime | None = None
    description: str | None = None
    extra_attrs: dict[str, Any] | None = None
    tag_ids: list[int] | None = None
    whitelist_group_ids: list[int] | None = None
    whitelist_entries: list[WhitelistEntryIn] | None = None


class PortMappingOut(BaseModel):
    id: int
    group_id: int | None = None
    group_name: str | None = None
    name: str
    env: str | None = None
    status: str
    access_policy: str

    gateway_device_id: int | None = None
    gateway_device_hostname: str | None = None
    gateway_name: str | None = None

    public_ip_id: int | None = None
    public_ip_text: str | None = None
    public_endpoint: str
    protocol: str
    public_port_start: int
    public_port_end: int
    public_port_display: str

    private_ip_id: int | None = None
    private_ip_text: str | None = None
    private_endpoint: str
    private_port_start: int
    private_port_end: int
    private_port_display: str

    private_device_id: int | None = None
    private_device_hostname: str | None = None
    private_cluster_id: int | None = None
    private_cluster_name: str | None = None
    service_id: int | None = None
    service_name: str | None = None

    owner: str | None = None
    ticket_no: str | None = None
    expires_at: datetime | None = None
    is_expired: bool = False
    is_expiring_soon: bool = False
    description: str | None = None
    extra_attrs: dict[str, Any] = Field(default_factory=dict)
    tags: list[TagBrief] = Field(default_factory=list)

    whitelist_groups: list[WhitelistGroupBrief] = Field(default_factory=list)
    whitelist_entries: list[WhitelistEntryOut] = Field(default_factory=list)
    direct_whitelist_count: int = 0
    effective_whitelist_count: int = 0
    risk_flags: list[RiskFlag] = Field(default_factory=list)
    matched_whitelist_cidrs: list[str] = Field(default_factory=list)

    created_at: datetime
    updated_at: datetime


class PortMappingDetailOut(PortMappingOut):
    effective_whitelist: list[EffectiveWhitelistEntryOut] = Field(default_factory=list)
    related_cards: list[RelatedEntityCard] = Field(default_factory=list)
    recent_audits: list[AuditLogOut] = Field(default_factory=list)


class PortMappingPageOut(PageResponse[PortMappingOut]):
    risk_counts: dict[str, int] = Field(default_factory=dict)
