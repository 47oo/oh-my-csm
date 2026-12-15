"""Global aggregated instant search across asset domains (Ctrl/Cmd + K)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.permissions import AuthContext, get_current_auth
from app.models.assets import (
    NIC,
    Cluster,
    Device,
    IPAddress,
    Service,
    Subnet,
    UrlEntry,
)
from app.models.port_mappings import (
    PortMapping,
    PortMappingWhitelistGroup,
    WhitelistEntry,
    WhitelistGroup,
)
from app.schemas.m3 import GlobalSearchOut, SearchGroup, SearchHit
from app.services.assets import format_ip_str, load_group_names
from app.services.port_mappings import (
    apply_whitelist_group_read_filter,
    cidr_matches_query,
    format_display_cidr,
    format_endpoint,
    normalize_endpoint_addr,
    parse_query_network,
)
from app.services.scope import apply_scope_filter, resolve_scope
from app.services.search_clusters import attach_cluster_names

router = APIRouter(prefix="/search", tags=["全局秒搜"])


@router.get("", response_model=GlobalSearchOut)
async def global_search(
    q: str = Query(..., min_length=1, max_length=128),
    limit_per_group: int = Query(default=6, ge=1, le=20),
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_db),
) -> GlobalSearchOut:
    keyword = q.strip()
    pattern = f"%{keyword}%"
    scope = await resolve_scope(db, auth, "asset:read")

    # 1. IPs
    ip_stmt = apply_scope_filter(
        select(IPAddress).where(
            IPAddress.deleted_at.is_(None),
            or_(
                func.cast(IPAddress.ip_address, IPAddress.status.type).ilike(pattern),
                IPAddress.usage.ilike(pattern),
                IPAddress.description.ilike(pattern),
            ),
        ),
        IPAddress,
        "ip",
        scope,
    ).limit(limit_per_group)
    ip_rows = list((await db.execute(ip_stmt)).scalars().all())

    # 2. URLs
    url_stmt = apply_scope_filter(
        select(UrlEntry).where(
            UrlEntry.deleted_at.is_(None),
            or_(
                UrlEntry.name.ilike(pattern),
                UrlEntry.full_url.ilike(pattern),
                UrlEntry.domain.ilike(pattern),
                UrlEntry.description.ilike(pattern),
            ),
        ),
        UrlEntry,
        "url",
        scope,
    ).limit(limit_per_group)
    url_rows = list((await db.execute(url_stmt)).scalars().all())

    # 3. Devices
    dev_stmt = apply_scope_filter(
        select(Device).where(
            Device.deleted_at.is_(None),
            or_(
                Device.hostname.ilike(pattern),
                Device.asset_code.ilike(pattern),
                Device.serial_number.ilike(pattern),
                Device.rack_location.ilike(pattern),
                Device.owner.ilike(pattern),
                Device.description.ilike(pattern),
            ),
        ),
        Device,
        "device",
        scope,
    ).limit(limit_per_group)
    dev_rows = list((await db.execute(dev_stmt)).scalars().all())

    # 4. Services
    svc_stmt = apply_scope_filter(
        select(Service).where(
            Service.deleted_at.is_(None),
            or_(
                Service.name.ilike(pattern),
                Service.code.ilike(pattern),
                Service.owner.ilike(pattern),
                Service.description.ilike(pattern),
            ),
        ),
        Service,
        "service",
        scope,
    ).limit(limit_per_group)
    svc_rows = list((await db.execute(svc_stmt)).scalars().all())

    # 5. Clusters
    cl_stmt = apply_scope_filter(
        select(Cluster).where(
            Cluster.deleted_at.is_(None),
            or_(
                Cluster.name.ilike(pattern),
                Cluster.code.ilike(pattern),
                Cluster.cluster_type.ilike(pattern),
                Cluster.owner.ilike(pattern),
            ),
        ),
        Cluster,
        "cluster",
        scope,
    ).limit(limit_per_group)
    cl_rows = list((await db.execute(cl_stmt)).scalars().all())

    # 6. NICs
    nic_stmt = (
        select(NIC, Device.hostname, Device.group_id)
        .join(Device, Device.id == NIC.device_id)
        .where(
            NIC.deleted_at.is_(None),
            Device.deleted_at.is_(None),
            or_(
                NIC.name.ilike(pattern),
                NIC.switch_port.ilike(pattern),
                func.cast(NIC.mac_address, NIC.name.type).ilike(pattern),
                Device.hostname.ilike(pattern),
            ),
        )
    )
    nic_stmt = apply_scope_filter(nic_stmt, Device, "device", scope).limit(limit_per_group)
    nic_rows = list((await db.execute(nic_stmt)).all())

    # 7. Subnets
    sub_stmt = apply_scope_filter(
        select(Subnet).where(
            Subnet.deleted_at.is_(None),
            or_(
                Subnet.name.ilike(pattern),
                func.cast(Subnet.cidr, Subnet.name.type).ilike(pattern),
                Subnet.description.ilike(pattern),
            ),
        ),
        Subnet,
        "subnet",
        scope,
    ).limit(limit_per_group)
    sub_rows = list((await db.execute(sub_stmt)).scalars().all())

    # 8. Port Mappings (text, port, AND whitelist CIDR containment hit)
    query_net = parse_query_network(keyword)
    pm_text_conds = [
        PortMapping.name.ilike(pattern),
        PortMapping.public_ip_text.ilike(pattern),
        PortMapping.private_ip_text.ilike(pattern),
        PortMapping.gateway_name.ilike(pattern) & (
            PortMapping.gateway_device_id.is_(None)
            | PortMapping.gateway_device_id.in_(
                apply_scope_filter(select(Device.id).filter_by(deleted_at=None), Device, "device", scope)
            )
        ),
        PortMapping.owner.ilike(pattern),
        PortMapping.ticket_no.ilike(pattern),
        PortMapping.description.ilike(pattern),
    ]
    if keyword.isdigit():
        pnum = int(keyword)
        if 1 <= pnum <= 65535:
            pm_text_conds.append(
                (PortMapping.public_port_start <= pnum) & (PortMapping.public_port_end >= pnum)
            )
            pm_text_conds.append(
                (PortMapping.private_port_start <= pnum) & (PortMapping.private_port_end >= pnum)
            )
    pm_base_stmt = apply_scope_filter(
        select(PortMapping).where(PortMapping.deleted_at.is_(None)),
        PortMapping,
        "port_mapping",
        scope,
    )
    pm_rows = list(
        (await db.execute(pm_base_stmt.where(or_(*pm_text_conds)).limit(limit_per_group)))
        .scalars()
        .all()
    )
    pm_hit_note: dict[int, str] = {}

    # 9. Whitelist Groups (text AND CIDR containment hit)
    wg_base_stmt = apply_whitelist_group_read_filter(
        select(WhitelistGroup).where(WhitelistGroup.deleted_at.is_(None)), auth
    )
    wg_rows = list(
        (
            await db.execute(
                wg_base_stmt.where(
                    or_(
                        WhitelistGroup.name.ilike(pattern),
                        WhitelistGroup.code.ilike(pattern),
                        WhitelistGroup.owner.ilike(pattern),
                        WhitelistGroup.description.ilike(pattern),
                    )
                ).limit(limit_per_group)
            )
        )
        .scalars()
        .all()
    )
    wg_hit_note: dict[int, str] = {}

    if query_net is not None:
        readable_wgs = list((await db.execute(wg_base_stmt)).scalars().all())
        readable_wg_ids = {g.id for g in readable_wgs}
        readable_wg_by_id = {g.id: g for g in readable_wgs}

        scoped_pm_ids = set(
            (await db.execute(pm_base_stmt.with_only_columns(PortMapping.id))).scalars().all()
        )

        wl_conds = []
        if scoped_pm_ids:
            wl_conds.append(WhitelistEntry.port_mapping_id.in_(scoped_pm_ids))
        if readable_wg_ids:
            wl_conds.append(WhitelistEntry.whitelist_group_id.in_(readable_wg_ids))

        all_wl_entries = (
            list((await db.execute(select(WhitelistEntry).where(or_(*wl_conds)))).scalars().all())
            if wl_conds
            else []
        )
        matched_direct_pm_cidrs: dict[int, list[str]] = {}
        matched_wg_cidrs: dict[int, list[str]] = {}
        for we in all_wl_entries:
            if not cidr_matches_query(str(we.source_cidr), query_net):
                continue
            disp = format_display_cidr(str(we.source_cidr))
            if we.port_mapping_id is not None and we.port_mapping_id in scoped_pm_ids:
                matched_direct_pm_cidrs.setdefault(we.port_mapping_id, []).append(disp)
            elif we.whitelist_group_id is not None and we.whitelist_group_id in readable_wg_ids:
                matched_wg_cidrs.setdefault(we.whitelist_group_id, []).append(disp)

        if matched_wg_cidrs:
            existing_wg_ids = {g.id for g in wg_rows}
            for wgid, cidrs in matched_wg_cidrs.items():
                wg = readable_wg_by_id.get(wgid)
                if wg is None:
                    continue
                wg_hit_note[wg.id] = f"命中白名单 {', '.join(list(dict.fromkeys(cidrs))[:2])}"
                if wg.id not in existing_wg_ids and len(wg_rows) < limit_per_group:
                    wg_rows.append(wg)
                    existing_wg_ids.add(wg.id)

            if scoped_pm_ids:
                link_rows = (
                    await db.execute(
                        select(
                            PortMappingWhitelistGroup.port_mapping_id,
                            PortMappingWhitelistGroup.whitelist_group_id,
                        ).where(
                            PortMappingWhitelistGroup.port_mapping_id.in_(scoped_pm_ids),
                            PortMappingWhitelistGroup.whitelist_group_id.in_(
                                set(matched_wg_cidrs.keys())
                            ),
                        )
                    )
                ).all()
                for pmid, wgid in link_rows:
                    matched_direct_pm_cidrs.setdefault(pmid, []).extend(
                        matched_wg_cidrs.get(wgid, [])
                    )

        if matched_direct_pm_cidrs:
            existing_pm_ids = {p.id for p in pm_rows}
            extra_pms = list(
                (
                    await db.execute(
                        pm_base_stmt.where(PortMapping.id.in_(set(matched_direct_pm_cidrs.keys())))
                    )
                )
                .scalars()
                .all()
            )
            for pm in extra_pms:
                cidrs = list(dict.fromkeys(matched_direct_pm_cidrs[pm.id]))[:2]
                pm_hit_note[pm.id] = f"白名单命中 {', '.join(cidrs)}"
                if pm.id not in existing_pm_ids and len(pm_rows) < limit_per_group:
                    pm_rows.append(pm)
                    existing_pm_ids.add(pm.id)

    all_gids = (
        {r.group_id for r in ip_rows if r.group_id}
        | {r.group_id for r in url_rows if r.group_id}
        | {r.group_id for r in dev_rows if r.group_id}
        | {r.group_id for r in svc_rows if r.group_id}
        | {r.group_id for r in cl_rows if r.group_id}
        | {r.group_id for r in sub_rows if r.group_id}
        | {r.group_id for r in pm_rows if r.group_id}
        | {r.group_id for r in wg_rows if r.group_id}
        | {gid for _, _, gid in nic_rows if gid}
    )
    gnames = await load_group_names(db, all_gids)

    # Resolve NIC -> Device hostname for matched IPs
    ip_nic_ids = {r.nic_id for r in ip_rows if r.nic_id}
    ip_nic_map: dict[int, str] = {}
    if ip_nic_ids:
        for nid, nname, dhost in (
            await db.execute(
                select(NIC.id, NIC.name, Device.hostname)
                .join(Device, Device.id == NIC.device_id)
                .where(NIC.id.in_(ip_nic_ids))
            )
        ).all():
            ip_nic_map[nid] = f"{dhost}:{nname}"

    groups: list[SearchGroup] = []

    if ip_rows:
        groups.append(
            SearchGroup(
                entity_type="ip",
                label="IP 地址",
                items=[
                    SearchHit(
                        entity_type="ip",
                        id=r.id,
                        title=format_ip_str(r.ip_address),
                        subtitle=ip_nic_map.get(r.nic_id) if r.nic_id else (r.usage or "未绑定网卡"),
                        badge=r.ip_type.upper(),
                        status=r.status,
                        group_name=gnames.get(r.group_id) if r.group_id else None,
                    )
                    for r in ip_rows
                ],
            )
        )

    if url_rows:
        groups.append(
            SearchGroup(
                entity_type="url",
                label="URL 入口",
                items=[
                    SearchHit(
                        entity_type="url",
                        id=r.id,
                        title=r.name,
                        subtitle=r.full_url,
                        badge=r.access_type,
                        status=r.status,
                        group_name=gnames.get(r.group_id) if r.group_id else None,
                    )
                    for r in url_rows
                ],
            )
        )

    if dev_rows:
        groups.append(
            SearchGroup(
                entity_type="device",
                label="设备",
                items=[
                    SearchHit(
                        entity_type="device",
                        id=r.id,
                        title=r.hostname,
                        subtitle=r.spec_summary or r.rack_location or r.asset_code,
                        badge=r.device_type,
                        status=r.status,
                        group_name=gnames.get(r.group_id) if r.group_id else None,
                    )
                    for r in dev_rows
                ],
            )
        )

    if svc_rows:
        groups.append(
            SearchGroup(
                entity_type="service",
                label="服务",
                items=[
                    SearchHit(
                        entity_type="service",
                        id=r.id,
                        title=r.name,
                        subtitle=r.description or r.owner,
                        badge=r.env or r.service_type,
                        status=r.status,
                        group_name=gnames.get(r.group_id) if r.group_id else None,
                    )
                    for r in svc_rows
                ],
            )
        )

    if cl_rows:
        groups.append(
            SearchGroup(
                entity_type="cluster",
                label="集群",
                items=[
                    SearchHit(
                        entity_type="cluster",
                        id=r.id,
                        title=r.name,
                        subtitle=r.cluster_type or r.owner,
                        badge=r.env,
                        status=r.status,
                        group_name=gnames.get(r.group_id) if r.group_id else None,
                    )
                    for r in cl_rows
                ],
            )
        )

    if nic_rows:
        groups.append(
            SearchGroup(
                entity_type="nic",
                label="网卡",
                items=[
                    SearchHit(
                        entity_type="nic",
                        id=n.id,
                        title=f"{dhost}:{n.name}",
                        subtitle=str(n.mac_address) if n.mac_address else (n.switch_port or n.nic_type),
                        badge=f"VLAN {n.vlan_id}" if n.vlan_id else n.nic_type,
                        status=n.status,
                        group_name=gnames.get(dgid) if dgid else None,
                    )
                    for n, dhost, dgid in nic_rows
                ],
            )
        )

    if sub_rows:
        groups.append(
            SearchGroup(
                entity_type="subnet",
                label="网段 (IPAM)",
                items=[
                    SearchHit(
                        entity_type="subnet",
                        id=r.id,
                        title=str(r.cidr),
                        subtitle=r.name,
                        badge=f"VLAN {r.vlan_id}" if r.vlan_id else r.env,
                        status=r.status,
                        group_name=gnames.get(r.group_id) if r.group_id else None,
                    )
                    for r in sub_rows
                ],
            )
        )

    if pm_rows:
        groups.append(
            SearchGroup(
                entity_type="port_mapping",
                label="端口映射",
                items=[
                    SearchHit(
                        entity_type="port_mapping",
                        id=r.id,
                        title=r.name,
                        subtitle=(
                            f"{format_endpoint(normalize_endpoint_addr(r.public_ip_text), r.public_port_start, r.public_port_end)}"
                            f" -> {format_endpoint(normalize_endpoint_addr(r.private_ip_text), r.private_port_start, r.private_port_end)}"
                            + (f" · {pm_hit_note[r.id]}" if r.id in pm_hit_note else "")
                        ),
                        badge=r.protocol.upper(),
                        status=r.status,
                        group_name=gnames.get(r.group_id) if r.group_id else None,
                    )
                    for r in pm_rows
                ],
            )
        )

    if wg_rows:
        groups.append(
            SearchGroup(
                entity_type="whitelist_group",
                label="白名单地址组",
                items=[
                    SearchHit(
                        entity_type="whitelist_group",
                        id=r.id,
                        title=r.name,
                        subtitle=wg_hit_note.get(r.id) or r.description or r.code or "可复用白名单地址组",
                        badge="公共" if r.group_id is None else "分组私有",
                        status="active",
                        group_name=gnames.get(r.group_id) if r.group_id else None,
                    )
                    for r in wg_rows
                ],
            )
        )

    await attach_cluster_names(db, groups, scope)
    total = sum(len(g.items) for g in groups)
    return GlobalSearchOut(query=keyword, total=total, groups=groups)
