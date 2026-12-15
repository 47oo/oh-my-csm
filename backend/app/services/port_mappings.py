"""Domain services for Port Mappings (DNAT) and Whitelist governance."""

from __future__ import annotations

import hashlib
import ipaddress
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import Select, false, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import AuthContext
from app.models.assets import IPAddress
from app.models.audit import AuditLog
from app.models.port_mappings import (
    PortMapping,
    PortMappingWhitelistGroup,
    WhitelistEntry,
    WhitelistGroup,
)
from app.models.system import OpsGroup
from app.schemas.assets import RelatedEntityCard
from app.schemas.port_mappings import (
    EffectiveWhitelistEntryOut,
    RiskFlag,
    WhitelistEntryIn,
    WhitelistEntryOut,
)
from app.services.scope import (
    ResolvedScope,
    apply_audit_scope_filter,
    apply_scope_filter,
    is_card_restricted,
    resolve_scope,
)

EXPIRING_SOON_DAYS = 30
VALID_PROTOCOLS = {"tcp", "udp", "tcp_udp"}
VALID_ACCESS_POLICIES = {"whitelist_only", "public_open"}

_PORT_RANGE_RE = re.compile(r"^\s*(\d{1,5})(?:\s*[-~:]\s*(\d{1,5}))?\s*$")

RISK_FLAG_LABELS: dict[RiskFlag, str] = {
    "wildcard_any": "白名单含 0.0.0.0/0 或 ::/0 全放行",
    "empty_whitelist": "仅白名单策略但无有效放行条目",
    "mapping_expired": "临时映射已过期",
    "mapping_expiring_soon": "临时映射即将到期",
    "entry_expired": "存在已过期白名单条目",
    "entry_expiring_soon": "存在即将到期白名单条目",
}


@dataclass(frozen=True)
class PortRange:
    """Value object representing an inclusive TCP/UDP port range [start, end]."""

    start: int
    end: int

    def __post_init__(self) -> None:
        if not (1 <= self.start <= 65535 and 1 <= self.end <= 65535) or self.start > self.end:
            raise HTTPException(
                status_code=422,
                detail=f"端口段范围非法（起止须在 1-65535 且起始<=结束）: {self.start}-{self.end}",
            )

    @classmethod
    def from_bounds(cls, start: int, end: int | None) -> PortRange:
        return cls(start, start if end is None else end)

    @classmethod
    def private_target(cls, start: int | None, end: int | None) -> PortRange | None:
        if start is not None:
            return cls.from_bounds(start, end)
        if end is not None:
            raise HTTPException(
                status_code=422, detail="指定私网结束端口时必须同时指定私网起始端口"
            )
        return None

    @property
    def span(self) -> int:
        return self.end - self.start

    def format(self) -> str:
        return str(self.start) if self.start == self.end else f"{self.start}-{self.end}"

    def overlaps(self, other: PortRange) -> bool:
        return self.start <= other.end and other.start <= self.end


def ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_endpoint_addr(raw: str | None) -> str | None:
    """Normalize IP/host text for consistent storage and conflict comparison."""
    if raw is None:
        return None
    text_val = raw.strip()
    if not text_val:
        return None
    try:
        if "/" in text_val:
            iface = ipaddress.ip_interface(text_val)
            if (iface.version == 4 and iface.network.prefixlen == 32) or (
                iface.version == 6 and iface.network.prefixlen == 128
            ):
                return str(iface.ip)
            return str(iface.network)
        return str(ipaddress.ip_address(text_val))
    except ValueError:
        return text_val.lower()


def normalize_source_cidr(raw: str) -> str:
    """Validate and canonicalize an IPv4/IPv6 single IP or CIDR into canonical CIDR string."""
    val = (raw or "").strip()
    if not val:
        raise HTTPException(
            status_code=422,
            detail="白名单源地址不能为空",
        )
    try:
        net = ipaddress.ip_network(val, strict=False)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"非法白名单 IP/CIDR: {val}",
        ) from exc
    return str(net)


def format_display_cidr(cidr: str) -> str:
    """Display /32 IPv4 and /128 IPv6 cleanly as plain IP while keeping subnets with prefix."""
    try:
        net = ipaddress.ip_network(str(cidr), strict=False)
        if (net.version == 4 and net.prefixlen == 32) or (
            net.version == 6 and net.prefixlen == 128
        ):
            return str(net.network_address)
        return str(net)
    except ValueError:
        return str(cidr)


def is_wildcard_cidr(cidr: str) -> bool:
    try:
        net = ipaddress.ip_network(str(cidr), strict=False)
        return net.prefixlen == 0
    except ValueError:
        return False


def parse_port_spec(spec: str | int | None) -> PortRange | None:
    """Parse '443' or '10000-10010' into PortRange; raises 422 on invalid port."""
    if spec is None:
        return None
    if isinstance(spec, int):
        return PortRange(spec, spec)
    s = str(spec).strip()
    if not s:
        return None
    m = _PORT_RANGE_RE.match(s)
    if not m:
        raise HTTPException(
            status_code=422,
            detail=f"非法端口或端口段格式（支持单端口如 443 或端口段如 10000-10010）: {s}",
        )
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) is not None else start
    return PortRange(start, end)


def format_port_range(start: int, end: int) -> str:
    return PortRange(start, end).format()


def validate_port_pair(
    pub: PortRange,
    priv: PortRange | None,
) -> tuple[PortRange, PortRange]:
    """Omitted private ports mirror the entire public range."""
    priv = priv or pub
    if pub.span != priv.span:
        raise HTTPException(
            status_code=422,
            detail=(
                f"公网端口段 ({pub.format()}) 与私网端口段 ({priv.format()}) "
                "长度不一致，仅支持单端口或等长端口段映射"
            ),
        )
    return pub, priv


def normalize_protocol(raw: str | None) -> str:
    val = (raw or "tcp").strip().lower()
    if val in {"tcp/udp", "tcp+udp", "both", "all"}:
        val = "tcp_udp"
    if val not in VALID_PROTOCOLS:
        raise HTTPException(
            status_code=422,
            detail=f"不支持的协议类型: {raw}（仅支持 tcp / udp / tcp_udp）",
        )
    return val


def normalize_access_policy(raw: str | None) -> str:
    val = (raw or "whitelist_only").strip().lower()
    if val not in VALID_ACCESS_POLICIES:
        raise HTTPException(
            status_code=422,
            detail=f"不支持的访问策略: {raw}（仅支持 whitelist_only / public_open）",
        )
    return val


def protocols_overlap(a: str, b: str) -> bool:
    return a == "tcp_udp" or b == "tcp_udp" or a == b


def format_endpoint(addr: str | None, start: int, end: int) -> str:
    host = addr or "-"
    port_str = format_port_range(start, end)
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port_str}"
    return f"{host}:{port_str}"


def parse_query_network(query: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    val = (query or "").strip()
    if not val:
        return None
    try:
        return ipaddress.ip_network(val, strict=False)
    except ValueError:
        return None


def cidr_matches_query(
    entry_cidr: str,
    query_net: ipaddress.IPv4Network | ipaddress.IPv6Network,
) -> bool:
    try:
        entry_net = ipaddress.ip_network(str(entry_cidr), strict=False)
    except ValueError:
        return False
    return entry_net.version == query_net.version and query_net.overlaps(entry_net)


async def resolve_effective_public_addr(
    db: AsyncSession,
    public_ip_id: int | None,
    public_ip_text: str | None,
) -> str:
    if public_ip_id is not None:
        ip_obj = await db.scalar(
            select(IPAddress).where(IPAddress.id == public_ip_id, IPAddress.deleted_at.is_(None))
        )
        if not ip_obj:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"关联的公网 IP 不存在: {public_ip_id}",
            )
        addr = normalize_endpoint_addr(str(ip_obj.ip_address))
        if addr:
            return addr
    addr = normalize_endpoint_addr(public_ip_text)
    if not addr:
        raise HTTPException(
            status_code=422,
            detail="必须指定公网 IP 台账或填写公网 IP/域名地址",
        )
    return addr


async def _lock_public_addr(db: AsyncSession, effective_addr: str) -> None:
    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        digest = hashlib.sha256(f"port_mapping:{effective_addr}".encode()).digest()
        lock_key = int.from_bytes(digest[:8], "big", signed=True)
        await db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": lock_key})


async def find_port_mapping_conflict(
    db: AsyncSession,
    *,
    effective_public_addr: str,
    protocol: str,
    public_range: PortRange,
    exclude_id: int | None = None,
) -> PortMapping | None:
    stmt = (
        select(PortMapping, IPAddress.ip_address)
        .outerjoin(
            IPAddress,
            (IPAddress.id == PortMapping.public_ip_id) & IPAddress.deleted_at.is_(None),
        )
        .where(
            PortMapping.deleted_at.is_(None),
            PortMapping.public_port_start <= public_range.end,
            PortMapping.public_port_end >= public_range.start,
        )
    )
    if exclude_id is not None:
        stmt = stmt.where(PortMapping.id != exclude_id)

    rows = (await db.execute(stmt)).all()
    for pm, linked_ip in rows:
        row_addr = normalize_endpoint_addr(str(linked_ip) if linked_ip else pm.public_ip_text)
        if row_addr != effective_public_addr:
            continue
        row_range = PortRange(pm.public_port_start, pm.public_port_end)
        if protocols_overlap(pm.protocol, protocol) and row_range.overlaps(public_range):
            return pm
    return None


async def ensure_port_mapping_no_conflict(
    db: AsyncSession,
    *,
    public_ip_id: int | None,
    public_ip_text: str | None,
    protocol: str,
    public_range: PortRange,
    exclude_id: int | None = None,
) -> str:
    effective_addr = await resolve_effective_public_addr(db, public_ip_id, public_ip_text)
    await _lock_public_addr(db, effective_addr)
    conflict = await find_port_mapping_conflict(
        db,
        effective_public_addr=effective_addr,
        protocol=protocol,
        public_range=public_range,
        exclude_id=exclude_id,
    )
    if conflict is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"公网端口冲突: {effective_addr} ({protocol.upper()}) "
                f"{public_range.format()} 与现有映射重叠"
            ),
        )
    return effective_addr


async def ensure_whitelist_group_name_unique(
    db: AsyncSession,
    group_id: int | None,
    name: str,
    exclude_id: int | None = None,
) -> None:
    stmt = select(WhitelistGroup.id).where(
        WhitelistGroup.deleted_at.is_(None),
        WhitelistGroup.name == name,
    )
    if group_id is None:
        stmt = stmt.where(WhitelistGroup.group_id.is_(None))
    else:
        stmt = stmt.where(WhitelistGroup.group_id == group_id)
    if exclude_id is not None:
        stmt = stmt.where(WhitelistGroup.id != exclude_id)
    existing = await db.scalar(stmt)
    if existing is not None:
        scope_label = "公共白名单组" if group_id is None else "当前分组"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{scope_label}下已存在同名白名单地址组: {name}",
        )


def validate_whitelist_entries(entries: list[WhitelistEntryIn]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    seen_cidrs: set[str] = set()
    for item in entries:
        cidr = normalize_source_cidr(item.source_cidr)
        if cidr in seen_cidrs:
            raise HTTPException(
                status_code=422,
                detail=f"白名单列表中存在重复源地址: {format_display_cidr(cidr)}",
            )
        seen_cidrs.add(cidr)
        normalized.append(
            {
                "source_cidr": cidr,
                "label": item.label.strip() if item.label and item.label.strip() else None,
                "is_enabled": bool(item.is_enabled),
                "ticket_no": item.ticket_no.strip()
                if item.ticket_no and item.ticket_no.strip()
                else None,
                "expires_at": ensure_utc(item.expires_at),
                "description": item.description.strip()
                if item.description and item.description.strip()
                else None,
            }
        )
    return normalized


# ---------------- Whitelist Group RBAC helpers ----------------


def can_read_whitelist_group(
    auth: AuthContext,
    wg_group_id: int | None,
    permission: str = "asset:read",
) -> bool:
    if auth.has_global_permission(permission):
        return True
    if wg_group_id is None:
        return auth.has_any_permission(permission)
    return wg_group_id in auth.group_ids_with_perm(permission)


def can_manage_whitelist_group(
    auth: AuthContext,
    wg_group_id: int | None,
    permission: str = "asset:write",
) -> bool:
    if wg_group_id is None:
        return auth.has_global_permission("system:manage")
    if auth.has_global_permission(permission):
        return True
    return wg_group_id in auth.group_ids_with_perm(permission)


def apply_whitelist_group_read_filter(
    stmt: Select[Any],
    auth: AuthContext,
    permission: str = "asset:read",
) -> Select[Any]:
    if auth.has_global_permission(permission):
        return stmt
    conds: list[Any] = []
    if can_read_whitelist_group(auth, None, permission):
        conds.append(WhitelistGroup.group_id.is_(None))
    gids = auth.group_ids_with_perm(permission)
    if gids:
        conds.append(WhitelistGroup.group_id.in_(gids))
    if not conds:
        return stmt.where(false())
    return stmt.where(or_(*conds))


def require_whitelist_group_write_permission(
    auth: AuthContext,
    wg_group_id: int | None,
    permission: str = "asset:write",
) -> None:
    if not can_manage_whitelist_group(auth, wg_group_id, permission):
        if wg_group_id is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="公共白名单地址组仅允许超级管理员或具备 system:manage 权限的管理员维护",
            )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"缺少该运维分组白名单地址组的操作权限: {permission}",
        )


# ---------------- Shared Whitelist Context Loader & Risk Evaluation ----------------


WhitelistContext = tuple[
    dict[int, list[WhitelistEntry]],
    dict[int, list[tuple[WhitelistGroup, list[WhitelistEntry]]]],
]


async def load_mapping_whitelist_context(
    db: AsyncSession,
    mapping_ids: list[int],
    auth: AuthContext,
) -> WhitelistContext:
    """Batch-load direct whitelist entries and active linked whitelist groups with their entries."""
    if not mapping_ids:
        return {}, {}

    direct_rows = list(
        (
            await db.execute(
                select(WhitelistEntry)
                .where(WhitelistEntry.port_mapping_id.in_(mapping_ids))
                .order_by(WhitelistEntry.id.asc())
            )
        )
        .scalars()
        .all()
    )
    direct_by_pm: dict[int, list[WhitelistEntry]] = {}
    for e in direct_rows:
        if e.port_mapping_id is not None:
            direct_by_pm.setdefault(e.port_mapping_id, []).append(e)

    link_rows = (
        await db.execute(
            select(PortMappingWhitelistGroup.port_mapping_id, WhitelistGroup)
            .join(WhitelistGroup, WhitelistGroup.id == PortMappingWhitelistGroup.whitelist_group_id)
            .where(
                PortMappingWhitelistGroup.port_mapping_id.in_(mapping_ids),
                WhitelistGroup.deleted_at.is_(None),
            )
            .order_by(WhitelistGroup.id.asc())
        )
    ).all()
    # Keep opaque link IDs for round-trip editing, never fetch restricted entries.
    wg_ids = {wg.id for _, wg in link_rows if can_read_whitelist_group(auth, wg.group_id)}
    grp_entries_by_wg: dict[int, list[WhitelistEntry]] = {}
    if wg_ids:
        grp_entry_rows = list(
            (
                await db.execute(
                    select(WhitelistEntry)
                    .where(WhitelistEntry.whitelist_group_id.in_(wg_ids))
                    .order_by(WhitelistEntry.id.asc())
                )
            )
            .scalars()
            .all()
        )
        for e in grp_entry_rows:
            if e.whitelist_group_id is not None:
                grp_entries_by_wg.setdefault(e.whitelist_group_id, []).append(e)

    groups_by_pm: dict[int, list[tuple[WhitelistGroup, list[WhitelistEntry]]]] = {}
    for pm_id, wg in link_rows:
        groups_by_pm.setdefault(pm_id, []).append((wg, grp_entries_by_wg.get(wg.id, [])))

    return direct_by_pm, groups_by_pm


async def recent_mapping_audits(
    db: AsyncSession,
    auth: AuthContext,
    target_type: str,
    target_id: int,
) -> list[AuditLog]:
    scope = await resolve_scope(db, auth, "audit:read")
    stmt = select(AuditLog).filter_by(target_type=target_type, target_id=target_id)
    stmt = apply_audit_scope_filter(stmt, auth, scope)
    return list(
        await db.scalars(stmt.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(20))
    )


def entry_audit_dict(entry: WhitelistEntry) -> dict[str, Any]:
    exp = ensure_utc(entry.expires_at)
    return {
        "source_cidr": str(entry.source_cidr),
        "label": entry.label,
        "is_enabled": bool(entry.is_enabled),
        "ticket_no": entry.ticket_no,
        "expires_at": exp.isoformat() if exp else None,
        "description": entry.description,
    }


def serialize_whitelist_entry(entry: WhitelistEntry, now: datetime) -> WhitelistEntryOut:
    exp = ensure_utc(entry.expires_at)
    is_expired = exp is not None and exp <= now
    is_expiring_soon = exp is not None and now < exp <= now + timedelta(days=EXPIRING_SOON_DAYS)
    cidr_str = str(entry.source_cidr)
    return WhitelistEntryOut(
        id=entry.id,
        source_cidr=cidr_str,
        display_cidr=format_display_cidr(cidr_str),
        label=entry.label,
        is_enabled=entry.is_enabled,
        ticket_no=entry.ticket_no,
        expires_at=exp,
        is_expired=is_expired,
        is_expiring_soon=is_expiring_soon,
        is_wildcard_any=is_wildcard_cidr(cidr_str),
        description=entry.description,
        created_at=entry.created_at,
        updated_at=entry.updated_at,
    )


@dataclass
class MappingRiskResult:
    effective_entries: list[EffectiveWhitelistEntryOut] = field(default_factory=list)
    active_effective_count: int = 0
    is_mapping_expired: bool = False
    is_mapping_expiring_soon: bool = False
    risk_flags: list[RiskFlag] = field(default_factory=list)

    @property
    def risk_summary(self) -> str:
        return "；".join(RISK_FLAG_LABELS.get(f, f) for f in self.risk_flags)


def evaluate_mapping_risks(
    mapping: PortMapping,
    direct_entries: list[WhitelistEntry],
    linked_groups: list[tuple[WhitelistGroup, list[WhitelistEntry]]],
    now: datetime | None = None,
    *,
    auth: AuthContext,
) -> MappingRiskResult:
    now_ts = now or datetime.now(timezone.utc)
    soon_cutoff = now_ts + timedelta(days=EXPIRING_SOON_DAYS)

    effective: list[EffectiveWhitelistEntryOut] = []
    active_count = 0
    has_wildcard_any = False
    has_expired_entry = False
    has_expiring_entry = False

    def _collect(
        entry: WhitelistEntry,
        origin_type: str,
        *,
        origin_group_id: int | None = None,
        origin_group_name: str | None = None,
    ) -> None:
        nonlocal active_count, has_wildcard_any, has_expired_entry, has_expiring_entry
        exp = ensure_utc(entry.expires_at)
        is_exp = exp is not None and exp <= now_ts
        is_soon = exp is not None and now_ts < exp <= soon_cutoff
        cidr_str = str(entry.source_cidr)
        wildcard = is_wildcard_cidr(cidr_str)

        effective.append(
            EffectiveWhitelistEntryOut(
                id=entry.id,
                source_cidr=cidr_str,
                display_cidr=format_display_cidr(cidr_str),
                label=entry.label,
                is_enabled=entry.is_enabled,
                ticket_no=entry.ticket_no,
                expires_at=exp,
                is_expired=is_exp,
                is_expiring_soon=is_soon,
                is_wildcard_any=wildcard,
                description=entry.description,
                origin_type="direct" if origin_type == "direct" else "group",
                origin_group_id=origin_group_id,
                origin_group_name=origin_group_name,
            )
        )
        if entry.is_enabled:
            if is_exp:
                has_expired_entry = True
            else:
                active_count += 1
                if wildcard:
                    has_wildcard_any = True
                if is_soon:
                    has_expiring_entry = True

    for e in direct_entries:
        _collect(e, "direct")
    has_restricted_groups = False
    for wg, grp_entries in linked_groups:
        if wg.deleted_at is not None:
            continue
        if not can_read_whitelist_group(auth, wg.group_id):
            has_restricted_groups = True
            continue
        for e in grp_entries:
            _collect(e, "group", origin_group_id=wg.id, origin_group_name=wg.name)

    m_exp = ensure_utc(mapping.expires_at)
    is_m_expired = m_exp is not None and m_exp <= now_ts
    is_m_soon = m_exp is not None and now_ts < m_exp <= soon_cutoff

    flags: list[RiskFlag] = []
    if mapping.status != "disabled":
        if has_wildcard_any:
            flags.append("wildcard_any")
        if (
            mapping.access_policy == "whitelist_only"
            and active_count == 0
            and not has_restricted_groups
        ):
            flags.append("empty_whitelist")
        if is_m_expired:
            flags.append("mapping_expired")
        elif is_m_soon:
            flags.append("mapping_expiring_soon")
        if has_expired_entry:
            flags.append("entry_expired")
        if has_expiring_entry:
            flags.append("entry_expiring_soon")

    return MappingRiskResult(
        effective_entries=effective,
        active_effective_count=active_count,
        is_mapping_expired=is_m_expired,
        is_mapping_expiring_soon=is_m_soon,
        risk_flags=flags,
    )


def evaluate_whitelist_group_risks(
    entries: list[WhitelistEntry],
    now: datetime | None = None,
) -> list[RiskFlag]:
    now_ts = now or datetime.now(timezone.utc)
    soon_cutoff = now_ts + timedelta(days=EXPIRING_SOON_DAYS)
    has_wildcard = False
    has_expired = False
    has_soon = False
    for e in entries:
        if not e.is_enabled:
            continue
        exp = ensure_utc(e.expires_at)
        if exp is not None and exp <= now_ts:
            has_expired = True
        else:
            if is_wildcard_cidr(str(e.source_cidr)):
                has_wildcard = True
            if exp is not None and now_ts < exp <= soon_cutoff:
                has_soon = True
    flags: list[RiskFlag] = []
    if has_wildcard:
        flags.append("wildcard_any")
    if has_expired:
        flags.append("entry_expired")
    if has_soon:
        flags.append("entry_expiring_soon")
    return flags


def risk_counts(flags_by_entity: Iterable[list[RiskFlag]]) -> dict[str, int]:
    counts = dict.fromkeys(["any_risk", *RISK_FLAG_LABELS], 0)
    for flags in flags_by_entity:
        if flags:
            counts["any_risk"] += 1
            for flag in flags:
                counts[flag] += 1
    return counts


async def standalone_group_risks(
    db: AsyncSession, auth: AuthContext, scope: ResolvedScope, now: datetime
) -> list[tuple[WhitelistGroup, list[RiskFlag]]]:
    """Only visible active mappings can account for a group's risk in this user's totals."""
    active = apply_scope_filter(
        select(PortMapping.id).where(
            PortMapping.deleted_at.is_(None), PortMapping.status != "disabled"
        ),
        PortMapping,
        "port_mapping",
        scope,
    )
    attached = select(PortMappingWhitelistGroup.whitelist_group_id).where(
        PortMappingWhitelistGroup.port_mapping_id.in_(active)
    )
    stmt = apply_whitelist_group_read_filter(
        select(WhitelistGroup, WhitelistEntry)
        .join(WhitelistEntry, WhitelistEntry.whitelist_group_id == WhitelistGroup.id)
        .where(WhitelistGroup.deleted_at.is_(None), WhitelistGroup.id.not_in(attached))
        .order_by(WhitelistGroup.id.desc()),
        auth,
    )
    entries: dict[WhitelistGroup, list[WhitelistEntry]] = {}
    for group, entry in await db.execute(stmt):
        entries.setdefault(group, []).append(entry)
    return [
        (group, flags)
        for group, rows in entries.items()
        if (flags := evaluate_whitelist_group_risks(rows, now))
    ]


async def build_related_port_mapping_cards(
    db: AsyncSession,
    scope: ResolvedScope,
    *,
    cluster_id: int | None = None,
    device_id: int | None = None,
    device_ids: list[int] | None = None,
    ip_ids: list[int] | None = None,
    service_id: int | None = None,
    service_ids: list[int] | None = None,
) -> list[RelatedEntityCard]:
    """Build related PortMapping cards for AssetDetailDrawer bidirectional lookup."""
    conds: list[Any] = []
    if cluster_id is not None:
        conds.append(PortMapping.private_cluster_id == cluster_id)
    all_dev_ids = set(device_ids or [])
    if device_id is not None:
        all_dev_ids.add(device_id)
    if all_dev_ids:
        conds.append(PortMapping.private_device_id.in_(all_dev_ids))
        conds.append(PortMapping.gateway_device_id.in_(all_dev_ids))
    if ip_ids:
        conds.append(PortMapping.public_ip_id.in_(ip_ids))
        conds.append(PortMapping.private_ip_id.in_(ip_ids))
        # A text-only target is a display hint, never an ACL grant. Avoid matching
        # an ambiguous address shared by multiple network zones.
        addresses = select(IPAddress.ip_address).where(
            IPAddress.id.in_(ip_ids), IPAddress.deleted_at.is_(None)
        )
        unique_addresses = await db.scalars(
            select(IPAddress.ip_address)
            .where(IPAddress.deleted_at.is_(None), IPAddress.ip_address.in_(addresses))
            .group_by(IPAddress.ip_address)
            .having(func.count() == 1)
        )
        conds.append(
            PortMapping.private_ip_id.is_(None)
            & PortMapping.private_ip_text.in_(
                [normalize_endpoint_addr(str(ip)) for ip in unique_addresses]
            )
        )
    all_svc_ids = set(service_ids or [])
    if service_id is not None:
        all_svc_ids.add(service_id)
    if all_svc_ids:
        conds.append(PortMapping.service_id.in_(all_svc_ids))
    if not conds:
        return []

    rows = (
        await db.execute(
            select(PortMapping, IPAddress.ip_address)
            .outerjoin(
                IPAddress,
                (IPAddress.id == PortMapping.public_ip_id) & IPAddress.deleted_at.is_(None),
            )
            .where(PortMapping.deleted_at.is_(None), or_(*conds))
            .order_by(PortMapping.id.desc())
        )
    ).all()
    if not rows:
        return []

    gids = {pm.group_id for pm, _ in rows if pm.group_id is not None}
    group_map: dict[int, str] = {}
    if gids:
        group_map = dict(
            (
                await db.execute(select(OpsGroup.id, OpsGroup.name).where(OpsGroup.id.in_(gids)))
            ).all()
        )

    cards: list[RelatedEntityCard] = []
    seen_ids: set[int] = set()
    ip_id_set = set(ip_ids or [])
    for pm, pub_ip in rows:
        if pm.id in seen_ids:
            continue
        seen_ids.add(pm.id)
        restricted = is_card_restricted(scope, "port_mapping", pm.id, pm.group_id)
        pub_addr = normalize_endpoint_addr(str(pub_ip) if pub_ip else pm.public_ip_text)
        pub_ep = format_endpoint(pub_addr, pm.public_port_start, pm.public_port_end)
        role = None
        if (
            device_id is not None
            and pm.gateway_device_id == device_id
            and pm.private_device_id != device_id
        ):
            role = "边界网关"
        elif ip_id_set and pm.public_ip_id in ip_id_set and pm.private_ip_id not in ip_id_set:
            role = "公网入口"
        elif ip_id_set and pm.private_ip_id in ip_id_set:
            role = "私网目标"
        cards.append(
            RelatedEntityCard(
                entity_type="port_mapping",
                id=pm.id,
                title=pm.name if not restricted else f"端口映射 #{pm.id}",
                subtitle=f"{pub_ep} ({pm.protocol.upper()})"
                if not restricted
                else "跨分组受限映射",
                status=pm.status,
                group_name=group_map.get(pm.group_id) if pm.group_id else None,
                role=role,
                extra_badge=("公网全放行" if pm.access_policy == "public_open" else "仅白名单")
                if not restricted
                else None,
                is_cross_group_summary=restricted,
            )
        )
    return cards
