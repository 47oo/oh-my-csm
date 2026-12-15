"""Shared domain helpers for IPAM/CIDR, URL parsing, tag syncing, and cross-group summaries."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import AuthContext
from app.models.assets import NIC, Cluster, ClusterDevice, Device, IPAddress, Subnet
from app.models.system import EntityTag, NetworkZone, OpsGroup, Tag
from app.services.scope import ResolvedScope, apply_scope_filter

MAC_RE = re.compile(r"^([0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}$")
MAX_MATRIX_HOSTS = 4096  # <= /20 for IPv4


def normalize_cidr(raw_cidr: str) -> str:
    try:
        net = ipaddress.ip_network(raw_cidr.strip(), strict=False)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"无效的 CIDR 网段格式: {raw_cidr}",
        ) from exc
    return str(net)


def normalize_ip(raw_ip: str) -> str:
    try:
        addr = ipaddress.ip_address(raw_ip.strip().split("/")[0])
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"无效的 IP 地址格式: {raw_ip}",
        ) from exc
    return str(addr)


def normalize_mac(raw_mac: str | None) -> str | None:
    if raw_mac is None or not raw_mac.strip():
        return None
    cleaned = raw_mac.strip().lower().replace("-", ":")
    if not MAC_RE.match(cleaned):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"无效的 MAC 地址格式（示例 aa:bb:cc:dd:ee:ff）: {raw_mac}",
        )
    return cleaned


def parse_full_url(full_url: str) -> dict[str, Any]:
    raw = full_url.strip()
    if "://" not in raw:
        raw = f"https://{raw}"
    try:
        parsed = urlsplit(raw)
        if not parsed.hostname:
            raise ValueError("缺少域名/主机名")
        port = parsed.port
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"无效的 URL: {full_url}") from exc
    protocol = (parsed.scheme or "https").lower()
    return {
        "full_url": raw,
        "protocol": protocol,
        "domain": parsed.hostname.lower(),
        "port": port,
        "path": parsed.path or "/",
        "is_https": protocol in {"https", "wss"},
    }



def subnet_capacity(cidr_str: str) -> int:
    net = ipaddress.ip_network(cidr_str, strict=False)
    if net.version == 4 and net.prefixlen <= 30:
        return max(net.num_addresses - 2, 0)
    return int(net.num_addresses)


async def get_default_zone_id(db: AsyncSession) -> int:
    zone = (
        await db.execute(
            select(NetworkZone).where(
                NetworkZone.is_default.is_(True),
                NetworkZone.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if zone is None:
        zone = (
            await db.execute(
                select(NetworkZone)
                .where(NetworkZone.deleted_at.is_(None))
                .order_by(NetworkZone.id.asc())
            )
        ).scalars().first()
    if zone is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="未配置可用网络域")
    return zone.id


async def match_subnet_for_ip(
    db: AsyncSession,
    network_zone_id: int,
    ip_str: str,
) -> Subnet | None:
    """Longest-prefix-match (LPM) subnet lookup within the same network zone."""
    addr = ipaddress.ip_address(ip_str)
    subnets = list(
        (
            await db.execute(
                select(Subnet).where(
                    Subnet.network_zone_id == network_zone_id,
                    Subnet.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    best_subnet: Subnet | None = None
    best_prefix = -1
    for sub in subnets:
        net = ipaddress.ip_network(str(sub.cidr), strict=False)
        if net.version == addr.version and addr in net and net.prefixlen > best_prefix:
            best_prefix = net.prefixlen
            best_subnet = sub
    return best_subnet


def validate_ip_in_subnet(ip_str: str, cidr_str: str) -> None:
    addr = ipaddress.ip_address(ip_str)
    net = ipaddress.ip_network(cidr_str, strict=False)
    if addr.version != net.version or addr not in net:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"IP 地址 {ip_str} 不在所选网段 {cidr_str} 范围内",
        )


def find_next_free_ip(subnet: Subnet, existing_ips: set[str]) -> str | None:
    net = ipaddress.ip_network(str(subnet.cidr), strict=False)
    gateway = str(subnet.gateway).split("/")[0] if subnet.gateway else None
    iterator = net.hosts() if (net.version == 4 and net.prefixlen <= 30) else iter(net)
    for addr in iterator:
        text = str(addr)
        if text == gateway:
            continue
        if text not in existing_ips:
            return text
    return None


def can_render_ip_matrix(cidr_str: str) -> bool:
    net = ipaddress.ip_network(cidr_str, strict=False)
    return net.version == 4 and net.num_addresses <= MAX_MATRIX_HOSTS


async def load_group_names(db: AsyncSession, group_ids: set[int]) -> dict[int, str]:
    if not group_ids:
        return {}
    rows = (
        await db.execute(select(OpsGroup.id, OpsGroup.name).where(OpsGroup.id.in_(group_ids)))
    ).all()
    return {gid: name for gid, name in rows}


async def load_zone_names(db: AsyncSession, zone_ids: set[int]) -> dict[int, str]:
    if not zone_ids:
        return {}
    rows = (
        await db.execute(select(NetworkZone.id, NetworkZone.name).where(NetworkZone.id.in_(zone_ids)))
    ).all()
    return {zid: name for zid, name in rows}


async def load_entity_tags(
    db: AsyncSession,
    target_type: str,
    target_ids: list[int],
) -> dict[int, list[dict[str, Any]]]:
    if not target_ids:
        return {}
    stmt = (
        select(EntityTag.target_id, Tag.id, Tag.name, Tag.color)
        .join(Tag, Tag.id == EntityTag.tag_id)
        .where(
            EntityTag.target_type == target_type,
            EntityTag.target_id.in_(target_ids),
        )
        .order_by(Tag.name.asc())
    )
    mapping: dict[int, list[dict[str, Any]]] = {tid: [] for tid in target_ids}
    for tid, tag_id, tag_name, tag_color in (await db.execute(stmt)).all():
        mapping.setdefault(tid, []).append({"id": tag_id, "name": tag_name, "color": tag_color})
    return mapping


async def sync_entity_tags(
    db: AsyncSession,
    target_type: str,
    target_id: int,
    tag_ids: list[int] | None,
) -> None:
    if tag_ids is None:
        return
    await db.execute(
        delete(EntityTag).where(
            EntityTag.target_type == target_type,
            EntityTag.target_id == target_id,
        )
    )
    unique_ids = sorted(set(tag_ids))
    if unique_ids:
        existing_ids = set(
            (await db.execute(select(Tag.id).where(Tag.id.in_(unique_ids)))).scalars().all()
        )
        missing = set(unique_ids) - existing_ids
        if missing:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"标签 ID 不存在: {sorted(missing)}",
            )
        for tid in unique_ids:
            db.add(EntityTag(target_type=target_type, target_id=target_id, tag_id=tid))
    await db.flush()


def is_cross_group_restricted(auth: AuthContext, group_id: int | None) -> bool:
    """True when an asset belongs to a group outside the current user's read scope."""
    if group_id is None:
        return False
    return not auth.has_permission_in_group("asset:read", group_id)


def format_ip_str(value: Any) -> str:
    return str(value).split("/")[0] if value is not None else ""


async def get_subnet_ip_map(db: AsyncSession, subnet_id: int) -> dict[str, IPAddress]:
    rows = list(
        (
            await db.execute(
                select(IPAddress).where(
                    IPAddress.subnet_id == subnet_id,
                    IPAddress.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    return {format_ip_str(r.ip_address): r for r in rows}


async def get_zone_subnet_ip_map(db: AsyncSession, subnet: Subnet) -> dict[str, IPAddress]:
    """Return all active IPs in the same network zone that belong to or fall within subnet.cidr."""
    net = ipaddress.ip_network(str(subnet.cidr), strict=False)
    rows = list(
        (
            await db.execute(
                select(IPAddress).where(
                    IPAddress.network_zone_id == subnet.network_zone_id,
                    IPAddress.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    result: dict[str, IPAddress] = {}
    for row in rows:
        ip_text = format_ip_str(row.ip_address)
        if row.subnet_id == subnet.id:
            result[ip_text] = row
            continue
        try:
            addr = ipaddress.ip_address(ip_text)
        except ValueError:
            continue
        if addr.version == net.version and addr in net:
            result[ip_text] = row
    return result


async def validate_nic_parent(db: AsyncSession, nic_id: int, parent_id: int | None, device_id: int) -> None:
    seen = {nic_id}
    while parent_id is not None:
        if parent_id in seen:
            raise HTTPException(status_code=400, detail="父网卡关系不能形成环")
        seen.add(parent_id)
        parent = await db.get(NIC, parent_id)
        if parent is None or parent.deleted_at is not None or parent.device_id != device_id:
            raise HTTPException(status_code=400, detail="父网卡必须属于同一台设备且存在")
        parent_id = parent.parent_nic_id


def require_device_group_change(
    auth: AuthContext, current_group: int | None, target_group: int | None
) -> None:
    if current_group != target_group:
        auth.require_group_permission("asset:write", current_group)
        auth.require_group_permission("asset:write", target_group)


async def has_cluster_hostname_conflict(
    db: AsyncSession,
    hostname: str,
    cluster_ids: Iterable[int],
    *,
    exclude_device_id: int | None = None,
) -> bool:
    """Serialize membership changes before checking the active hostname in each cluster."""
    cids = sorted({int(c) for c in cluster_ids if c is not None})
    cleaned_host = hostname.strip()
    if not cleaned_host or not cids:
        return False
    # Lock in a consistent order. A separate SELECT sees the winning transaction's
    # committed membership after waiting for its lock under PostgreSQL READ COMMITTED.
    await db.execute(
        select(Cluster.id).where(Cluster.id.in_(cids)).order_by(Cluster.id).with_for_update()
    )
    stmt = (
        select(Cluster.id)
        .join(ClusterDevice, ClusterDevice.cluster_id == Cluster.id)
        .join(Device, Device.id == ClusterDevice.device_id)
        .where(
            ClusterDevice.cluster_id.in_(cids),
            Cluster.deleted_at.is_(None),
            Device.deleted_at.is_(None),
            Device.hostname == cleaned_host,
        )
    )
    if exclude_device_id is not None:
        stmt = stmt.where(Device.id != exclude_device_id)
    return (await db.execute(stmt.limit(1))).scalar_one_or_none() is not None


async def ensure_cluster_hostname_unique(
    db: AsyncSession,
    hostname: str,
    cluster_ids: Iterable[int],
    *,
    exclude_device_id: int | None = None,
) -> None:
    if await has_cluster_hostname_conflict(
        db, hostname, cluster_ids, exclude_device_id=exclude_device_id
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"目标集群中已存在同名设备 '{hostname.strip()}'（同一集群内主机名必须唯一）",
        )


async def load_device_cluster_labels(
    db: AsyncSession,
    device_ids: Iterable[int],
) -> tuple[dict[int, list[int]], dict[int, list[str]]]:
    """Load active cluster IDs and display labels for devices, disambiguating same-name clusters by env."""
    ids = sorted({int(did) for did in device_ids if did is not None})
    if not ids:
        return {}, {}
    rows = (
        await db.execute(
            select(ClusterDevice.device_id, Cluster.id, Cluster.name, Cluster.env)
            .join(Cluster, Cluster.id == ClusterDevice.cluster_id)
            .where(ClusterDevice.device_id.in_(ids), Cluster.deleted_at.is_(None))
            .order_by(Cluster.name.asc(), Cluster.env.asc().nullsfirst(), Cluster.id.asc())
        )
    ).all()
    if not rows:
        return {did: [] for did in ids}, {did: [] for did in ids}

    names = {cname for _, _, cname, _ in rows}
    ambiguous_names = set(
        (
            await db.execute(
                select(Cluster.name)
                .where(Cluster.deleted_at.is_(None), Cluster.name.in_(names))
                .group_by(Cluster.name)
                .having(func.count() > 1)
            )
        )
        .scalars()
        .all()
    )

    cl_id_map: dict[int, list[int]] = {did: [] for did in ids}
    cl_label_map: dict[int, list[str]] = {did: [] for did in ids}
    for did, cid, cname, cenv in rows:
        cl_id_map.setdefault(did, []).append(cid)
        label = f"{cname} ({cenv or '未设置环境'})" if cname in ambiguous_names else cname
        cl_label_map.setdefault(did, []).append(label)
    return cl_id_map, cl_label_map


async def find_duplicate_hostname_alerts(
    db: AsyncSession,
    scope: ResolvedScope,
    *,
    limit: int = 10,
) -> list[tuple[str, int]]:
    """Return duplicate hostnames within read scope.

    Same hostname across disjoint active clusters is NOT a duplicate.
    A hostname is flagged when >= 2 readable active devices share it AND either:
    - at least one of them is not bound to any active cluster (unclustered), or
    - two of them share an active cluster (e.g. historical dirty data).
    Count reports the total readable active devices with that hostname.
    """
    dev_scoped = apply_scope_filter(
        select(Device.id, Device.hostname).where(Device.deleted_at.is_(None)),
        Device,
        "device",
        scope,
    ).subquery()

    dup_hostnames_subq = (
        select(dev_scoped.c.hostname)
        .group_by(dev_scoped.c.hostname)
        .having(func.count() > 1)
        .subquery()
    )
    candidate_rows = (
        await db.execute(
            select(dev_scoped.c.id, dev_scoped.c.hostname).where(
                dev_scoped.c.hostname.in_(select(dup_hostnames_subq.c.hostname))
            )
        )
    ).all()
    if not candidate_rows:
        return []

    cand_ids = [did for did, _ in candidate_rows]
    link_rows = (
        await db.execute(
            select(ClusterDevice.device_id, ClusterDevice.cluster_id)
            .join(Cluster, Cluster.id == ClusterDevice.cluster_id)
            .where(
                ClusterDevice.device_id.in_(cand_ids),
                Cluster.deleted_at.is_(None),
            )
        )
    ).all()
    clusters_by_dev: dict[int, set[int]] = {}
    for did, cid in link_rows:
        clusters_by_dev.setdefault(did, set()).add(cid)

    devices_by_host: dict[str, list[int]] = {}
    for did, host in candidate_rows:
        devices_by_host.setdefault(host, []).append(did)

    alerts: list[tuple[str, int]] = []
    for host, dev_ids in devices_by_host.items():
        if len(dev_ids) < 2:
            continue
        has_unclustered = False
        has_shared_cluster = False
        seen_clusters: set[int] = set()
        for did in dev_ids:
            cids = clusters_by_dev.get(did, set())
            if not cids:
                has_unclustered = True
            elif seen_clusters & cids:
                has_shared_cluster = True
            seen_clusters.update(cids)
        if has_unclustered or has_shared_cluster:
            alerts.append((host, len(dev_ids)))

    alerts.sort(key=lambda item: (-item[1], item[0]))
    return alerts[:limit]


async def build_duplicate_hostname_warning(
    db: AsyncSession,
    hostname: str,
    target_cluster_ids: Iterable[int],
    *,
    scope: ResolvedScope,
    exclude_device_id: int | None = None,
) -> str | None:
    """Return a non-blocking duplicate warning only under the cluster-scoped duplicate rule.

    - Same hostname in disjoint active clusters -> None (not a duplicate).
    - Target device is unclustered and any readable same-hostname device exists -> warn.
    - Target device is clustered and any readable unclustered same-hostname device exists -> warn.
    """
    host = hostname.strip()
    if not host:
        return None
    target_cids = {int(cid) for cid in target_cluster_ids if cid is not None}

    stmt = apply_scope_filter(
        select(Device.id).where(Device.hostname == host, Device.deleted_at.is_(None)),
        Device,
        "device",
        scope,
    )
    if exclude_device_id is not None:
        stmt = stmt.where(Device.id != exclude_device_id)
    other_ids = list((await db.execute(stmt)).scalars().all())
    if not other_ids:
        return None

    if not target_cids:
        return (
            f"当前设备未关联集群，且已存在 {len(other_ids)} 台同名主机 '{host}'，"
            "建议绑定所属集群以区分（不同集群同名不算重名）"
        )

    link_rows = (
        await db.execute(
            select(ClusterDevice.device_id, ClusterDevice.cluster_id)
            .join(Cluster, Cluster.id == ClusterDevice.cluster_id)
            .where(
                ClusterDevice.device_id.in_(other_ids),
                Cluster.deleted_at.is_(None),
            )
        )
    ).all()
    other_clusters: dict[int, set[int]] = {}
    for did, cid in link_rows:
        other_clusters.setdefault(did, set()).add(cid)

    unclustered_cnt = sum(1 for did in other_ids if not other_clusters.get(did))
    if unclustered_cnt > 0:
        return (
            f"存在 {unclustered_cnt} 台未关联集群的同名主机 '{host}'，"
            "建议为游离设备绑定所属集群以消除重名提醒"
        )
    return None
