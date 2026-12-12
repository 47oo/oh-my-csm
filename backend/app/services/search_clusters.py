"""Resolve visible cluster names for a page of global search hits."""

from __future__ import annotations

from sqlalchemy import literal, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.assets import (
    NIC,
    Cluster,
    ClusterDevice,
    Device,
    IPAddress,
    IPVIPBinding,
    Service,
    ServiceEndpoint,
    UrlEntry,
)
from app.schemas.m3 import SearchCluster, SearchGroup
from app.services.scope import ResolvedScope, apply_scope_filter


async def attach_cluster_names(
    db: AsyncSession, groups: list[SearchGroup], scope: ResolvedScope
) -> None:
    hits = {
        (hit.entity_type, hit.id): hit
        for group in groups
        for hit in group.items
        if hit.entity_type != "cluster"
    }
    if not hits:
        return

    # Carry the original hit key through each relationship. Start from the limited
    # search results so a shared subnet does not require a query per IP.
    ids = {g.entity_type: [h.id for h in g.items] for g in groups}

    def matches(kind, key, target):
        return select(
            literal(kind).label("kind"), key.label("hit_id"), target.label("target")
        ).where(key.in_(ids.get(kind, [])), target.is_not(None))

    def follow(source, key, target):
        return (
            select(source.c.kind, source.c.hit_id, target.label("target"))
            .select_from(source)
            .join(key.class_, key == source.c.target)
            .where(target.is_not(None))
        )

    ips = union_all(
        matches("ip", IPAddress.id, IPAddress.id),
        matches("subnet", IPAddress.subnet_id, IPAddress.id).where(IPAddress.deleted_at.is_(None)),
        matches("url", UrlEntry.id, UrlEntry.entry_ip_id),
    ).cte("hit_ips")

    vip = IPVIPBinding
    services = union_all(
        matches("service", Service.id, Service.id),
        matches("url", UrlEntry.id, UrlEntry.service_id),
        follow(ips, vip.ip_id, vip.target_id).where(vip.target_type == "service"),
    ).cte("hit_services")

    # Match the read scope's one-hop endpoint expansion. An endpoint IP
    # inherits that endpoint's cluster/device, not all other endpoints of the service.
    ep = ServiceEndpoint
    endpoints = union_all(
        follow(services, ep.service_id, ep.id),
        follow(ips, ep.ip_id, ep.id),
    ).cte("hit_endpoints")
    active_endpoints = (
        select(endpoints.c.kind, endpoints.c.hit_id, ep.cluster_id, ep.device_id, ep.ip_id)
        .join(ep, ep.id == endpoints.c.target)
        .join(Service, Service.id == ep.service_id)
        .where(Service.deleted_at.is_(None))
        .cte("active_endpoints")
    )
    e = active_endpoints.c
    all_ips = union_all(
        select(ips),
        select(e.kind, e.hit_id, e.ip_id).where(e.ip_id.is_not(None)),
    ).cte("all_hit_ips")
    active_ips = (
        select(all_ips.c.kind, all_ips.c.hit_id, IPAddress.id.label("target"), IPAddress.nic_id)
        .join(IPAddress, IPAddress.id == all_ips.c.target)
        .where(IPAddress.deleted_at.is_(None))
        .cte("active_ips")
    )
    nics = union_all(
        matches("nic", NIC.id, NIC.id),
        select(active_ips.c.kind, active_ips.c.hit_id, active_ips.c.nic_id),
        follow(active_ips, vip.ip_id, vip.target_id).where(vip.target_type == "nic"),
    ).cte("hit_nics")
    devices = union_all(
        matches("device", Device.id, Device.id),
        follow(nics, NIC.id, NIC.device_id).where(NIC.deleted_at.is_(None)),
        select(e.kind, e.hit_id, e.device_id),
    ).cte("hit_devices")

    clusters = union_all(
        follow(devices, ClusterDevice.device_id, ClusterDevice.cluster_id)
        .join(Device, Device.id == ClusterDevice.device_id)
        .where(Device.deleted_at.is_(None)),
        follow(active_ips, vip.ip_id, vip.target_id).where(vip.target_type == "cluster"),
        select(e.kind, e.hit_id, e.cluster_id),
    ).cte("hit_clusters")
    stmt = (
        select(clusters.c.kind, clusters.c.hit_id, Cluster.id, Cluster.name, Cluster.env)
        .join(Cluster, Cluster.id == clusters.c.target)
        .where(Cluster.deleted_at.is_(None))
        .distinct()
        .order_by(Cluster.name, Cluster.env, Cluster.id)
    )
    rows = await db.execute(apply_scope_filter(stmt, Cluster, "cluster", scope))
    for kind, hit_id, cluster_id, name, env in rows:
        hits[kind, hit_id].clusters.append(SearchCluster(id=cluster_id, name=name, env=env))
