"""Enhanced Dashboard summary endpoint with top subnet utilization, SSL expiry, incomplete & duplicate alerts."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.permissions import AuthContext, get_current_auth
from app.core.security import utc_now
from app.models.assets import NIC, Cluster, Device, IPAddress, Service, Subnet, UrlEntry
from app.models.audit import AuditLog
from app.models.auth import Role, User
from app.models.port_mappings import (
    PortMapping,
    WhitelistGroup,
)
from app.models.system import DictItem, NetworkZone, OpsGroup, Tag
from app.schemas.m3 import (
    DashboardEnhancedOut,
    DuplicateHostnameAlert,
    ExpiringUrlAlert,
    PortMappingRiskAlert,
    TopSubnetAlert,
)
from app.schemas.system import AuditLogOut
from app.services.assets import find_duplicate_hostname_alerts, subnet_capacity
from app.services.port_mappings import (
    RISK_FLAG_LABELS,
    apply_whitelist_group_read_filter,
    evaluate_mapping_risks,
    format_endpoint,
    load_mapping_whitelist_context,
    normalize_endpoint_addr,
    risk_counts,
    standalone_group_risks,
)
from app.services.scope import (
    ResolvedScope,
    apply_audit_scope_filter,
    apply_scope_filter,
    resolve_scope,
)

router = APIRouter(prefix="/dashboard", tags=["总览看板"])


async def _scoped_count(
    db: AsyncSession, scope: ResolvedScope, model: type, entity_type: str
) -> int:
    stmt = apply_scope_filter(select(model).where(model.deleted_at.is_(None)), model, entity_type, scope)
    return int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())


@router.get("/summary", response_model=DashboardEnhancedOut)
async def get_dashboard_summary(
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_db),
) -> DashboardEnhancedOut:
    scope = await resolve_scope(db, auth, "asset:read")

    group_stmt = select(func.count()).select_from(OpsGroup).where(OpsGroup.deleted_at.is_(None))
    if not auth.has_global_permission("system:manage") and not auth.has_global_permission("asset:read"):
        group_count = len(set(auth.group_permissions.keys()))
    else:
        group_count = int((await db.execute(group_stmt)).scalar_one())

    nic_stmt = (
        select(NIC)
        .join(Device, Device.id == NIC.device_id)
        .where(NIC.deleted_at.is_(None), Device.deleted_at.is_(None))
    )
    nic_stmt = apply_scope_filter(nic_stmt, Device, "device", scope)
    nic_count = int((await db.execute(select(func.count()).select_from(nic_stmt.subquery()))).scalar_one())

    wg_stmt = apply_whitelist_group_read_filter(
        select(WhitelistGroup).where(WhitelistGroup.deleted_at.is_(None)), auth
    )
    wg_count = int((await db.execute(select(func.count()).select_from(wg_stmt.subquery()))).scalar_one())

    counts = {
        "clusters": await _scoped_count(db, scope, Cluster, "cluster"),
        "devices": await _scoped_count(db, scope, Device, "device"),
        "nics": nic_count,
        "subnets": await _scoped_count(db, scope, Subnet, "subnet"),
        "ips": await _scoped_count(db, scope, IPAddress, "ip"),
        "services": await _scoped_count(db, scope, Service, "service"),
        "urls": await _scoped_count(db, scope, UrlEntry, "url"),
        "port_mappings": await _scoped_count(db, scope, PortMapping, "port_mapping"),
        "whitelist_groups": wg_count,
        "groups": group_count,
        "users": int(
            (await db.execute(select(func.count()).select_from(User).where(User.deleted_at.is_(None)))).scalar_one()
        ),
        "roles": int((await db.execute(select(func.count()).select_from(Role))).scalar_one()),
        "network_zones": int(
            (
                await db.execute(
                    select(func.count()).select_from(NetworkZone).where(NetworkZone.deleted_at.is_(None))
                )
            ).scalar_one()
        ),
        "dicts": int((await db.execute(select(func.count()).select_from(DictItem))).scalar_one()),
        "tags": int((await db.execute(select(func.count()).select_from(Tag))).scalar_one()),
    }

    # 1. Top 5 Subnets by utilization
    subnets = list(
        (
            await db.execute(
                apply_scope_filter(
                    select(Subnet).where(Subnet.deleted_at.is_(None)), Subnet, "subnet", scope
                )
            )
        )
        .scalars()
        .all()
    )
    top_subnets: list[TopSubnetAlert] = []
    if subnets:
        sub_ids = [s.id for s in subnets]
        used_map = dict(
            (
                await db.execute(
                    select(IPAddress.subnet_id, func.count())
                    .where(
                        IPAddress.subnet_id.in_(sub_ids),
                        IPAddress.deleted_at.is_(None),
                        IPAddress.status != "free",
                    )
                    .group_by(IPAddress.subnet_id)
                )
            ).all()
        )
        for s in subnets:
            cap = subnet_capacity(str(s.cidr))
            used = int(used_map.get(s.id, 0))
            pct = round((used / cap) * 100, 1) if cap > 0 else 0.0
            top_subnets.append(
                TopSubnetAlert(
                    id=s.id,
                    name=s.name,
                    cidr=str(s.cidr),
                    allocated_count=used,
                    total_capacity=cap,
                    utilization_pct=min(pct, 100.0),
                )
            )
        top_subnets.sort(key=lambda x: (x.utilization_pct, x.allocated_count), reverse=True)
        top_subnets = top_subnets[:5]

    # 2. Expiring HTTPS URLs (expired or <= 30 days)
    now = utc_now()
    cutoff = now + timedelta(days=30)
    exp_stmt = apply_scope_filter(
        select(UrlEntry).where(
            UrlEntry.deleted_at.is_(None),
            UrlEntry.ssl_expires_at.is_not(None),
            UrlEntry.ssl_expires_at <= cutoff,
        ),
        UrlEntry,
        "url",
        scope,
    ).order_by(UrlEntry.ssl_expires_at.asc()).limit(10)
    exp_rows = list((await db.execute(exp_stmt)).scalars().all())
    expiring_urls: list[ExpiringUrlAlert] = []
    for u in exp_rows:
        exp_dt = u.ssl_expires_at
        if exp_dt is None:
            continue
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=now.tzinfo)
        days_left = int((exp_dt - now).total_seconds() // 86400)
        expiring_urls.append(
            ExpiringUrlAlert(
                id=u.id,
                name=u.name,
                domain=u.domain,
                full_url=u.full_url,
                ssl_expires_at=exp_dt,
                days_remaining=days_left,
            )
        )

    # 3. Incomplete asset counts (for gradual completion tracking)
    urls_no_svc = int(
        (
            await db.execute(
                select(func.count()).select_from(
                    apply_scope_filter(
                        select(UrlEntry).where(
                            UrlEntry.deleted_at.is_(None), UrlEntry.service_id.is_(None)
                        ),
                        UrlEntry,
                        "url",
                        scope,
                    ).subquery()
                )
            )
        ).scalar_one()
    )
    host_ips_no_nic = int(
        (
            await db.execute(
                select(func.count()).select_from(
                    apply_scope_filter(
                        select(IPAddress).where(
                            IPAddress.deleted_at.is_(None),
                            IPAddress.ip_type == "host",
                            IPAddress.nic_id.is_(None),
                        ),
                        IPAddress,
                        "ip",
                        scope,
                    ).subquery()
                )
            )
        ).scalar_one()
    )
    devices_no_group = int(
        (
            await db.execute(
                select(func.count()).select_from(
                    apply_scope_filter(
                        select(Device).where(
                            Device.deleted_at.is_(None), Device.group_id.is_(None)
                        ),
                        Device,
                        "device",
                        scope,
                    ).subquery()
                )
            )
        ).scalar_one()
    )
    incomplete_counts = {
        "urls_without_service": urls_no_svc,
        "host_ips_without_nic": host_ips_no_nic,
        "devices_without_group": devices_no_group,
    }

    # 4. Duplicate hostnames alert (same hostname across disjoint clusters is NOT duplicate)
    dup_rows = await find_duplicate_hostname_alerts(db, scope, limit=10)
    duplicate_hostnames = [
        DuplicateHostnameAlert(hostname=h, count=int(c)) for h, c in dup_rows
    ]

    # 4.5 Port mapping & whitelist risk alerts (mappings + standalone unattached whitelist groups)
    pm_rows = list(
        (
            await db.execute(
                apply_scope_filter(
                    select(PortMapping).where(
                        PortMapping.deleted_at.is_(None), PortMapping.status != "disabled"
                    ),
                    PortMapping,
                    "port_mapping",
                    scope,
                ).order_by(PortMapping.id.desc())
            )
        )
        .scalars()
        .all()
    )
    port_mapping_risks: list[PortMappingRiskAlert] = []
    if pm_rows:
        direct_by_pm, groups_by_pm = await load_mapping_whitelist_context(
            db, [pm.id for pm in pm_rows], auth
        )
        pub_ip_ids = {p.public_ip_id for p in pm_rows if p.public_ip_id is not None}
        pub_ip_map: dict[int, str] = {}
        if pub_ip_ids:
            pub_ip_map = {
                iid: str(addr)
                for iid, addr in (
                    await db.execute(
                        select(IPAddress.id, IPAddress.ip_address).where(
                            IPAddress.id.in_(pub_ip_ids), IPAddress.deleted_at.is_(None)
                        )
                    )
                ).all()
            }

        for pm in pm_rows:
            risk = evaluate_mapping_risks(
                pm, direct_by_pm.get(pm.id, []), groups_by_pm.get(pm.id, []), now=now, auth=auth
            )
            if risk.risk_flags:
                pub_addr = normalize_endpoint_addr(
                    pub_ip_map.get(pm.public_ip_id) if pm.public_ip_id else pm.public_ip_text
                )
                port_mapping_risks.append(
                    PortMappingRiskAlert(
                        entity_type="port_mapping",
                        id=pm.id,
                        name=pm.name,
                        public_endpoint=format_endpoint(
                            pub_addr, pm.public_port_start, pm.public_port_end
                        ),
                        protocol=pm.protocol,
                        access_policy=pm.access_policy,
                        risk_flags=risk.risk_flags,
                        risk_summary=risk.risk_summary,
                        expires_at=pm.expires_at,
                    )
                )

    standalone = await standalone_group_risks(db, auth, scope, now)
    for wg, flags in standalone:
        port_mapping_risks.append(
            PortMappingRiskAlert(
                entity_type="whitelist_group",
                id=wg.id,
                name=wg.name,
                public_endpoint="独立白名单地址组",
                protocol="group",
                access_policy="whitelist_only",
                risk_flags=flags,
                risk_summary="；".join(RISK_FLAG_LABELS[f] for f in flags),
            )
        )
    port_mapping_risk_counts = risk_counts(alert.risk_flags for alert in port_mapping_risks)
    port_mapping_risks = port_mapping_risks[:15]

    # 5. Recent scoped audits (actor ∪ group ∪ cluster-penetrated)
    audit_stmt = select(AuditLog)
    if not auth.has_global_permission("audit:read"):
        audit_scope = await resolve_scope(db, auth, "audit:read")
        audit_stmt = apply_audit_scope_filter(audit_stmt, auth, audit_scope)

    recent_audits = list(
        (
            await db.execute(
                audit_stmt.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(10)
            )
        )
        .scalars()
        .all()
    )

    return DashboardEnhancedOut(
        counts=counts,
        top_subnets=top_subnets,
        expiring_urls=expiring_urls,
        incomplete_counts=incomplete_counts,
        duplicate_hostnames=duplicate_hostnames,
        port_mapping_risk_counts=port_mapping_risk_counts,
        standalone_group_risk_counts=risk_counts(flags for _, flags in standalone),
        port_mapping_risks=port_mapping_risks,
        recent_audits=[AuditLogOut.model_validate(a) for a in recent_audits],
    )
