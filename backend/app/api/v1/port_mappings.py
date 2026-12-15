"""Port Mapping (DNAT) endpoints."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.permissions import AuthContext, get_current_auth
from app.core.security import utc_now
from app.models.assets import Cluster, Device, IPAddress, Service, UrlEntry
from app.models.port_mappings import (
    PortMapping,
    PortMappingWhitelistGroup,
    WhitelistEntry,
    WhitelistGroup,
)
from app.models.system import EntityTag
from app.schemas.assets import RelatedEntityCard
from app.schemas.common import MessageResponse
from app.schemas.port_mappings import (
    PortMappingCreate,
    PortMappingDetailOut,
    PortMappingOut,
    PortMappingPageOut,
    PortMappingUpdate,
    RiskFilter,
    RiskFlag,
    WhitelistGroupBrief,
)
from app.schemas.system import AuditLogOut
from app.services.assets import (
    format_ip_str,
    load_entity_tags,
    load_group_names,
    sync_entity_tags,
)
from app.services.audit import record_audit
from app.services.port_mappings import (
    PortRange,
    WhitelistContext,
    can_read_whitelist_group,
    cidr_matches_query,
    ensure_port_mapping_no_conflict,
    ensure_utc,
    entry_audit_dict,
    evaluate_mapping_risks,
    format_display_cidr,
    format_endpoint,
    format_port_range,
    load_mapping_whitelist_context,
    normalize_access_policy,
    normalize_endpoint_addr,
    normalize_protocol,
    parse_query_network,
    recent_mapping_audits,
    risk_counts,
    serialize_whitelist_entry,
    validate_port_pair,
    validate_whitelist_entries,
)
from app.services.scope import (
    ResolvedScope,
    apply_scope_filter,
    is_card_restricted,
    require_entity_permission,
    resolve_scope,
)

router = APIRouter(prefix="/port-mappings", tags=["端口映射"])


# ---------------- Audit Snapshot Helpers ----------------


def _mapping_audit_snapshot(
    pm: PortMapping,
    direct_entries: list[WhitelistEntry],
    linked_groups: list[tuple[WhitelistGroup, list[WhitelistEntry]]],
) -> dict[str, Any]:
    exp = ensure_utc(pm.expires_at)
    return {
        "name": pm.name,
        "group_id": pm.group_id,
        "env": pm.env,
        "status": pm.status,
        "access_policy": pm.access_policy,
        "gateway_device_id": pm.gateway_device_id,
        "gateway_name": pm.gateway_name,
        "public_ip_id": pm.public_ip_id,
        "public_ip_text": pm.public_ip_text,
        "protocol": pm.protocol,
        "public_port": format_port_range(pm.public_port_start, pm.public_port_end),
        "private_ip_id": pm.private_ip_id,
        "private_ip_text": pm.private_ip_text,
        "private_port": format_port_range(pm.private_port_start, pm.private_port_end),
        "private_device_id": pm.private_device_id,
        "private_cluster_id": pm.private_cluster_id,
        "service_id": pm.service_id,
        "owner": pm.owner,
        "ticket_no": pm.ticket_no,
        "expires_at": exp.isoformat() if exp else None,
        "description": pm.description,
        "extra_attrs": pm.extra_attrs or {},
        "whitelist_group_ids": [wg.id for wg, _ in linked_groups],
        "whitelist_entries": [entry_audit_dict(e) for e in direct_entries],
    }


async def _serialize_port_mappings(
    db: AsyncSession,
    rows: list[PortMapping],
    *,
    auth: AuthContext,
    read_scope: ResolvedScope,
    context: WhitelistContext,
    matched_cidrs_by_pm: dict[int, list[str]] | None = None,
    now: datetime | None = None,
) -> list[PortMappingOut]:
    if not rows:
        return []
    now_ts = now or datetime.now(timezone.utc)
    ids = [r.id for r in rows]

    direct_by_pm, groups_by_pm = context
    tag_map = await load_entity_tags(db, "port_mapping", ids)

    all_gids = {r.group_id for r in rows if r.group_id is not None}
    for pm_id in ids:
        for wg, _ in groups_by_pm.get(pm_id, []):
            if wg.group_id is not None:
                all_gids.add(wg.group_id)
    group_names = await load_group_names(db, all_gids)

    ip_ids = {r.public_ip_id for r in rows if r.public_ip_id is not None} | {
        r.private_ip_id for r in rows if r.private_ip_id is not None
    }
    ip_map: dict[int, str] = {}
    if ip_ids:
        ip_rows = (
            await db.execute(
                select(IPAddress.id, IPAddress.ip_address).where(
                    IPAddress.id.in_(ip_ids), IPAddress.deleted_at.is_(None)
                )
            )
        ).all()
        ip_map = {iid: format_ip_str(addr) for iid, addr in ip_rows}

    dev_ids = {r.gateway_device_id for r in rows if r.gateway_device_id is not None} | {
        r.private_device_id for r in rows if r.private_device_id is not None
    }
    dev_map: dict[int, tuple[str, int | None]] = {}
    if dev_ids:
        for did, dhost, dgid in (
            await db.execute(
                select(Device.id, Device.hostname, Device.group_id).where(
                    Device.id.in_(dev_ids), Device.deleted_at.is_(None)
                )
            )
        ).all():
            dev_map[did] = (dhost, dgid)

    cl_ids = {r.private_cluster_id for r in rows if r.private_cluster_id is not None}
    cl_map: dict[int, tuple[str, int | None]] = {}
    if cl_ids:
        for cid, cname, cgid in (
            await db.execute(
                select(Cluster.id, Cluster.name, Cluster.group_id).where(
                    Cluster.id.in_(cl_ids), Cluster.deleted_at.is_(None)
                )
            )
        ).all():
            cl_map[cid] = (cname, cgid)

    svc_ids = {r.service_id for r in rows if r.service_id is not None}
    svc_map: dict[int, tuple[str, int | None]] = {}
    if svc_ids:
        for sid, sname, sgid in (
            await db.execute(
                select(Service.id, Service.name, Service.group_id).where(
                    Service.id.in_(svc_ids), Service.deleted_at.is_(None)
                )
            )
        ).all():
            svc_map[sid] = (sname, sgid)

    def _safe_asset_label(
        entity_type: str,
        entity_id: int | None,
        info_map: dict[int, tuple[str, int | None]],
        fallback_prefix: str,
    ) -> str | None:
        if entity_id is None or entity_id not in info_map:
            return None
        name, egid = info_map[entity_id]
        if is_card_restricted(read_scope, entity_type, entity_id, egid):
            return f"跨分组受限{fallback_prefix} #{entity_id}"
        return name

    items: list[PortMappingOut] = []
    for r in rows:
        direct_entries = direct_by_pm.get(r.id, [])
        linked_groups = groups_by_pm.get(r.id, [])
        risk = evaluate_mapping_risks(r, direct_entries, linked_groups, now=now_ts, auth=auth)

        pub_addr = (
            ip_map.get(r.public_ip_id)
            if r.public_ip_id
            else normalize_endpoint_addr(r.public_ip_text)
        )
        priv_addr = (
            ip_map.get(r.private_ip_id)
            if r.private_ip_id
            else normalize_endpoint_addr(r.private_ip_text)
        )

        wg_briefs: list[WhitelistGroupBrief] = []
        for wg, wg_entries in linked_groups:
            readable_wg = can_read_whitelist_group(auth, wg.group_id)
            active_cnt = sum(
                1
                for e in wg_entries
                if e.is_enabled and (e.expires_at is None or ensure_utc(e.expires_at) > now_ts)  # type: ignore[operator]
            )
            wg_briefs.append(
                WhitelistGroupBrief(
                    id=wg.id,
                    is_restricted=not readable_wg,
                    name=wg.name if readable_wg else f"跨分组私有地址组 #{wg.id}",
                    code=wg.code if readable_wg else None,
                    group_id=wg.group_id,
                    group_name=group_names.get(wg.group_id) if wg.group_id else None,
                    is_public=wg.group_id is None,
                    entry_count=len(wg_entries) if readable_wg else 0,
                    active_entry_count=active_cnt if readable_wg else 0,
                )
            )

        items.append(
            PortMappingOut(
                id=r.id,
                group_id=r.group_id,
                group_name=group_names.get(r.group_id) if r.group_id else None,
                name=r.name,
                env=r.env,
                status=r.status,
                access_policy=r.access_policy,
                gateway_device_id=r.gateway_device_id,
                gateway_device_hostname=_safe_asset_label(
                    "device", r.gateway_device_id, dev_map, "设备"
                ),
                gateway_name=r.gateway_name
                if r.gateway_device_id is None
                or (
                    r.gateway_device_id in dev_map
                    and read_scope.allows(
                        "device", r.gateway_device_id, dev_map[r.gateway_device_id][1]
                    )
                )
                else None,
                public_ip_id=r.public_ip_id,
                public_ip_text=pub_addr or r.public_ip_text,
                public_endpoint=format_endpoint(pub_addr, r.public_port_start, r.public_port_end),
                protocol=r.protocol,
                public_port_start=r.public_port_start,
                public_port_end=r.public_port_end,
                public_port_display=format_port_range(r.public_port_start, r.public_port_end),
                private_ip_id=r.private_ip_id,
                private_ip_text=priv_addr or r.private_ip_text,
                private_endpoint=format_endpoint(
                    priv_addr, r.private_port_start, r.private_port_end
                ),
                private_port_start=r.private_port_start,
                private_port_end=r.private_port_end,
                private_port_display=format_port_range(r.private_port_start, r.private_port_end),
                private_device_id=r.private_device_id,
                private_device_hostname=_safe_asset_label(
                    "device", r.private_device_id, dev_map, "设备"
                ),
                private_cluster_id=r.private_cluster_id,
                private_cluster_name=_safe_asset_label(
                    "cluster", r.private_cluster_id, cl_map, "集群"
                ),
                service_id=r.service_id,
                service_name=_safe_asset_label("service", r.service_id, svc_map, "服务"),
                owner=r.owner,
                ticket_no=r.ticket_no,
                expires_at=ensure_utc(r.expires_at),
                is_expired=risk.is_mapping_expired,
                is_expiring_soon=risk.is_mapping_expiring_soon,
                description=r.description,
                extra_attrs=r.extra_attrs or {},
                tags=tag_map.get(r.id, []),
                whitelist_groups=wg_briefs,
                whitelist_entries=[serialize_whitelist_entry(e, now_ts) for e in direct_entries],
                direct_whitelist_count=len(direct_entries),
                effective_whitelist_count=risk.active_effective_count,
                risk_flags=risk.risk_flags,
                matched_whitelist_cidrs=(matched_cidrs_by_pm or {}).get(r.id, []),
                created_at=r.created_at,
                updated_at=r.updated_at,
            )
        )
    return items


async def _validate_linked_assets(
    db: AsyncSession,
    auth: AuthContext,
    *,
    gateway_device_id: int | None,
    public_ip_id: int | None,
    private_ip_id: int | None,
    private_device_id: int | None,
    private_cluster_id: int | None,
    service_id: int | None,
    whitelist_group_ids: list[int] | None,
    preexisting_whitelist_group_ids: set[int] | None = None,
) -> dict[str, Any]:
    """Validate newly attached or changed linked asset existence and read permissions."""
    resolved: dict[str, Any] = {}
    read_scope = await resolve_scope(db, auth, "asset:read")
    exempt_wg_ids = preexisting_whitelist_group_ids or set()

    if gateway_device_id is not None:
        gw = await db.scalar(
            select(Device).where(Device.id == gateway_device_id, Device.deleted_at.is_(None))
        )
        if gw is None:
            raise HTTPException(status_code=404, detail="关联的边界网关设备不存在")
        await require_entity_permission(
            db, auth, "device", gw.id, gw.group_id, "asset:read", scope=read_scope
        )
        resolved["gateway_device"] = gw

    if public_ip_id is not None:
        pub_ip = await db.scalar(
            select(IPAddress).where(IPAddress.id == public_ip_id, IPAddress.deleted_at.is_(None))
        )
        if pub_ip is None:
            raise HTTPException(status_code=404, detail="关联的公网 IP 不存在")
        await require_entity_permission(
            db, auth, "ip", pub_ip.id, pub_ip.group_id, "asset:read", scope=read_scope
        )
        resolved["public_ip"] = pub_ip

    if private_ip_id is not None:
        priv_ip = await db.scalar(
            select(IPAddress).where(IPAddress.id == private_ip_id, IPAddress.deleted_at.is_(None))
        )
        if priv_ip is None:
            raise HTTPException(status_code=404, detail="关联的私网 IP 不存在")
        await require_entity_permission(
            db, auth, "ip", priv_ip.id, priv_ip.group_id, "asset:read", scope=read_scope
        )
        resolved["private_ip"] = priv_ip

    if private_device_id is not None:
        dev = await db.scalar(
            select(Device).where(Device.id == private_device_id, Device.deleted_at.is_(None))
        )
        if dev is None:
            raise HTTPException(status_code=404, detail="关联的私网设备不存在")
        await require_entity_permission(
            db, auth, "device", dev.id, dev.group_id, "asset:read", scope=read_scope
        )
        resolved["private_device"] = dev

    if private_cluster_id is not None:
        cl = await db.scalar(
            select(Cluster).where(Cluster.id == private_cluster_id, Cluster.deleted_at.is_(None))
        )
        if cl is None:
            raise HTTPException(status_code=404, detail="关联的私网集群不存在")
        await require_entity_permission(
            db, auth, "cluster", cl.id, cl.group_id, "asset:read", scope=read_scope
        )
        resolved["private_cluster"] = cl

    if service_id is not None:
        svc = await db.scalar(
            select(Service).where(Service.id == service_id, Service.deleted_at.is_(None))
        )
        if svc is None:
            raise HTTPException(status_code=404, detail="关联的服务不存在")
        await require_entity_permission(
            db, auth, "service", svc.id, svc.group_id, "asset:read", scope=read_scope
        )
        resolved["service"] = svc

    if whitelist_group_ids is not None:
        unique_wg_ids = list(dict.fromkeys(whitelist_group_ids))
        if unique_wg_ids:
            wgs = list(
                (
                    await db.execute(
                        select(WhitelistGroup).where(
                            WhitelistGroup.id.in_(unique_wg_ids),
                            WhitelistGroup.deleted_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            wg_by_id = {g.id: g for g in wgs}
            missing = [gid for gid in unique_wg_ids if gid not in wg_by_id]
            if missing:
                raise HTTPException(status_code=404, detail=f"关联的白名单地址组不存在: {missing}")
            for gid in unique_wg_ids:
                if gid in exempt_wg_ids:
                    continue
                wg = wg_by_id[gid]
                if not can_read_whitelist_group(auth, wg.group_id):
                    raise HTTPException(
                        status_code=403,
                        detail="缺少白名单地址组的读取权限",
                    )
        resolved["whitelist_group_ids"] = unique_wg_ids

    return resolved


def _check_cluster_write_fallback(
    write_scope: ResolvedScope,
    resolved: dict[str, Any],
) -> bool:
    cl = resolved.get("private_cluster")
    if cl is not None and write_scope.allows("cluster", cl.id, cl.group_id):
        return True
    dev = resolved.get("private_device")
    if dev is not None and write_scope.allows("device", dev.id, dev.group_id):
        return True
    priv_ip = resolved.get("private_ip")
    if priv_ip is not None and write_scope.allows("ip", priv_ip.id, priv_ip.group_id):
        return True
    svc = resolved.get("service")
    return bool(svc is not None and write_scope.allows("service", svc.id, svc.group_id))


# ---------------- Port Mapping Endpoints ----------------


@router.get("", response_model=PortMappingPageOut)
async def list_port_mappings(
    q: str | None = Query(default=None),
    source_ip: str | None = Query(default=None),
    group_id: int | None = Query(default=None),
    env: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    protocol: str | None = Query(default=None),
    access_policy: str | None = Query(default=None),
    risk_flag: RiskFilter | None = Query(default=None),
    whitelist_group_id: int | None = Query(default=None),
    tag_id: int | None = Query(default=None),
    public_ip_id: int | None = Query(default=None),
    private_ip_id: int | None = Query(default=None),
    private_device_id: int | None = Query(default=None),
    private_cluster_id: int | None = Query(default=None),
    service_id: int | None = Query(default=None),
    gateway_device_id: int | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_db),
) -> PortMappingPageOut:
    scope = await resolve_scope(db, auth, "asset:read")
    scoped_base = apply_scope_filter(
        select(PortMapping).where(PortMapping.deleted_at.is_(None)),
        PortMapping,
        "port_mapping",
        scope,
    )
    stmt = scoped_base

    if group_id is not None:
        stmt = stmt.where(PortMapping.group_id == group_id)
    if env:
        stmt = stmt.where(PortMapping.env == env)
    if status_filter:
        stmt = stmt.where(PortMapping.status == status_filter)
    if protocol:
        stmt = stmt.where(PortMapping.protocol == protocol)
    if access_policy:
        stmt = stmt.where(PortMapping.access_policy == access_policy)
    if public_ip_id is not None:
        stmt = stmt.where(PortMapping.public_ip_id == public_ip_id)
    if private_ip_id is not None:
        stmt = stmt.where(PortMapping.private_ip_id == private_ip_id)
    if private_device_id is not None:
        stmt = stmt.where(PortMapping.private_device_id == private_device_id)
    if private_cluster_id is not None:
        stmt = stmt.where(PortMapping.private_cluster_id == private_cluster_id)
    if service_id is not None:
        stmt = stmt.where(PortMapping.service_id == service_id)
    if gateway_device_id is not None:
        stmt = stmt.where(PortMapping.gateway_device_id == gateway_device_id)
    if whitelist_group_id is not None:
        wg_pm_subq = select(PortMappingWhitelistGroup.port_mapping_id).where(
            PortMappingWhitelistGroup.whitelist_group_id == whitelist_group_id
        )
        stmt = stmt.where(PortMapping.id.in_(wg_pm_subq))
    if tag_id is not None:
        tag_subq = select(EntityTag.target_id).where(
            EntityTag.target_type == "port_mapping", EntityTag.tag_id == tag_id
        )
        stmt = stmt.where(PortMapping.id.in_(tag_subq))

    if q and q.strip():
        kw = q.strip()
        like = f"%{kw}%"
        conds: list[Any] = [
            PortMapping.name.ilike(like),
            PortMapping.public_ip_text.ilike(like),
            PortMapping.private_ip_text.ilike(like),
            PortMapping.gateway_name.ilike(like)
            & (
                PortMapping.gateway_device_id.is_(None)
                | PortMapping.gateway_device_id.in_(
                    apply_scope_filter(
                        select(Device.id).filter_by(deleted_at=None), Device, "device", scope
                    )
                )
            ),
            PortMapping.owner.ilike(like),
            PortMapping.ticket_no.ilike(like),
            PortMapping.description.ilike(like),
        ]
        if kw.isdigit():
            pnum = int(kw)
            if 1 <= pnum <= 65535:
                conds.append(
                    (PortMapping.public_port_start <= pnum) & (PortMapping.public_port_end >= pnum)
                )
                conds.append(
                    (PortMapping.private_port_start <= pnum)
                    & (PortMapping.private_port_end >= pnum)
                )
        all_ip_rows = (
            await db.execute(
                select(IPAddress.id, IPAddress.ip_address).where(IPAddress.deleted_at.is_(None))
            )
        ).all()
        matched_ip_ids = [
            iid for iid, addr in all_ip_rows if kw.lower() in format_ip_str(addr).lower()
        ]
        if matched_ip_ids:
            conds.append(PortMapping.public_ip_id.in_(matched_ip_ids))
            conds.append(PortMapping.private_ip_id.in_(matched_ip_ids))
        stmt = stmt.where(or_(*conds))

    all_rows = list((await db.execute(stmt.order_by(PortMapping.id.desc()))).scalars().all())
    all_scoped_rows = list((await db.execute(scoped_base)).scalars().all())

    query_net = None
    if source_ip and source_ip.strip():
        query_net = parse_query_network(source_ip)
        if query_net is None:
            raise HTTPException(
                status_code=422,
                detail=f"反查源 IP/CIDR 格式非法: {source_ip}",
            )

    matched_cidrs_by_pm: dict[int, list[str]] = {}
    now_ts = datetime.now(timezone.utc)

    # Compute full scoped risk summary counts for top risk cards on the list page
    direct_all, groups_all = await load_mapping_whitelist_context(
        db, [r.id for r in all_scoped_rows], auth
    )
    risk_by_id: dict[int, list[RiskFlag]] = {}
    for pm in all_scoped_rows:
        r_eval = evaluate_mapping_risks(
            pm, direct_all.get(pm.id, []), groups_all.get(pm.id, []), now=now_ts, auth=auth
        )
        risk_by_id[pm.id] = r_eval.risk_flags

    if query_net is not None or risk_flag:
        filtered: list[PortMapping] = []
        for pm in all_rows:
            direct_entries = direct_all.get(pm.id, [])
            linked_groups = groups_all.get(pm.id, [])

            if query_net is not None:
                hits: list[str] = []
                for e in direct_entries:
                    if cidr_matches_query(str(e.source_cidr), query_net):
                        hits.append(format_display_cidr(str(e.source_cidr)))
                for wg, wg_entries in linked_groups:
                    # Never allow probing unreadable cross-group private whitelist groups!
                    if not can_read_whitelist_group(auth, wg.group_id):
                        continue
                    for e in wg_entries:
                        if cidr_matches_query(str(e.source_cidr), query_net):
                            hits.append(f"{format_display_cidr(str(e.source_cidr))} ({wg.name})")
                if not hits:
                    continue
                matched_cidrs_by_pm[pm.id] = list(dict.fromkeys(hits))

            if risk_flag:
                flags = risk_by_id.get(pm.id, [])
                if risk_flag == "any_risk":
                    if not flags:
                        continue
                elif risk_flag not in flags:
                    continue

            filtered.append(pm)
        all_rows = filtered

    total = len(all_rows)
    start = (page - 1) * page_size
    page_rows = all_rows[start : start + page_size]
    return PortMappingPageOut(
        items=await _serialize_port_mappings(
            db,
            page_rows,
            auth=auth,
            read_scope=scope,
            context=(direct_all, groups_all),
            matched_cidrs_by_pm=matched_cidrs_by_pm,
            now=now_ts,
        ),
        total=total,
        page=page,
        page_size=page_size,
        risk_counts=risk_counts(risk_by_id.values()),
    )


@router.post("", response_model=PortMappingOut, status_code=status.HTTP_201_CREATED)
async def create_port_mapping(
    body: PortMappingCreate,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_db),
) -> PortMappingOut:
    resolved = await _validate_linked_assets(
        db,
        auth,
        gateway_device_id=body.gateway_device_id,
        public_ip_id=body.public_ip_id,
        private_ip_id=body.private_ip_id,
        private_device_id=body.private_device_id,
        private_cluster_id=body.private_cluster_id,
        service_id=body.service_id,
        whitelist_group_ids=body.whitelist_group_ids,
    )

    if body.group_id is not None:
        auth.require_group_permission("asset:write", body.group_id)
    if not auth.has_permission_in_group("asset:write", body.group_id):
        write_scope = await resolve_scope(db, auth, "asset:write")
        if not _check_cluster_write_fallback(write_scope, resolved):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="缺少该分组写权限，且未关联有写权限的目标集群/设备/私网 IP/服务",
            )

    protocol = normalize_protocol(body.protocol)
    access_policy = normalize_access_policy(body.access_policy)
    pub_range, priv_range = validate_port_pair(
        PortRange.from_bounds(body.public_port_start, body.public_port_end),
        PortRange.private_target(body.private_port_start, body.private_port_end),
    )
    entries_payload = validate_whitelist_entries(body.whitelist_entries)

    effective_pub_addr = await ensure_port_mapping_no_conflict(
        db,
        public_ip_id=body.public_ip_id,
        public_ip_text=body.public_ip_text,
        protocol=protocol,
        public_range=pub_range,
    )

    priv_addr_text = (
        format_ip_str(resolved["private_ip"].ip_address)
        if "private_ip" in resolved
        else normalize_endpoint_addr(body.private_ip_text)
    )
    if not priv_addr_text and not any(
        k in resolved for k in ("private_device", "private_cluster", "service")
    ):
        raise HTTPException(
            status_code=422,
            detail="必须至少指定私网 IP/地址，或关联私网设备/集群/服务之一",
        )

    pm = PortMapping(
        group_id=body.group_id,
        name=body.name.strip(),
        env=body.env,
        status=body.status,
        access_policy=access_policy,
        gateway_device_id=body.gateway_device_id,
        gateway_name=body.gateway_name.strip()
        if body.gateway_name and body.gateway_name.strip()
        else None,
        public_ip_id=body.public_ip_id,
        public_ip_text=effective_pub_addr,
        protocol=protocol,
        public_port_start=pub_range.start,
        public_port_end=pub_range.end,
        private_ip_id=body.private_ip_id,
        private_ip_text=priv_addr_text,
        private_port_start=priv_range.start,
        private_port_end=priv_range.end,
        private_device_id=body.private_device_id,
        private_cluster_id=body.private_cluster_id,
        service_id=body.service_id,
        owner=body.owner.strip() if body.owner and body.owner.strip() else None,
        ticket_no=body.ticket_no.strip() if body.ticket_no and body.ticket_no.strip() else None,
        expires_at=ensure_utc(body.expires_at),
        description=body.description,
        extra_attrs=body.extra_attrs,
        created_by=auth.user.id,
        updated_by=auth.user.id,
    )
    db.add(pm)
    await db.flush()

    for wgid in resolved.get("whitelist_group_ids", []):
        db.add(PortMappingWhitelistGroup(port_mapping_id=pm.id, whitelist_group_id=wgid))
    for item in entries_payload:
        db.add(WhitelistEntry(port_mapping_id=pm.id, **item))
    await sync_entity_tags(db, "port_mapping", pm.id, body.tag_ids)
    await db.flush()

    direct_after, groups_after = await load_mapping_whitelist_context(db, [pm.id], auth)
    await record_audit(
        db,
        action="create",
        target_type="port_mapping",
        target_id=pm.id,
        target_label=f"{pm.name} ({format_endpoint(effective_pub_addr, pub_range.start, pub_range.end)})",
        group_id=pm.group_id,
        after=_mapping_audit_snapshot(pm, direct_after.get(pm.id, []), groups_after.get(pm.id, [])),
        auth=auth,
    )
    read_scope = await resolve_scope(db, auth, "asset:read")
    return (
        await _serialize_port_mappings(
            db, [pm], auth=auth, read_scope=read_scope, context=(direct_after, groups_after)
        )
    )[0]


@router.get("/{mapping_id}", response_model=PortMappingDetailOut)
async def get_port_mapping_detail(
    mapping_id: int,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_db),
) -> PortMappingDetailOut:
    pm = await db.scalar(
        select(PortMapping).where(PortMapping.id == mapping_id, PortMapping.deleted_at.is_(None))
    )
    if pm is None:
        raise HTTPException(status_code=404, detail="端口映射不存在")

    scope = await require_entity_permission(
        db, auth, "port_mapping", pm.id, pm.group_id, "asset:read"
    )
    now_ts = datetime.now(timezone.utc)
    context = await load_mapping_whitelist_context(db, [pm.id], auth)
    base = (
        await _serialize_port_mappings(
            db, [pm], auth=auth, read_scope=scope, now=now_ts, context=context
        )
    )[0]
    direct_by_pm, groups_by_pm = context
    risk = evaluate_mapping_risks(
        pm,
        direct_by_pm.get(pm.id, []),
        groups_by_pm.get(pm.id, []),
        now=now_ts,
        auth=auth,
    )

    gw = (
        await db.scalar(
            select(Device).where(Device.id == pm.gateway_device_id, Device.deleted_at.is_(None))
        )
        if pm.gateway_device_id
        else None
    )
    pub_ip_obj = (
        await db.scalar(
            select(IPAddress).where(IPAddress.id == pm.public_ip_id, IPAddress.deleted_at.is_(None))
        )
        if pm.public_ip_id
        else None
    )
    priv_ip_obj = (
        await db.scalar(
            select(IPAddress).where(
                IPAddress.id == pm.private_ip_id, IPAddress.deleted_at.is_(None)
            )
        )
        if pm.private_ip_id
        else None
    )
    priv_dev = (
        await db.scalar(
            select(Device).where(Device.id == pm.private_device_id, Device.deleted_at.is_(None))
        )
        if pm.private_device_id
        else None
    )
    priv_cl = (
        await db.scalar(
            select(Cluster).where(Cluster.id == pm.private_cluster_id, Cluster.deleted_at.is_(None))
        )
        if pm.private_cluster_id
        else None
    )
    svc = (
        await db.scalar(
            select(Service).where(Service.id == pm.service_id, Service.deleted_at.is_(None))
        )
        if pm.service_id
        else None
    )

    url_conds: list[Any] = []
    if pm.service_id:
        url_conds.append(UrlEntry.service_id == pm.service_id)
    entry_ip_ids = [iid for iid in (pm.public_ip_id, pm.private_ip_id) if iid is not None]
    if entry_ip_ids:
        url_conds.append(UrlEntry.entry_ip_id.in_(entry_ip_ids))
    urls = (
        list(
            (
                await db.execute(
                    select(UrlEntry)
                    .where(UrlEntry.deleted_at.is_(None), or_(*url_conds))
                    .order_by(UrlEntry.id.desc())
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
        if url_conds
        else []
    )

    rel_gids = {
        obj.group_id
        for obj in [gw, pub_ip_obj, priv_ip_obj, priv_dev, priv_cl, svc, *urls]
        if obj is not None and obj.group_id is not None
    }
    rel_gnames = await load_group_names(db, rel_gids)

    related_cards: list[RelatedEntityCard] = []

    if gw:
        restricted = is_card_restricted(scope, "device", gw.id, gw.group_id)
        related_cards.append(
            RelatedEntityCard(
                entity_type="device",
                id=gw.id,
                title=gw.hostname if not restricted else f"受限资产 #{gw.id}",
                subtitle=gw.rack_location or gw.device_type if not restricted else "跨分组受限设备",
                status=gw.status,
                group_name=rel_gnames.get(gw.group_id) if gw.group_id else None,
                role="边界网关",
                is_cross_group_summary=restricted,
            )
        )

    if pub_ip_obj:
        restricted = is_card_restricted(scope, "ip", pub_ip_obj.id, pub_ip_obj.group_id)
        related_cards.append(
            RelatedEntityCard(
                entity_type="ip",
                id=pub_ip_obj.id,
                title=format_ip_str(pub_ip_obj.ip_address),
                subtitle=pub_ip_obj.usage or pub_ip_obj.ip_type
                if not restricted
                else "跨分组受限 IP",
                status=pub_ip_obj.status,
                group_name=rel_gnames.get(pub_ip_obj.group_id) if pub_ip_obj.group_id else None,
                role="公网入口 IP",
                is_cross_group_summary=restricted,
            )
        )

    if priv_ip_obj:
        restricted = is_card_restricted(scope, "ip", priv_ip_obj.id, priv_ip_obj.group_id)
        related_cards.append(
            RelatedEntityCard(
                entity_type="ip",
                id=priv_ip_obj.id,
                title=format_ip_str(priv_ip_obj.ip_address),
                subtitle=priv_ip_obj.usage or priv_ip_obj.ip_type
                if not restricted
                else "跨分组受限 IP",
                status=priv_ip_obj.status,
                group_name=rel_gnames.get(priv_ip_obj.group_id) if priv_ip_obj.group_id else None,
                role="私网目标 IP",
                is_cross_group_summary=restricted,
            )
        )

    if priv_dev:
        restricted = is_card_restricted(scope, "device", priv_dev.id, priv_dev.group_id)
        related_cards.append(
            RelatedEntityCard(
                entity_type="device",
                id=priv_dev.id,
                title=priv_dev.hostname if not restricted else f"受限资产 #{priv_dev.id}",
                subtitle=priv_dev.os_info or priv_dev.device_type
                if not restricted
                else "跨分组受限设备",
                status=priv_dev.status,
                group_name=rel_gnames.get(priv_dev.group_id) if priv_dev.group_id else None,
                role="私网目标设备",
                is_cross_group_summary=restricted,
            )
        )

    if priv_cl:
        restricted = is_card_restricted(scope, "cluster", priv_cl.id, priv_cl.group_id)
        related_cards.append(
            RelatedEntityCard(
                entity_type="cluster",
                id=priv_cl.id,
                title=priv_cl.name if not restricted else f"受限资产 #{priv_cl.id}",
                subtitle=priv_cl.env or priv_cl.cluster_type
                if not restricted
                else "跨分组受限集群",
                status=priv_cl.status,
                group_name=rel_gnames.get(priv_cl.group_id) if priv_cl.group_id else None,
                role="目标集群",
                is_cross_group_summary=restricted,
            )
        )

    if svc:
        restricted = is_card_restricted(scope, "service", svc.id, svc.group_id)
        related_cards.append(
            RelatedEntityCard(
                entity_type="service",
                id=svc.id,
                title=svc.name if not restricted else f"受限资产 #{svc.id}",
                subtitle=svc.env or svc.service_type if not restricted else "跨分组受限服务",
                status=svc.status,
                group_name=rel_gnames.get(svc.group_id) if svc.group_id else None,
                role="目标服务",
                is_cross_group_summary=restricted,
            )
        )

    for u in urls:
        restricted = is_card_restricted(scope, "url", u.id, u.group_id)
        related_cards.append(
            RelatedEntityCard(
                entity_type="url",
                id=u.id,
                title=u.name if not restricted else f"受限资产 #{u.id}",
                subtitle=u.full_url if not restricted else "跨分组受限 URL",
                status=u.status,
                group_name=rel_gnames.get(u.group_id) if u.group_id else None,
                role="关联 URL",
                is_cross_group_summary=restricted,
            )
        )

    audits = await recent_mapping_audits(db, auth, "port_mapping", pm.id)

    return PortMappingDetailOut(
        **base.model_dump(),
        effective_whitelist=risk.effective_entries,
        related_cards=related_cards,
        recent_audits=[AuditLogOut.model_validate(a) for a in audits],
    )


@router.put("/{mapping_id}", response_model=PortMappingOut)
async def update_port_mapping(
    mapping_id: int,
    body: PortMappingUpdate,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_db),
) -> PortMappingOut:
    pm = await db.scalar(
        select(PortMapping).where(PortMapping.id == mapping_id, PortMapping.deleted_at.is_(None))
    )
    if pm is None:
        raise HTTPException(status_code=404, detail="端口映射不存在")

    await require_entity_permission(db, auth, "port_mapping", pm.id, pm.group_id, "asset:write")
    fields_set = body.model_fields_set

    if "group_id" in fields_set and body.group_id != pm.group_id:
        # Must hold group-level asset:write on BOTH source group and destination group!
        if pm.group_id is None:
            if not auth.has_global_permission("asset:write"):
                raise HTTPException(
                    status_code=403, detail="仅全局管理员可迁移公共端口映射的归属分组"
                )
        else:
            auth.require_group_permission("asset:write", pm.group_id)
        if body.group_id is None:
            if not auth.has_global_permission("asset:write"):
                raise HTTPException(status_code=403, detail="仅全局管理员可将端口映射移入公共分组")
        else:
            auth.require_group_permission("asset:write", body.group_id)

    direct_before, groups_before = await load_mapping_whitelist_context(db, [pm.id], auth)
    existing_wg_ids = {wg.id for wg, _ in groups_before.get(pm.id, [])}

    new_gw_id = (
        body.gateway_device_id if "gateway_device_id" in fields_set else pm.gateway_device_id
    )
    new_pub_ip_id = body.public_ip_id if "public_ip_id" in fields_set else pm.public_ip_id
    new_priv_ip_id = body.private_ip_id if "private_ip_id" in fields_set else pm.private_ip_id
    new_priv_dev_id = (
        body.private_device_id if "private_device_id" in fields_set else pm.private_device_id
    )
    new_priv_cl_id = (
        body.private_cluster_id if "private_cluster_id" in fields_set else pm.private_cluster_id
    )
    new_svc_id = body.service_id if "service_id" in fields_set else pm.service_id
    new_wg_ids = body.whitelist_group_ids if "whitelist_group_ids" in fields_set else None

    # Only re-validate linked asset read permissions on newly changed IDs to prevent cross-group edit deadlock!
    resolved = await _validate_linked_assets(
        db,
        auth,
        gateway_device_id=new_gw_id if new_gw_id != pm.gateway_device_id else None,
        public_ip_id=new_pub_ip_id if new_pub_ip_id != pm.public_ip_id else None,
        private_ip_id=new_priv_ip_id if new_priv_ip_id != pm.private_ip_id else None,
        private_device_id=new_priv_dev_id if new_priv_dev_id != pm.private_device_id else None,
        private_cluster_id=new_priv_cl_id if new_priv_cl_id != pm.private_cluster_id else None,
        service_id=new_svc_id if new_svc_id != pm.service_id else None,
        whitelist_group_ids=new_wg_ids,
        preexisting_whitelist_group_ids=existing_wg_ids,
    )

    new_protocol = normalize_protocol(body.protocol) if "protocol" in fields_set else pm.protocol
    new_policy = (
        normalize_access_policy(body.access_policy)
        if "access_policy" in fields_set
        else pm.access_policy
    )

    pub_s_in = (
        body.public_port_start
        if "public_port_start" in fields_set and body.public_port_start is not None
        else pm.public_port_start
    )
    pub_e_in = (
        body.public_port_end
        if "public_port_end" in fields_set
        else (
            pub_s_in
            if "public_port_start" in fields_set and pm.public_port_start == pm.public_port_end
            else pm.public_port_end
        )
    )
    priv_s_in = (
        body.private_port_start if "private_port_start" in fields_set else pm.private_port_start
    )
    priv_e_in = (
        body.private_port_end
        if "private_port_end" in fields_set
        else (
            None
            if "private_port_start" in fields_set and body.private_port_start is None
            else (
                priv_s_in
                if "private_port_start" in fields_set
                and priv_s_in is not None
                and pm.private_port_start == pm.private_port_end
                else pm.private_port_end
            )
        )
    )
    pub_range, priv_range = validate_port_pair(
        PortRange.from_bounds(pub_s_in, pub_e_in), PortRange.private_target(priv_s_in, priv_e_in)
    )

    new_pub_ip_text_input = (
        body.public_ip_text if "public_ip_text" in fields_set else pm.public_ip_text
    )
    effective_pub_addr = await ensure_port_mapping_no_conflict(
        db,
        public_ip_id=new_pub_ip_id,
        public_ip_text=new_pub_ip_text_input,
        protocol=new_protocol,
        public_range=pub_range,
        exclude_id=pm.id,
    )

    # Synchronize private_ip_id & private_ip_text consistently
    if new_priv_ip_id is not None:
        if "private_ip" in resolved:
            new_priv_ip_text = format_ip_str(resolved["private_ip"].ip_address)
        else:
            linked_priv = await db.scalar(
                select(IPAddress.ip_address).where(
                    IPAddress.id == new_priv_ip_id, IPAddress.deleted_at.is_(None)
                )
            )
            new_priv_ip_text = (
                format_ip_str(linked_priv) if linked_priv is not None else pm.private_ip_text
            )
    elif "private_ip_text" in fields_set:
        new_priv_ip_text = normalize_endpoint_addr(body.private_ip_text)
    elif "private_ip_id" in fields_set:
        # User explicitly cleared private_ip_id without providing new private_ip_text
        new_priv_ip_text = None
    else:
        new_priv_ip_text = pm.private_ip_text

    if (
        not new_priv_ip_text
        and new_priv_ip_id is None
        and new_priv_dev_id is None
        and new_priv_cl_id is None
        and new_svc_id is None
    ):
        raise HTTPException(
            status_code=422,
            detail="必须至少保留私网 IP/地址，或关联私网设备/集群/服务之一",
        )

    entries_payload = (
        validate_whitelist_entries(body.whitelist_entries)
        if "whitelist_entries" in fields_set and body.whitelist_entries is not None
        else None
    )

    before = _mapping_audit_snapshot(pm, direct_before.get(pm.id, []), groups_before.get(pm.id, []))

    if "group_id" in fields_set:
        pm.group_id = body.group_id
    if "name" in fields_set and body.name is not None:
        pm.name = body.name.strip()
    if "env" in fields_set:
        pm.env = body.env
    if "status" in fields_set and body.status is not None:
        pm.status = body.status
    pm.access_policy = new_policy
    if "gateway_device_id" in fields_set:
        pm.gateway_device_id = body.gateway_device_id
    if "gateway_name" in fields_set:
        pm.gateway_name = (
            body.gateway_name.strip() if body.gateway_name and body.gateway_name.strip() else None
        )
    pm.public_ip_id = new_pub_ip_id
    pm.public_ip_text = effective_pub_addr
    pm.protocol = new_protocol
    pm.public_port_start = pub_range.start
    pm.public_port_end = pub_range.end

    pm.private_ip_id = new_priv_ip_id
    pm.private_ip_text = new_priv_ip_text
    pm.private_port_start = priv_range.start
    pm.private_port_end = priv_range.end
    pm.private_device_id = new_priv_dev_id
    pm.private_cluster_id = new_priv_cl_id
    pm.service_id = new_svc_id
    if "owner" in fields_set:
        pm.owner = body.owner.strip() if body.owner and body.owner.strip() else None
    if "ticket_no" in fields_set:
        pm.ticket_no = body.ticket_no.strip() if body.ticket_no and body.ticket_no.strip() else None
    if "expires_at" in fields_set:
        pm.expires_at = ensure_utc(body.expires_at)
    if "description" in fields_set:
        pm.description = body.description
    if "extra_attrs" in fields_set and body.extra_attrs is not None:
        pm.extra_attrs = body.extra_attrs
    pm.updated_by = auth.user.id

    if "whitelist_group_ids" in fields_set and body.whitelist_group_ids is not None:
        await db.execute(
            delete(PortMappingWhitelistGroup).where(
                PortMappingWhitelistGroup.port_mapping_id == pm.id
            )
        )
        for wgid in resolved.get("whitelist_group_ids", []):
            db.add(PortMappingWhitelistGroup(port_mapping_id=pm.id, whitelist_group_id=wgid))

    if entries_payload is not None:
        await db.execute(delete(WhitelistEntry).where(WhitelistEntry.port_mapping_id == pm.id))
        for item in entries_payload:
            db.add(WhitelistEntry(port_mapping_id=pm.id, **item))

    if "tag_ids" in fields_set:
        await sync_entity_tags(db, "port_mapping", pm.id, body.tag_ids)

    await db.flush()
    direct_after, groups_after = await load_mapping_whitelist_context(db, [pm.id], auth)
    after = _mapping_audit_snapshot(pm, direct_after.get(pm.id, []), groups_after.get(pm.id, []))
    await record_audit(
        db,
        action="update",
        target_type="port_mapping",
        target_id=pm.id,
        target_label=f"{pm.name} ({format_endpoint(effective_pub_addr, pub_range.start, pub_range.end)})",
        group_id=pm.group_id,
        before=before,
        after=after,
        auth=auth,
    )
    read_scope = await resolve_scope(db, auth, "asset:read")
    return (
        await _serialize_port_mappings(
            db, [pm], auth=auth, read_scope=read_scope, context=(direct_after, groups_after)
        )
    )[0]


@router.delete("/{mapping_id}", response_model=MessageResponse)
async def delete_port_mapping(
    mapping_id: int,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_db),
) -> MessageResponse:
    pm = await db.scalar(
        select(PortMapping).where(PortMapping.id == mapping_id, PortMapping.deleted_at.is_(None))
    )
    if pm is None:
        raise HTTPException(status_code=404, detail="端口映射不存在")

    await require_entity_permission(db, auth, "port_mapping", pm.id, pm.group_id, "asset:delete")
    pm.deleted_at = utc_now()
    pm.updated_by = auth.user.id
    await record_audit(
        db,
        action="delete",
        target_type="port_mapping",
        target_id=pm.id,
        target_label=pm.name,
        group_id=pm.group_id,
        before={
            "name": pm.name,
            "public": format_endpoint(pm.public_ip_text, pm.public_port_start, pm.public_port_end),
        },
        auth=auth,
    )
    return MessageResponse(message="端口映射已移入回收站")
