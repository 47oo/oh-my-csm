"""Tests for cluster-scoped duplicate hostname definition, alerts, RBAC isolation, UI metadata, and Excel."""

from __future__ import annotations

import io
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


@pytest.mark.asyncio
async def test_duplicate_hostname_cluster_scoped_definition(client: AsyncClient, auth_headers):
    hdr = auth_headers(await _get_admin_token(client))

    cl_a = (await client.post("/api/v1/clusters", json={"name": "k8s-a", "env": "prod"}, headers=hdr)).json()
    cl_b = (await client.post("/api/v1/clusters", json={"name": "k8s-b", "env": "prod"}, headers=hdr)).json()
    cl_c = (await client.post("/api/v1/clusters", json={"name": "k8s-c", "env": "prod"}, headers=hdr)).json()

    # 1. Same hostname across disjoint clusters -> NOT duplicate (no warning, no dashboard alert)
    d1 = (
        await client.post(
            "/api/v1/devices",
            json={"hostname": "worker-01", "cluster_ids": [cl_a["id"]]},
            headers=hdr,
        )
    ).json()
    assert d1["warnings"] == []

    d2 = (
        await client.post(
            "/api/v1/devices",
            json={"hostname": "worker-01", "cluster_ids": [cl_b["id"]]},
            headers=hdr,
        )
    ).json()
    assert d2["warnings"] == []

    dash1 = (await client.get("/api/v1/dashboard/summary", headers=hdr)).json()
    assert dash1["duplicate_hostnames"] == []

    # Updating d2 in place still emits no duplicate warning
    d2_upd = (
        await client.put(
            f"/api/v1/devices/{d2['id']}",
            json={"description": "in cluster B"},
            headers=hdr,
        )
    ).json()
    assert d2_upd["warnings"] == []

    # 2. Adding an unclustered device with same hostname -> IS duplicate (warning + total count 3)
    d3 = (
        await client.post(
            "/api/v1/devices",
            json={"hostname": "worker-01"},
            headers=hdr,
        )
    ).json()
    assert len(d3["warnings"]) == 1
    assert "未关联集群" in d3["warnings"][0]

    dash2 = (await client.get("/api/v1/dashboard/summary", headers=hdr)).json()
    assert dash2["duplicate_hostnames"] == [{"hostname": "worker-01", "count": 3}]

    # 3. Binding the unclustered device to a disjoint cluster C resolves duplicate automatically
    d3_bound = (
        await client.put(
            f"/api/v1/devices/{d3['id']}",
            json={"cluster_ids": [cl_c["id"]]},
            headers=hdr,
        )
    ).json()
    assert d3_bound["warnings"] == []

    dash3 = (await client.get("/api/v1/dashboard/summary", headers=hdr)).json()
    assert dash3["duplicate_hostnames"] == []

    # 4. Detaching d3 from cluster C returns it to unclustered -> duplicate alert reappears
    detach = await client.delete(f"/api/v1/clusters/{cl_c['id']}/devices/{d3['id']}", headers=hdr)
    assert detach.status_code == 200

    dash4 = (await client.get("/api/v1/dashboard/summary", headers=hdr)).json()
    assert dash4["duplicate_hostnames"] == [{"hostname": "worker-01", "count": 3}]

    # 5. Creating a clustered device when an unclustered same-hostname device already exists -> warns
    orphan = (
        await client.post("/api/v1/devices", json={"hostname": "edge-01"}, headers=hdr)
    ).json()
    assert orphan["warnings"] == []

    clustered_edge = (
        await client.post(
            "/api/v1/devices",
            json={"hostname": "edge-01", "cluster_ids": [cl_a["id"]]},
            headers=hdr,
        )
    ).json()
    assert len(clustered_edge["warnings"]) == 1
    assert "未关联集群" in clustered_edge["warnings"][0]

    # 6. Case sensitivity preserved: Edge-01 vs edge-01 are distinct hostnames
    case_diff = (
        await client.post("/api/v1/devices", json={"hostname": "Edge-01"}, headers=hdr)
    ).json()
    assert case_diff["warnings"] == []

    dash5 = (await client.get("/api/v1/dashboard/summary", headers=hdr)).json()
    assert dash5["duplicate_hostnames"] == [
        {"hostname": "worker-01", "count": 3},
        {"hostname": "edge-01", "count": 2},
    ]


@pytest.mark.asyncio
async def test_duplicate_hostname_warning_and_dashboard_respect_rbac_scope(
    client: AsyncClient, auth_headers
):
    admin_hdr = auth_headers(await _get_admin_token(client))

    roles = (await client.get("/api/v1/roles", headers=admin_hdr)).json()
    editor_role_id = next(r["id"] for r in roles if r["code"] == "ops_editor")

    grp_a = (await client.post("/api/v1/groups", json={"name": "组A", "code": "grp-a"}, headers=admin_hdr)).json()
    grp_b = (await client.post("/api/v1/groups", json={"name": "组B", "code": "grp-b"}, headers=admin_hdr)).json()

    await client.post(
        "/api/v1/users",
        json={
            "username": "user_a",
            "display_name": "User A",
            "password": "UserAPassword123",
            "must_change_password": False,
            "assignments": [{"group_id": grp_a["id"], "role_id": editor_role_id}],
        },
        headers=admin_hdr,
    )
    user_a_tok = (
        await client.post(
            "/api/v1/auth/login",
            json={"username": "user_a", "password": "UserAPassword123"},
        )
    ).json()["access_token"]
    user_a_hdr = auth_headers(user_a_tok)

    # Group B creates an unclustered private device "secret-host"
    await client.post(
        "/api/v1/devices",
        json={"hostname": "secret-host", "group_id": grp_b["id"]},
        headers=admin_hdr,
    )

    # User A creates an unclustered "secret-host" in Group A -> must NOT leak Group B's existence
    dev_a = (
        await client.post(
            "/api/v1/devices",
            json={"hostname": "secret-host", "group_id": grp_a["id"]},
            headers=user_a_hdr,
        )
    ).json()
    assert dev_a["warnings"] == []

    dash_a = (await client.get("/api/v1/dashboard/summary", headers=user_a_hdr)).json()
    assert dash_a["duplicate_hostnames"] == []

    # SuperAdmin sees both unclustered devices as duplicate
    dash_admin = (await client.get("/api/v1/dashboard/summary", headers=admin_hdr)).json()
    assert dash_admin["duplicate_hostnames"] == [{"hostname": "secret-host", "count": 2}]


@pytest.mark.asyncio
async def test_cluster_disambiguation_across_nics_ips_subnet_matrix_recycle_bin_and_excel(
    client: AsyncClient, auth_headers
):
    hdr = auth_headers(await _get_admin_token(client))

    # Same cluster name in two environments -> disambiguated with env
    cl_prod = (
        await client.post("/api/v1/clusters", json={"name": "app", "env": "prod"}, headers=hdr)
    ).json()
    cl_test = (
        await client.post("/api/v1/clusters", json={"name": "app", "env": "test"}, headers=hdr)
    ).json()

    sub = (
        await client.post(
            "/api/v1/subnets",
            json={"name": "业务网段", "cidr": "10.90.1.0/29", "gateway": "10.90.1.1"},
            headers=hdr,
        )
    ).json()

    dev_prod = (
        await client.post(
            "/api/v1/devices",
            json={"hostname": "app-node-01", "cluster_ids": [cl_prod["id"]]},
            headers=hdr,
        )
    ).json()
    dev_test = (
        await client.post(
            "/api/v1/devices",
            json={"hostname": "app-node-01", "cluster_ids": [cl_test["id"]]},
            headers=hdr,
        )
    ).json()
    assert dev_prod["warnings"] == []
    assert dev_test["warnings"] == []
    assert dev_prod["cluster_names"] == ["app (prod)"]
    assert dev_test["cluster_names"] == ["app (test)"]

    # NIC & IP & Subnet matrix carry device_cluster_names
    nic_prod = (
        await client.post(
            "/api/v1/nics",
            json={"device_id": dev_prod["id"], "name": "eth0"},
            headers=hdr,
        )
    ).json()
    assert nic_prod["device_cluster_names"] == ["app (prod)"]

    ip_prod = (
        await client.post(
            "/api/v1/ips",
            json={"ip_address": "10.90.1.2", "nic_id": nic_prod["id"]},
            headers=hdr,
        )
    ).json()
    assert ip_prod["device_cluster_names"] == ["app (prod)"]

    matrix = (await client.get(f"/api/v1/subnets/{sub['id']}/matrix", headers=hdr)).json()
    cell = next(c for c in matrix["cells"] if c["ip"] == "10.90.1.2")
    assert cell["device_hostname"] == "app-node-01"
    assert cell["device_cluster_names"] == ["app (prod)"]

    # Wide-table export includes cluster name alongside device hostname
    exp_resp = await client.post("/api/v1/excel/export", json={"mode": "wide_table"}, headers=hdr)
    assert exp_resp.status_code == 200
    wb = load_workbook(io.BytesIO(exp_resp.content))
    ws = wb["运维台账宽表"]
    rows = list(ws.iter_rows(values_only=True))
    ip_row = next(r for r in rows[1:] if r[1] == "10.90.1.2")
    assert ip_row[4] == "app-node-01 (app (prod))"

    # Recycle bin includes cluster label for soft-deleted device
    assert (await client.delete(f"/api/v1/devices/{dev_test['id']}", headers=hdr)).status_code == 200
    rb_items = (await client.get("/api/v1/recycle-bin", params={"entity_type": "device"}, headers=hdr)).json()
    rb_dev = next(i for i in rb_items if i["id"] == dev_test["id"])
    assert "app (test)" in (rb_dev["subtitle"] or "")


@pytest.mark.asyncio
async def test_excel_preview_duplicate_hostname_non_blocking_hint(client: AsyncClient, auth_headers):
    hdr = auth_headers(await _get_admin_token(client))

    # 1. Cross-cluster same-hostname import -> NO duplicate hint in preview
    cross_bytes = _xlsx_bytes(
        {
            "01_集群": [["name", "env"], ["cl-1", "prod"], ["cl-2", "prod"]],
            "02_设备": [
                ["hostname", "cluster_names"],
                ["node-x", "cl-1"],
                ["node-x", "cl-2"],
            ],
        }
    )
    up1 = (
        await client.post("/api/v1/excel/upload", files={"file": ("cross.xlsx", cross_bytes)}, headers=hdr)
    ).json()
    prev1 = (
        await client.post(
            "/api/v1/excel/preview",
            json={"upload_id": up1["upload_id"], "mode": "multi_sheet"},
            headers=hdr,
        )
    ).json()
    assert prev1["can_commit"] is True
    assert prev1["error_count"] == 0
    dev_rows1 = [r for r in prev1["rows"] if r["entity_type"] == "device"]
    assert len(dev_rows1) == 2
    assert all(r["reason"] is None for r in dev_rows1)

    # 2. Unclustered duplicate devices in same sheet -> non-blocking duplicate hint on both rows
    dup_bytes = _xlsx_bytes(
        {
            "02_设备": [
                ["hostname", "asset_code"],
                ["orphan-dup", "AST-DUP-1"],
                ["orphan-dup", "AST-DUP-2"],
            ]
        }
    )
    up2 = (
        await client.post("/api/v1/excel/upload", files={"file": ("dup.xlsx", dup_bytes)}, headers=hdr)
    ).json()
    prev2 = (
        await client.post(
            "/api/v1/excel/preview",
            json={"upload_id": up2["upload_id"], "mode": "multi_sheet"},
            headers=hdr,
        )
    ).json()
    assert prev2["can_commit"] is True
    assert prev2["error_count"] == 0
    dev_rows2 = [r for r in prev2["rows"] if r["entity_type"] == "device"]
    assert len(dev_rows2) == 2
    assert all(r["operation"] == "create" for r in dev_rows2)
    assert all(r["reason"] and "未关联集群" in r["reason"] for r in dev_rows2)
