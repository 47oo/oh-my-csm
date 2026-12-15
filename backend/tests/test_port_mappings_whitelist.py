"""Comprehensive tests for Public/Private Port Mappings (DNAT) and Whitelists."""

from __future__ import annotations

import io
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from httpx import AsyncClient
from openpyxl import Workbook, load_workbook


def _xlsx_bytes(sheets: dict[str, list[list[Any]]]) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    for title, rows in sheets.items():
        ws = wb.create_sheet(title=title)
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


async def _get_admin_token(client: AsyncClient) -> str:
    login = await client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "Admin123456"},
    )
    tok = login.json()["access_token"]
    await client.post(
        "/api/v1/auth/change-password",
        json={"old_password": "Admin123456", "new_password": "AdminPassword2026"},
        headers={"Authorization": f"Bearer {tok}"},
    )
    login2 = await client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "AdminPassword2026"},
    )
    return login2.json()["access_token"]


async def _login_user(client: AsyncClient, username: str, password: str) -> str:
    r = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


@pytest.mark.asyncio
async def test_port_mapping_lifecycle_conflict_range_and_bidirectional_cards(
    client: AsyncClient, auth_headers
):
    hdr = auth_headers(await _get_admin_token(client))

    # Build topology: Cluster -> Device -> NIC -> Private IP + Public IP + Service + URL
    cl = (
        await client.post("/api/v1/clusters", json={"name": "prod-k8s", "env": "prod"}, headers=hdr)
    ).json()
    dev = (
        await client.post(
            "/api/v1/devices",
            json={"hostname": "app-node-01", "cluster_ids": [cl["id"]], "env": "prod"},
            headers=hdr,
        )
    ).json()
    gw = (
        await client.post(
            "/api/v1/devices",
            json={"hostname": "border-fw-01", "device_type": "firewall", "env": "prod"},
            headers=hdr,
        )
    ).json()
    pub_ip = (
        await client.post(
            "/api/v1/ips",
            json={"ip_address": "203.0.113.10", "ip_type": "vip", "status": "allocated"},
            headers=hdr,
        )
    ).json()
    priv_ip = (
        await client.post(
            "/api/v1/ips",
            json={"ip_address": "10.20.1.10", "ip_type": "host", "status": "allocated"},
            headers=hdr,
        )
    ).json()
    svc = (
        await client.post(
            "/api/v1/services",
            json={"name": "order-api", "env": "prod"},
            headers=hdr,
        )
    ).json()
    url = (
        await client.post(
            "/api/v1/urls",
            json={
                "name": "订单外网入口",
                "full_url": "https://order.example.com",
                "service_id": svc["id"],
                "entry_ip_id": pub_ip["id"],
                "access_type": "external",
            },
            headers=hdr,
        )
    ).json()

    # 1. Create single-port mapping linking ledger public_ip_id + private assets
    pm1_resp = await client.post(
        "/api/v1/port-mappings",
        json={
            "name": "订单HTTPS映射",
            "env": "prod",
            "gateway_device_id": gw["id"],
            "public_ip_id": pub_ip["id"],
            "protocol": "tcp",
            "public_port_start": 443,
            "private_ip_id": priv_ip["id"],
            "private_port_start": 8443,
            "private_device_id": dev["id"],
            "private_cluster_id": cl["id"],
            "service_id": svc["id"],
            "access_policy": "whitelist_only",
            "owner": "张三",
            "ticket_no": "CHG-2026-101",
            "whitelist_entries": [
                {"source_cidr": "198.51.100.5", "label": "客户A单IP"},
            ],
        },
        headers=hdr,
    )
    assert pm1_resp.status_code == 201, pm1_resp.text
    pm1 = pm1_resp.json()
    assert pm1["public_endpoint"] == "203.0.113.10:443"
    assert pm1["private_endpoint"] == "10.20.1.10:8443"
    assert pm1["effective_whitelist_count"] == 1
    assert pm1["whitelist_entries"][0]["source_cidr"] == "198.51.100.5/32"
    assert pm1["whitelist_entries"][0]["display_cidr"] == "198.51.100.5"

    # 2. Same public IP + same port with DIFFERENT protocol (UDP 443) -> ALLOWED
    pm_udp = await client.post(
        "/api/v1/port-mappings",
        json={
            "name": "订单QUIC映射",
            "public_ip_text": "203.0.113.10",
            "protocol": "udp",
            "public_port_start": 443,
            "private_ip_text": "10.20.1.10",
            "access_policy": "public_open",
        },
        headers=hdr,
    )
    assert pm_udp.status_code == 201, pm_udp.text
    # Private port omitted defaults to public port
    assert pm_udp.json()["private_endpoint"] == "10.20.1.10:443"

    # 3. Conflict detection: free-text public_ip matching ledger public_ip_id on TCP 443 -> 409
    dup_tcp = await client.post(
        "/api/v1/port-mappings",
        json={
            "name": "冲突TCP映射",
            "public_ip_text": "203.0.113.10/32",
            "protocol": "tcp",
            "public_port_start": 443,
            "private_ip_text": "10.20.1.99",
        },
        headers=hdr,
    )
    assert dup_tcp.status_code == 409

    # 4. Port range mapping (equal-length translation) + overlap & mismatched-length rejection
    bad_range = await client.post(
        "/api/v1/port-mappings",
        json={
            "name": "非法不等长端口段",
            "public_ip_text": "203.0.113.10",
            "protocol": "tcp",
            "public_port_start": 10000,
            "public_port_end": 10010,
            "private_ip_text": "10.20.1.10",
            "private_port_start": 20000,
            "private_port_end": 20005,
        },
        headers=hdr,
    )
    assert bad_range.status_code == 422

    ok_range = await client.post(
        "/api/v1/port-mappings",
        json={
            "name": "媒体服务端口段",
            "public_ip_text": "203.0.113.10",
            "protocol": "tcp_udp",
            "public_port_start": 10000,
            "public_port_end": 10010,
            "private_ip_text": "10.20.1.10",
            "private_port_start": 20000,
            "private_port_end": 20010,
            "access_policy": "public_open",
        },
        headers=hdr,
    )
    assert ok_range.status_code == 201, ok_range.text
    assert ok_range.json()["public_endpoint"] == "203.0.113.10:10000-10010"
    assert ok_range.json()["private_endpoint"] == "10.20.1.10:20000-20010"

    # TCP 10005 overlaps TCP_UDP 10000-10010 -> 409
    overlap = await client.post(
        "/api/v1/port-mappings",
        json={
            "name": "重叠端口",
            "public_ip_text": "203.0.113.10",
            "protocol": "tcp",
            "public_port_start": 10005,
            "private_ip_text": "10.20.1.20",
        },
        headers=hdr,
    )
    assert overlap.status_code == 409

    # 5. Bidirectional related cards across cluster, device, gateway, ip, service, url, and mapping detail
    pm_detail = (await client.get(f"/api/v1/port-mappings/{pm1['id']}", headers=hdr)).json()
    card_types = {(c["entity_type"], c["id"]) for c in pm_detail["related_cards"]}
    assert ("device", gw["id"]) in card_types
    assert ("device", dev["id"]) in card_types
    assert ("ip", pub_ip["id"]) in card_types
    assert ("ip", priv_ip["id"]) in card_types
    assert ("cluster", cl["id"]) in card_types
    assert ("service", svc["id"]) in card_types
    assert ("url", url["id"]) in card_types

    for endpoint in (
        f"/api/v1/clusters/{cl['id']}",
        f"/api/v1/devices/{dev['id']}",
        f"/api/v1/devices/{gw['id']}",
        f"/api/v1/ips/{pub_ip['id']}",
        f"/api/v1/ips/{priv_ip['id']}",
        f"/api/v1/services/{svc['id']}",
        f"/api/v1/urls/{url['id']}",
    ):
        d = (await client.get(endpoint, headers=hdr)).json()
        pm_ids = [c["id"] for c in d["port_mappings"]]
        assert pm1["id"] in pm_ids, f"Expected pm1 in {endpoint} port_mappings"


@pytest.mark.asyncio
async def test_whitelist_groups_cidr_reverse_lookup_delete_protection_and_risks(
    client: AsyncClient, auth_headers
):
    hdr = auth_headers(await _get_admin_token(client))

    now = datetime.now(timezone.utc)
    past = (now - timedelta(days=2)).isoformat()
    soon = (now + timedelta(days=5)).isoformat()

    # 1. Create reusable public whitelist group with IPv4 CIDR + IPv6 CIDR + expiring entry
    wg_resp = await client.post(
        "/api/v1/whitelist-groups",
        json={
            "name": "总部办公出口",
            "code": "hq-office",
            "owner": "网络组",
            "entries": [
                {"source_cidr": "198.51.100.12/24", "label": "北京办公出口"},
                {"source_cidr": "2001:db8:abcd::1/64", "label": "IPv6出口", "expires_at": soon},
            ],
        },
        headers=hdr,
    )
    assert wg_resp.status_code == 201, wg_resp.text
    wg = wg_resp.json()
    assert wg["is_public"] is True
    assert wg["entries"][0]["source_cidr"] == "198.51.100.0/24"
    assert wg["expiring_soon_entry_count"] == 1

    # Duplicate public group name -> 409
    dup_wg = await client.post(
        "/api/v1/whitelist-groups",
        json={"name": "总部办公出口", "entries": []},
        headers=hdr,
    )
    assert dup_wg.status_code == 409

    # 2. Create 3 mappings with different risk profiles
    # Mapping A: references HQ group + expiring entry
    pm_a = (
        await client.post(
            "/api/v1/port-mappings",
            json={
                "name": "管理后台映射",
                "public_ip_text": "203.0.113.20",
                "protocol": "tcp",
                "public_port_start": 8443,
                "private_ip_text": "10.0.0.10",
                "access_policy": "whitelist_only",
                "whitelist_group_ids": [wg["id"]],
            },
            headers=hdr,
        )
    ).json()
    assert "entry_expiring_soon" in pm_a["risk_flags"]

    # Mapping B: whitelist_only with NO entries + expired mapping -> empty_whitelist + mapping_expired
    pm_b = (
        await client.post(
            "/api/v1/port-mappings",
            json={
                "name": "临时调试映射",
                "public_ip_text": "203.0.113.20",
                "protocol": "tcp",
                "public_port_start": 9000,
                "private_ip_text": "10.0.0.11",
                "access_policy": "whitelist_only",
                "expires_at": past,
            },
            headers=hdr,
        )
    ).json()
    assert "empty_whitelist" in pm_b["risk_flags"]
    assert "mapping_expired" in pm_b["risk_flags"]

    # Mapping C: 0.0.0.0/0 wildcard in whitelist -> wildcard_any
    pm_c = (
        await client.post(
            "/api/v1/port-mappings",
            json={
                "name": "全放行误配映射",
                "public_ip_text": "203.0.113.20",
                "protocol": "tcp",
                "public_port_start": 9001,
                "private_ip_text": "10.0.0.12",
                "access_policy": "whitelist_only",
                "whitelist_entries": [{"source_cidr": "0.0.0.0/0", "label": "临时放通"}],
            },
            headers=hdr,
        )
    ).json()
    assert "wildcard_any" in pm_c["risk_flags"]

    # 3. CIDR containment reverse lookup: 198.51.100.77 should hit pm_a (via group 198.51.100.0/24) AND pm_c (via 0.0.0.0/0)
    rev = (
        await client.get(
            "/api/v1/port-mappings", params={"source_ip": "198.51.100.77"}, headers=hdr
        )
    ).json()
    rev_ids = {item["id"] for item in rev["items"]}
    assert pm_a["id"] in rev_ids
    assert pm_c["id"] in rev_ids
    assert pm_b["id"] not in rev_ids
    pm_a_hit = next(i for i in rev["items"] if i["id"] == pm_a["id"])
    assert any("198.51.100.0/24" in s for s in pm_a_hit["matched_whitelist_cidrs"])

    # IPv6 containment lookup
    rev6 = (
        await client.get(
            "/api/v1/port-mappings", params={"source_ip": "2001:db8:abcd::99"}, headers=hdr
        )
    ).json()
    assert [i["id"] for i in rev6["items"]] == [pm_a["id"]]

    # Global search Ctrl+K with external source IP hits both port_mapping and whitelist_group!
    search = (await client.get("/api/v1/search", params={"q": "198.51.100.77"}, headers=hdr)).json()
    group_map = {g["entity_type"]: g["items"] for g in search["groups"]}
    assert any(h["id"] == pm_a["id"] for h in group_map.get("port_mapping", []))
    assert any(h["id"] == wg["id"] for h in group_map.get("whitelist_group", []))

    # 4. Dashboard summary exposes port_mapping_risks and counts
    dash = (await client.get("/api/v1/dashboard/summary", headers=hdr)).json()
    assert dash["counts"]["port_mappings"] == 3
    assert dash["counts"]["whitelist_groups"] == 1
    risk_by_id = {r["id"]: r for r in dash["port_mapping_risks"]}
    assert pm_a["id"] in risk_by_id
    assert pm_b["id"] in risk_by_id
    assert pm_c["id"] in risk_by_id

    # Disabling pm_b removes it from dashboard risk alerts
    await client.put(
        f"/api/v1/port-mappings/{pm_b['id']}",
        json={"status": "disabled"},
        headers=hdr,
    )
    dash2 = (await client.get("/api/v1/dashboard/summary", headers=hdr)).json()
    assert pm_b["id"] not in {r["id"] for r in dash2["port_mapping_risks"]}

    # 5. Delete protection on referenced WhitelistGroup -> 409
    del_blocked = await client.delete(f"/api/v1/whitelist-groups/{wg['id']}", headers=hdr)
    assert del_blocked.status_code == 409
    assert "管理后台映射" in del_blocked.json()["detail"]

    # Detach group from pm_a -> delete succeeds -> recycle bin restore succeeds
    await client.put(
        f"/api/v1/port-mappings/{pm_a['id']}",
        json={"whitelist_group_ids": []},
        headers=hdr,
    )
    del_ok = await client.delete(f"/api/v1/whitelist-groups/{wg['id']}", headers=hdr)
    assert del_ok.status_code == 200
    restored = await client.post(
        f"/api/v1/recycle-bin/whitelist_group/{wg['id']}/restore", headers=hdr
    )
    assert restored.status_code == 200


@pytest.mark.asyncio
async def test_port_mapping_rbac_recycle_conflict_and_excel_roundtrip(
    client: AsyncClient, auth_headers
):
    admin_hdr = auth_headers(await _get_admin_token(client))

    # Setup 2 groups, 1 cluster in group A, and a cluster-scoped user + group A editor
    grp_a = (
        await client.post(
            "/api/v1/groups", json={"name": "业务A组", "code": "grp-a"}, headers=admin_hdr
        )
    ).json()
    grp_b = (
        await client.post(
            "/api/v1/groups", json={"name": "业务B组", "code": "grp-b"}, headers=admin_hdr
        )
    ).json()
    roles = (await client.get("/api/v1/roles", headers=admin_hdr)).json()
    editor_role = next(r for r in roles if r["code"] == "ops_editor")

    cl_a = (
        await client.post(
            "/api/v1/clusters",
            json={"name": "cluster-a", "env": "prod", "group_id": grp_a["id"]},
            headers=admin_hdr,
        )
    ).json()

    # Create user_a with group_a ops_editor
    u_a = (
        await client.post(
            "/api/v1/users",
            json={
                "username": "ops_a",
                "display_name": "Ops A",
                "password": "UserPass1234",
                "must_change_password": False,
                "assignments": [{"group_id": grp_a["id"], "role_id": editor_role["id"]}],
            },
            headers=admin_hdr,
        )
    ).json()
    assert u_a["username"] == "ops_a"
    hdr_a = auth_headers(await _login_user(client, "ops_a", "UserPass1234"))

    # Create user_cl with ONLY cluster-a ops_editor ACL (no group assignment!)
    u_cl = (
        await client.post(
            "/api/v1/users",
            json={
                "username": "cluster_ops",
                "display_name": "Cluster Ops",
                "password": "UserPass1234",
                "must_change_password": False,
                "cluster_assignments": [{"cluster_id": cl_a["id"], "role_id": editor_role["id"]}],
            },
            headers=admin_hdr,
        )
    ).json()
    assert u_cl["username"] == "cluster_ops"
    hdr_cl = auth_headers(await _login_user(client, "cluster_ops", "UserPass1234"))

    # Public whitelist group: admin creates, non-admin can read & attach, CANNOT edit/delete
    pub_wg = (
        await client.post(
            "/api/v1/whitelist-groups",
            json={
                "name": "公共跳板机",
                "entries": [{"source_cidr": "192.0.2.10", "label": "堡垒机"}],
            },
            headers=admin_hdr,
        )
    ).json()
    priv_wg_b = (
        await client.post(
            "/api/v1/whitelist-groups",
            json={
                "name": "B组私有白名单",
                "group_id": grp_b["id"],
                "entries": [{"source_cidr": "192.0.2.20"}],
            },
            headers=admin_hdr,
        )
    ).json()

    assert (
        await client.get(f"/api/v1/whitelist-groups/{pub_wg['id']}", headers=hdr_a)
    ).status_code == 200
    assert (
        await client.put(
            f"/api/v1/whitelist-groups/{pub_wg['id']}",
            json={"name": "试图篡改公共组"},
            headers=hdr_a,
        )
    ).status_code == 403
    assert (
        await client.delete(f"/api/v1/whitelist-groups/{pub_wg['id']}", headers=hdr_a)
    ).status_code == 403
    assert (
        await client.get(f"/api/v1/whitelist-groups/{priv_wg_b['id']}", headers=hdr_a)
    ).status_code == 403

    # Group A editor cannot attach Group B's private whitelist group
    bad_attach = await client.post(
        "/api/v1/port-mappings",
        json={
            "name": "越权引用B组白名单",
            "group_id": grp_a["id"],
            "public_ip_text": "203.0.113.50",
            "protocol": "tcp",
            "public_port_start": 443,
            "private_ip_text": "10.1.1.1",
            "whitelist_group_ids": [priv_wg_b["id"]],
        },
        headers=hdr_a,
    )
    assert bad_attach.status_code == 403

    # Cluster-scoped user can create mapping targeting cl_a and attach public whitelist group
    pm_cl = await client.post(
        "/api/v1/port-mappings",
        json={
            "name": "集群A外网入口",
            "public_ip_text": "203.0.113.50",
            "protocol": "tcp",
            "public_port_start": 8080,
            "private_ip_text": "10.1.1.10",
            "private_cluster_id": cl_a["id"],
            "whitelist_group_ids": [pub_wg["id"]],
        },
        headers=hdr_cl,
    )
    assert pm_cl.status_code == 201, pm_cl.text
    pm_cl_data = pm_cl.json()

    # Admin creates Group B mapping -> cluster_ops & ops_a CANNOT see it
    pm_b = (
        await client.post(
            "/api/v1/port-mappings",
            json={
                "name": "B组核心入口",
                "group_id": grp_b["id"],
                "public_ip_text": "203.0.113.60",
                "protocol": "tcp",
                "public_port_start": 443,
                "private_ip_text": "10.2.2.2",
            },
            headers=admin_hdr,
        )
    ).json()
    list_cl = (await client.get("/api/v1/port-mappings", headers=hdr_cl)).json()
    assert [i["id"] for i in list_cl["items"]] == [pm_cl_data["id"]]
    assert (
        await client.get(f"/api/v1/port-mappings/{pm_b['id']}", headers=hdr_cl)
    ).status_code == 403

    # A readable mapping must not grant visibility of the linked group's private entries.
    cross = await client.post(
        "/api/v1/port-mappings",
        headers=admin_hdr,
        json={
            "name": "restricted-link",
            "public_ip_text": "203.0.113.61",
            "public_port_start": 443,
            "group_id": grp_b["id"],
            "private_cluster_id": cl_a["id"],
            "whitelist_group_ids": [priv_wg_b["id"]],
        },
    )
    cross_path = f"/api/v1/port-mappings/{cross.json()['id']}"
    detail = (await client.get(cross_path, headers=hdr_a)).json()
    assert detail["effective_whitelist"] == [] and detail["effective_whitelist_count"] == 0
    assert detail["whitelist_groups"][0]["is_restricted"]
    assert "B组私有白名单" not in str(detail)
    assert detail["related_cards"][0]["group_name"] == grp_a["name"]
    for path in ["/api/v1/search?q=192.0.2.20", "/api/v1/port-mappings?source_ip=192.0.2.20"]:
        result = await client.get(path, headers=hdr_a)
        assert result.status_code == 200 and result.json()["total"] == 0
    assert (
        await client.put(
            cross_path,
            headers=hdr_a,
            json={"owner": "editor", "whitelist_group_ids": [priv_wg_b["id"]]},
        )
    ).status_code == 200
    assert (
        await client.put(cross_path, headers=hdr_a, json={"group_id": grp_a["id"]})
    ).status_code == 403
    assert (await client.get(cross_path, headers=admin_hdr)).json()[
        "effective_whitelist_count"
    ] == 1

    # Recycle bin conflict check on restore: delete pm_cl, create conflicting mapping, restore -> 409
    assert (
        await client.delete(f"/api/v1/port-mappings/{pm_cl_data['id']}", headers=admin_hdr)
    ).status_code == 200
    replacement = (
        await client.post(
            "/api/v1/port-mappings",
            json={
                "name": "占位新映射",
                "public_ip_text": "203.0.113.50",
                "protocol": "tcp",
                "public_port_start": 8080,
                "private_ip_text": "10.1.1.20",
            },
            headers=admin_hdr,
        )
    ).json()
    restore_conflict = await client.post(
        f"/api/v1/recycle-bin/port_mapping/{pm_cl_data['id']}/restore", headers=admin_hdr
    )
    assert restore_conflict.status_code == 409

    # Credentials & Batch operations work on port_mapping
    cred = await client.post(
        "/api/v1/credentials",
        json={
            "target_type": "port_mapping",
            "target_id": replacement["id"],
            "purpose": "网关登录凭据",
            "username": "netops",
            "secret": "S3cr3t!2026",
        },
        headers=admin_hdr,
    )
    assert cred.status_code == 201
    batch_res = await client.post(
        "/api/v1/batch/port_mappings",
        json={"ids": [replacement["id"]], "action": "update_status", "status": "disabled"},
        headers=admin_hdr,
    )
    assert batch_res.status_code == 200
    assert replacement["id"] in batch_res.json()["succeeded_ids"]

    # Excel 07_端口映射 + 08_白名单 round-trip (group defined in 08 referenced by 07 + direct mapping entry in 08!)
    xlsx = _xlsx_bytes(
        {
            "07_端口映射": [
                [
                    "name",
                    "public_ip",
                    "protocol",
                    "public_port",
                    "private_ip",
                    "private_port",
                    "access_policy",
                    "whitelist_groups",
                    "group_code",
                ],
                [
                    "Excel导入映射",
                    "203.0.113.88",
                    "tcp",
                    "10443-10445",
                    "10.88.0.10",
                    "20443-20445",
                    "whitelist_only",
                    "Excel新建白名单组",
                    "grp-a",
                ],
            ],
            "08_白名单": [
                ["target_type", "target_name", "source_cidr", "label", "is_enabled", "group_code"],
                ["group", "Excel新建白名单组", "198.51.100.0/24", "Excel导入组段", "true", "grp-a"],
                ["mapping", "Excel导入映射", "192.0.2.88", "独立来源IP", "true", ""],
            ],
        }
    )
    up = (
        await client.post(
            "/api/v1/excel/upload",
            files={
                "file": (
                    "nat.xlsx",
                    xlsx,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
            headers=admin_hdr,
        )
    ).json()
    prev = (
        await client.post(
            "/api/v1/excel/preview",
            json={"upload_id": up["upload_id"], "mode": "multi_sheet"},
            headers=admin_hdr,
        )
    ).json()
    assert prev["error_count"] == 0, prev["errors"]
    assert prev["create_count"] == 3

    commit = (
        await client.post(
            "/api/v1/excel/commit",
            json={
                "upload_id": up["upload_id"],
                "mode": "multi_sheet",
                "preview_token": prev["preview_token"],
            },
            headers=admin_hdr,
        )
    ).json()
    assert commit["status"] == "completed"
    assert commit["created_count"] == 3

    # Verify imported mapping has both group & direct whitelist entries
    pms = (
        await client.get("/api/v1/port-mappings", params={"q": "Excel导入映射"}, headers=admin_hdr)
    ).json()
    assert pms["total"] == 1
    imp_pm = pms["items"][0]
    assert imp_pm["public_endpoint"] == "203.0.113.88:10443-10445"
    assert imp_pm["private_endpoint"] == "10.88.0.10:20443-20445"
    assert imp_pm["effective_whitelist_count"] == 2
    assert [g["name"] for g in imp_pm["whitelist_groups"]] == ["Excel新建白名单组"]

    # Export multi-sheet includes 07_端口映射 & 08_白名单 with our imported data
    exp = await client.post("/api/v1/excel/export", json={"mode": "multi_sheet"}, headers=admin_hdr)
    assert exp.status_code == 200
    exp_wb = load_workbook(io.BytesIO(exp.content))
    assert "07_端口映射" in exp_wb.sheetnames
    assert "08_白名单" in exp_wb.sheetnames
    pm_names = [row[0] for row in exp_wb["07_端口映射"].iter_rows(min_row=3, values_only=True)]
    assert "Excel导入映射" in pm_names


async def _import_book(client, headers, book, strategy="merge_non_empty"):
    from import_helpers import preview_and_commit

    upload = await client.post(
        "/api/v1/excel/upload", files={"file": ("mapping.xlsx", book)}, headers=headers
    )
    assert upload.status_code == 200, upload.text
    response = await preview_and_commit(
        client,
        headers=headers,
        json={
            "mode": "multi_sheet",
            "upload_id": upload.json()["upload_id"],
            "conflict_strategy": strategy,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["failed_count"] == 0, response.text
    return response.json()


async def test_excel_merge_overwrite_and_empty_group_roundtrip(client, auth_headers):
    hdr = auth_headers(await _get_admin_token(client))
    group = (
        await client.post("/api/v1/groups", json={"name": "QA", "code": "qa"}, headers=hdr)
    ).json()
    for gid in [None, group["id"]]:
        res = await client.post(
            "/api/v1/whitelist-groups", json={"name": "办公网", "group_id": gid}, headers=hdr
        )
        assert res.status_code == 201
    gid = res.json()["id"]
    for proto in ["tcp", "udp"]:
        res = await client.post(
            "/api/v1/port-mappings",
            headers=hdr,
            json={
                "name": proto,
                "public_ip_text": "host.example.org",
                "public_port_start": 443,
                "protocol": proto,
                "private_ip_text": "10.1.1.1",
                "private_port_start": 8443,
                "owner": "old",
                "description": "keep",
                "access_policy": "public_open",
                "status": "disabled",
                "whitelist_group_ids": [gid],
                "expires_at": "2030-01-01T09:35:21Z",
            },
        )
        assert res.status_code == 201, res.text
    pm_path = f"/api/v1/port-mappings/{res.json()['id']}"
    export = await client.post("/api/v1/excel/export", json={"mode": "multi_sheet"}, headers=hdr)
    assert "8Sheet.xlsx" in export.headers["content-disposition"]
    wb = load_workbook(io.BytesIO(export.content))
    assert len(list(wb["08_白名单"].iter_rows(min_row=3))) == 2
    assert list(wb["07_端口映射"].values)[2][7] == "qa::办公网"
    assert (await _import_book(client, hdr, export.content))["updated_count"] == 0
    assert (
        (await client.get(pm_path, headers=hdr))
        .json()["expires_at"]
        .startswith("2030-01-01T09:35:21")
    )

    def book(label, enabled):
        return _xlsx_bytes(
            {
                "07_端口映射": [
                    ["name", "public_ip", "public_port", "owner", "description"],
                    ["udp", "host.example.org", 443, label, ""],
                ],
                "08_白名单": [
                    [
                        "target_type",
                        "target_name",
                        "source_cidr",
                        "group_code",
                        "label",
                        "is_enabled",
                    ],
                    ["group", "办公网", "192.0.2.44", "qa", label, enabled],
                    ["mapping", "udp", "192.0.2.77", "", label, enabled],
                ],
            }
        )

    assert (await _import_book(client, hdr, book("original", "")))["created_count"] == 2
    assert (await _import_book(client, hdr, book("changed", False)))["updated_count"] == 3
    assert (await _import_book(client, hdr, book("ignored", True), "skip"))["skipped_count"] == 3
    detail = (await client.get(pm_path, headers=hdr)).json()
    assert detail["owner"] == "changed" and detail["description"] == "keep"
    assert detail["protocol"] == "udp" and detail["access_policy"] == "public_open"
    assert detail["status"] == "disabled" and detail["private_port_start"] == 8443
    assert len(detail["effective_whitelist"]) == 2
    assert all(
        e["label"] == "changed" and not e["is_enabled"] for e in detail["effective_whitelist"]
    )
    await _import_book(
        client,
        hdr,
        _xlsx_bytes(
            {
                "07_端口映射": [
                    ["name", "public_ip", "public_port", "owner"],
                    ["udp", "host.example.org", 443, ""],
                ],
                "08_白名单": [
                    ["target_type", "target_name", "source_cidr", "label"],
                    ["mapping", "udp", "192.0.2.77", "overwrite"],
                ],
            }
        ),
        "overwrite",
    )
    detail = (await client.get(pm_path, headers=hdr)).json()
    assert detail["owner"] is None and detail["description"] == "keep"
    assert detail["whitelist_entries"][0]["is_enabled"] is False
    assert detail["whitelist_entries"][0]["label"] == "overwrite"
    assert detail["protocol"] == "udp" and detail["status"] == "disabled"


async def test_risk_totals_filter_and_indirect_cards(client, auth_headers):
    hdr = auth_headers(await _get_admin_token(client))

    async def create(path, **data):
        response = await client.post("/api/v1/" + path, json=data, headers=hdr)
        assert response.status_code == 201, response.text
        return response.json()["id"]

    cl = await create("clusters", name="production")
    dev = await create("devices", hostname="web", cluster_ids=[cl])
    nic = await create("nics", device_id=dev, name="eth0")
    ip = await create("ips", ip_address="10.11.12.13", nic_id=nic)
    pm = await create(
        "port-mappings",
        name="web",
        public_ip_text="203.0.113.11",
        private_ip_id=ip,
        public_port_start=443,
    )
    for path in (f"clusters/{cl}", f"devices/{dev}"):
        detail = (await client.get("/api/v1/" + path, headers=hdr)).json()
        assert [card["id"] for card in detail["port_mappings"]] == [pm]
    path = f"/api/v1/port-mappings/{pm}"
    assert (await client.put(path, json={"private_ip_id": None}, headers=hdr)).status_code == 422
    updated = await client.put(
        path,
        headers=hdr,
        json={
            "private_ip_text": "other",
            "ticket_no": "change",
            "owner": "ops",
            "extra_attrs": {"x": 1},
            "whitelist_entries": [
                {"source_cidr": "192.0.2.1", "is_enabled": False, "description": "test"}
            ],
        },
    )
    assert updated.json()["private_ip_text"] == "10.11.12.13"
    detail = (await client.get(path, headers=hdr)).json()
    diff = next(a["diff_after"] for a in detail["recent_audits"] if a["action"] == "update")
    assert (
        diff["ticket_no"] == "change" and diff["owner"] == "ops" and diff["extra_attrs"] == {"x": 1}
    )
    assert diff["whitelist_entries"][0]["description"] == "test"
    for i in range(16):
        await create("whitelist-groups", name=f"wg{i}", entries=[{"source_cidr": "::/0"}])
    dash = (await client.get("/api/v1/dashboard/summary", headers=hdr)).json()
    assert len(dash["port_mapping_risks"]) == 15
    assert dash["port_mapping_risk_counts"]["any_risk"] == 17
    assert dash["standalone_group_risk_counts"]["wildcard_any"] == 16
    page = (
        await client.get("/api/v1/whitelist-groups?risk_flag=wildcard_any&page_size=2", headers=hdr)
    ).json()
    assert page["risk_counts"]["wildcard_any"] == page["total"] == 16
    assert len(page["items"]) == 2
    page = (await client.get("/api/v1/port-mappings?risk_flag=empty_whitelist", headers=hdr)).json()
    assert page["risk_counts"]["empty_whitelist"] == page["total"] == 1


async def test_excel_scope_separates_read_write_import_and_export(client, auth_headers):
    admin = auth_headers(await _get_admin_token(client))

    async def create(path, **payload):
        response = await client.post("/api/v1/" + path, json=payload, headers=admin)
        assert response.status_code == 201, response.text
        return response.json()["id"]

    allowed = await create("groups", name="allowed", code="allowed")
    local = await create("groups", name="local", code="local")
    hidden = await create("groups", name="hidden", code="hidden")
    roles = (await client.get("/api/v1/roles", headers=admin)).json()
    editor = next(r["id"] for r in roles if r["code"] == "ops_editor")
    local_role = await create(
        "roles", code="local_editor", name="local editor", permissions=["asset:read", "asset:write"]
    )
    await create(
        "users",
        username="mixed_editor",
        display_name="Editor",
        password="MixedUser1234",
        must_change_password=False,
        assignments=[
            {"group_id": allowed, "role_id": editor},
            {"group_id": local, "role_id": local_role},
        ],
    )
    hdr = auth_headers(await _login_user(client, "mixed_editor", "MixedUser1234"))
    await create(
        "whitelist-groups", group_id=local, name="private", entries=[{"source_cidr": "192.0.2.1"}]
    )
    await create("clusters", name="local-cl", group_id=local)
    await create("clusters", name="hidden-cl", group_id=hidden)
    await create("services", name="readable-service", group_id=allowed)
    export = await client.post("/api/v1/excel/export", json={"mode": "multi_sheet"}, headers=hdr)
    assert export.status_code == 200
    assert load_workbook(io.BytesIO(export.content))["08_白名单"].max_row == 2
    book = _xlsx_bytes(
        {
            "07_端口映射": [
                [
                    "name",
                    "public_ip",
                    "public_port",
                    "private_cluster_name",
                    "service_name",
                    "group_code",
                ],
                ["no-import", "203.0.113.12", 80, "local-cl", "", ""],
                ["no-read", "203.0.113.12", 81, "hidden-cl", "", "allowed"],
                ["allowed", "203.0.113.12", 82, "", "readable-service", ""],
            ],
            "08_白名单": [
                ["target_type", "target_name", "group_code", "source_cidr"],
                ["group", "private", "local", "192.0.2.2"],
            ],
        }
    )
    upload = await client.post(
        "/api/v1/excel/upload", files={"file": ("mixed.xlsx", book)}, headers=hdr
    )
    preview = await client.post(
        "/api/v1/excel/preview",
        json={
            "upload_id": upload.json()["upload_id"],
            "mode": "multi_sheet",
        },
        headers=hdr,
    )
    result = preview.json()
    assert result["error_count"] == 3 and result["create_count"] == 1, result
    assert {
        row["natural_key"].split()[0] for row in result["rows"] if row["operation"] == "create"
    } == {"allowed"}
    assert (await client.delete(f"/api/v1/groups/{local}", headers=admin)).status_code == 200
    purge = await client.delete(f"/api/v1/recycle-bin/ops_group/{local}", headers=admin)
    assert purge.status_code == 409, purge.text
