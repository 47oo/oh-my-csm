"""Reusable Whitelist Group endpoints."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.permissions import AuthContext, get_current_auth
from app.core.security import utc_now
from app.models.assets import IPAddress
from app.models.port_mappings import (
    PortMapping,
    PortMappingWhitelistGroup,
    WhitelistEntry,
    WhitelistGroup,
)
from app.schemas.assets import RelatedEntityCard
from app.schemas.common import MessageResponse
from app.schemas.port_mappings import (
    RiskFilter,
    WhitelistGroupCreate,
    WhitelistGroupDetailOut,
    WhitelistGroupOut,
    WhitelistGroupPageOut,
    WhitelistGroupUpdate,
)
from app.schemas.system import AuditLogOut
from app.services.assets import (
    load_group_names,
)
from app.services.audit import record_audit
from app.services.port_mappings import (
    EXPIRING_SOON_DAYS,
    apply_whitelist_group_read_filter,
    can_read_whitelist_group,
    cidr_matches_query,
    ensure_utc,
    ensure_whitelist_group_name_unique,
    entry_audit_dict,
    format_endpoint,
    is_wildcard_cidr,
    normalize_endpoint_addr,
    parse_query_network,
    recent_mapping_audits,
    require_whitelist_group_write_permission,
    risk_counts,
    serialize_whitelist_entry,
    standalone_group_risks,
    validate_whitelist_entries,
)
from app.services.scope import (
    is_card_restricted,
    resolve_scope,
)

router = APIRouter(prefix="/whitelist-groups", tags=["白名单地址组"])


def _wg_audit_snapshot(wg: WhitelistGroup, entries: list[WhitelistEntry]) -> dict[str, Any]:
    return {
        "name": wg.name,
        "group_id": wg.group_id,
        "code": wg.code,
        "owner": wg.owner,
        "description": wg.description,
        "extra_attrs": wg.extra_attrs or {},
        "entries": [entry_audit_dict(e) for e in entries],
    }


# ---------------- Serialization helpers ----------------


async def _serialize_whitelist_groups(
    db: AsyncSession,
    groups: list[WhitelistGroup],
    *,
    now: datetime | None = None,
) -> list[WhitelistGroupOut]:
    if not groups:
        return []
    now_ts = now or datetime.now(timezone.utc)
    soon_cutoff = now_ts + timedelta(days=EXPIRING_SOON_DAYS)
    wg_ids = [g.id for g in groups]

    group_names = await load_group_names(db, {g.group_id for g in groups})
    entry_rows = list(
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
    entries_by_wg: dict[int, list[WhitelistEntry]] = {}
    for e in entry_rows:
        if e.whitelist_group_id is not None:
            entries_by_wg.setdefault(e.whitelist_group_id, []).append(e)

    usage_rows = (
        await db.execute(
            select(
                PortMappingWhitelistGroup.whitelist_group_id,
                PortMappingWhitelistGroup.port_mapping_id,
            )
            .join(PortMapping, PortMapping.id == PortMappingWhitelistGroup.port_mapping_id)
            .where(
                PortMappingWhitelistGroup.whitelist_group_id.in_(wg_ids),
                PortMapping.deleted_at.is_(None),
            )
        )
    ).all()
    usage_count: dict[int, int] = {}
    for wgid, _ in usage_rows:
        usage_count[wgid] = usage_count.get(wgid, 0) + 1

    out: list[WhitelistGroupOut] = []
    for g in groups:
        raw_entries = entries_by_wg.get(g.id, [])
        ser_entries = [serialize_whitelist_entry(e, now_ts) for e in raw_entries]
        active_cnt = 0
        has_wildcard = False
        expired_cnt = 0
        expiring_soon_cnt = 0
        for e in raw_entries:
            exp = ensure_utc(e.expires_at)
            is_exp = exp is not None and exp <= now_ts
            is_soon = exp is not None and now_ts < exp <= soon_cutoff
            if e.is_enabled:
                if is_exp:
                    expired_cnt += 1
                else:
                    active_cnt += 1
                    if is_wildcard_cidr(str(e.source_cidr)):
                        has_wildcard = True
                    if is_soon:
                        expiring_soon_cnt += 1
        out.append(
            WhitelistGroupOut(
                id=g.id,
                group_id=g.group_id,
                group_name=group_names.get(g.group_id) if g.group_id else None,
                is_public=g.group_id is None,
                name=g.name,
                code=g.code,
                owner=g.owner,
                description=g.description,
                extra_attrs=g.extra_attrs or {},
                entry_count=len(raw_entries),
                active_entry_count=active_cnt,
                mapping_count=usage_count.get(g.id, 0),
                has_wildcard_any=has_wildcard,
                expired_entry_count=expired_cnt,
                expiring_soon_entry_count=expiring_soon_cnt,
                entries=ser_entries,
                created_at=g.created_at,
                updated_at=g.updated_at,
            )
        )
    return out


@router.get("", response_model=WhitelistGroupPageOut)
async def list_whitelist_groups(
    q: str | None = Query(default=None),
    source_ip: str | None = Query(default=None),
    group_id: int | None = Query(default=None),
    risk_flag: RiskFilter | None = Query(default=None),
    scope_type: str | None = Query(default=None, alias="scope"),  # all | public | private
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_db),
) -> WhitelistGroupPageOut:
    stmt = apply_whitelist_group_read_filter(
        select(WhitelistGroup).where(WhitelistGroup.deleted_at.is_(None)), auth
    )
    scope = await resolve_scope(db, auth, "asset:read")
    standalone = await standalone_group_risks(db, auth, scope, utc_now())
    if risk_flag:
        stmt = stmt.where(
            WhitelistGroup.id.in_(
                [wg.id for wg, flags in standalone if risk_flag == "any_risk" or risk_flag in flags]
            )
        )
    if scope_type == "public":
        stmt = stmt.where(WhitelistGroup.group_id.is_(None))
    elif scope_type == "private":
        stmt = stmt.where(WhitelistGroup.group_id.is_not(None))
    if group_id is not None:
        stmt = stmt.where(WhitelistGroup.group_id == group_id)
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                WhitelistGroup.name.ilike(like),
                WhitelistGroup.code.ilike(like),
                WhitelistGroup.owner.ilike(like),
                WhitelistGroup.description.ilike(like),
            )
        )

    rows = list((await db.execute(stmt.order_by(WhitelistGroup.id.desc()))).scalars().all())
    if source_ip and source_ip.strip():
        query_net = parse_query_network(source_ip)
        if query_net is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"反查源 IP/CIDR 格式非法: {source_ip}",
            )
        if rows:
            entry_rows = list(
                (
                    await db.execute(
                        select(WhitelistEntry).where(
                            WhitelistEntry.whitelist_group_id.in_([g.id for g in rows])
                        )
                    )
                )
                .scalars()
                .all()
            )
            matched_wg_ids = {
                e.whitelist_group_id
                for e in entry_rows
                if e.whitelist_group_id is not None
                and cidr_matches_query(str(e.source_cidr), query_net)
            }
            rows = [g for g in rows if g.id in matched_wg_ids]

    total = len(rows)
    start = (page - 1) * page_size
    page_rows = rows[start : start + page_size]
    return WhitelistGroupPageOut(
        risk_counts=risk_counts(flags for _, flags in standalone),
        items=await _serialize_whitelist_groups(db, page_rows),
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("", response_model=WhitelistGroupOut, status_code=status.HTTP_201_CREATED)
async def create_whitelist_group(
    body: WhitelistGroupCreate,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_db),
) -> WhitelistGroupOut:
    require_whitelist_group_write_permission(auth, body.group_id, "asset:write")
    name = body.name.strip()
    await ensure_whitelist_group_name_unique(db, body.group_id, name)
    entries_payload = validate_whitelist_entries(body.entries)

    wg = WhitelistGroup(
        group_id=body.group_id,
        name=name,
        code=body.code.strip() if body.code and body.code.strip() else None,
        owner=body.owner.strip() if body.owner and body.owner.strip() else None,
        description=body.description,
        extra_attrs=body.extra_attrs,
        created_by=auth.user.id,
        updated_by=auth.user.id,
    )
    db.add(wg)
    await db.flush()

    created_entries: list[WhitelistEntry] = []
    for item in entries_payload:
        ent = WhitelistEntry(whitelist_group_id=wg.id, **item)
        db.add(ent)
        created_entries.append(ent)
    await db.flush()

    await record_audit(
        db,
        action="create",
        target_type="whitelist_group",
        target_id=wg.id,
        target_label=wg.name,
        group_id=wg.group_id,
        after=_wg_audit_snapshot(wg, created_entries),
        auth=auth,
    )
    return (await _serialize_whitelist_groups(db, [wg]))[0]


@router.get("/{wg_id}", response_model=WhitelistGroupDetailOut)
async def get_whitelist_group_detail(
    wg_id: int,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_db),
) -> WhitelistGroupDetailOut:
    wg = await db.scalar(
        select(WhitelistGroup).where(
            WhitelistGroup.id == wg_id, WhitelistGroup.deleted_at.is_(None)
        )
    )
    if wg is None:
        raise HTTPException(status_code=404, detail="白名单地址组不存在")
    if not can_read_whitelist_group(auth, wg.group_id):
        raise HTTPException(status_code=403, detail="缺少该白名单地址组的查看权限")

    base = (await _serialize_whitelist_groups(db, [wg]))[0]
    read_scope = await resolve_scope(db, auth, "asset:read")
    mapping_rows = (
        await db.execute(
            select(PortMapping, IPAddress.ip_address)
            .join(
                PortMappingWhitelistGroup,
                PortMappingWhitelistGroup.port_mapping_id == PortMapping.id,
            )
            .outerjoin(
                IPAddress,
                (IPAddress.id == PortMapping.public_ip_id) & IPAddress.deleted_at.is_(None),
            )
            .where(
                PortMappingWhitelistGroup.whitelist_group_id == wg.id,
                PortMapping.deleted_at.is_(None),
            )
            .order_by(PortMapping.id.desc())
        )
    ).all()
    gnames = await load_group_names(db, {pm.group_id for pm, _ in mapping_rows})
    related_mappings: list[RelatedEntityCard] = []
    for pm, pub_ip in mapping_rows:
        restricted = is_card_restricted(read_scope, "port_mapping", pm.id, pm.group_id)
        pub_addr = normalize_endpoint_addr(str(pub_ip) if pub_ip else pm.public_ip_text)
        pub_ep = format_endpoint(pub_addr, pm.public_port_start, pm.public_port_end)
        related_mappings.append(
            RelatedEntityCard(
                entity_type="port_mapping",
                id=pm.id,
                title=pm.name if not restricted else f"端口映射 #{pm.id}",
                subtitle=f"{pub_ep} ({pm.protocol.upper()})"
                if not restricted
                else "跨分组受限映射",
                status=pm.status,
                group_name=gnames.get(pm.group_id) if pm.group_id else None,
                is_cross_group_summary=restricted,
            )
        )

    audits = await recent_mapping_audits(db, auth, "whitelist_group", wg.id)

    return WhitelistGroupDetailOut(
        **base.model_dump(),
        related_mappings=related_mappings,
        recent_audits=[AuditLogOut.model_validate(a) for a in audits],
    )


@router.put("/{wg_id}", response_model=WhitelistGroupOut)
async def update_whitelist_group(
    wg_id: int,
    body: WhitelistGroupUpdate,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_db),
) -> WhitelistGroupOut:
    wg = await db.scalar(
        select(WhitelistGroup).where(
            WhitelistGroup.id == wg_id, WhitelistGroup.deleted_at.is_(None)
        )
    )
    if wg is None:
        raise HTTPException(status_code=404, detail="白名单地址组不存在")

    require_whitelist_group_write_permission(auth, wg.group_id, "asset:write")
    fields_set = body.model_fields_set
    new_group_id = body.group_id if "group_id" in fields_set else wg.group_id
    if new_group_id != wg.group_id:
        require_whitelist_group_write_permission(auth, new_group_id, "asset:write")

    new_name = body.name.strip() if "name" in fields_set and body.name is not None else wg.name
    await ensure_whitelist_group_name_unique(db, new_group_id, new_name, exclude_id=wg.id)

    entries_payload = (
        validate_whitelist_entries(body.entries)
        if "entries" in fields_set and body.entries is not None
        else None
    )

    old_entries = list(
        (
            await db.execute(
                select(WhitelistEntry)
                .where(WhitelistEntry.whitelist_group_id == wg.id)
                .order_by(WhitelistEntry.id.asc())
            )
        )
        .scalars()
        .all()
    )
    before = _wg_audit_snapshot(wg, old_entries)

    wg.group_id = new_group_id
    wg.name = new_name
    if "code" in fields_set:
        wg.code = body.code.strip() if body.code and body.code.strip() else None
    if "owner" in fields_set:
        wg.owner = body.owner.strip() if body.owner and body.owner.strip() else None
    if "description" in fields_set:
        wg.description = body.description
    if "extra_attrs" in fields_set and body.extra_attrs is not None:
        wg.extra_attrs = body.extra_attrs
    wg.updated_by = auth.user.id

    if entries_payload is not None:
        await db.execute(delete(WhitelistEntry).where(WhitelistEntry.whitelist_group_id == wg.id))
        for item in entries_payload:
            db.add(WhitelistEntry(whitelist_group_id=wg.id, **item))

    await db.flush()
    new_entries = list(
        (
            await db.execute(
                select(WhitelistEntry)
                .where(WhitelistEntry.whitelist_group_id == wg.id)
                .order_by(WhitelistEntry.id.asc())
            )
        )
        .scalars()
        .all()
    )
    after = _wg_audit_snapshot(wg, new_entries)
    await record_audit(
        db,
        action="update",
        target_type="whitelist_group",
        target_id=wg.id,
        target_label=wg.name,
        group_id=wg.group_id,
        before=before,
        after=after,
        auth=auth,
    )
    return (await _serialize_whitelist_groups(db, [wg]))[0]


@router.delete("/{wg_id}", response_model=MessageResponse)
async def delete_whitelist_group(
    wg_id: int,
    auth: AuthContext = Depends(get_current_auth),
    db: AsyncSession = Depends(get_db),
) -> MessageResponse:
    wg = await db.scalar(
        select(WhitelistGroup).where(
            WhitelistGroup.id == wg_id, WhitelistGroup.deleted_at.is_(None)
        )
    )
    if wg is None:
        raise HTTPException(status_code=404, detail="白名单地址组不存在")

    require_whitelist_group_write_permission(auth, wg.group_id, "asset:delete")

    referencing = (
        await db.execute(
            select(PortMapping.id, PortMapping.name, PortMapping.group_id)
            .join(
                PortMappingWhitelistGroup,
                PortMappingWhitelistGroup.port_mapping_id == PortMapping.id,
            )
            .where(
                PortMappingWhitelistGroup.whitelist_group_id == wg.id,
                PortMapping.deleted_at.is_(None),
            )
            .order_by(PortMapping.id.asc())
        )
    ).all()
    if referencing:
        read_scope = await resolve_scope(db, auth, "asset:read")
        labels = [
            f"跨分组映射#{pm_id}"
            if is_card_restricted(read_scope, "port_mapping", pm_id, pm_gid)
            else pm_name
            for pm_id, pm_name, pm_gid in referencing
        ]
        sample = "、".join(labels[:5])
        suffix = f" 等 {len(labels)} 条端口映射" if len(labels) > 5 else f"（共 {len(labels)} 条）"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"该白名单地址组仍被活跃端口映射引用，无法删除: {sample}{suffix}",
        )

    wg.deleted_at = utc_now()
    wg.updated_by = auth.user.id
    await record_audit(
        db,
        action="delete",
        target_type="whitelist_group",
        target_id=wg.id,
        target_label=wg.name,
        group_id=wg.group_id,
        before={"name": wg.name, "group_id": wg.group_id},
        auth=auth,
    )
    return MessageResponse(message="白名单地址组已移入回收站")
