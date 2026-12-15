"""Integration tests for M4 Excel engine: 6-sheet template, wide-table column mapping, Dry-run, error export, and scoped export."""

from __future__ import annotations

import io

import pytest
from httpx import AsyncClient
from import_helpers import preview_and_commit
from openpyxl import Workbook, load_workbook


async def _get_admin_token(client: AsyncClient) -> str:
    r = await client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "Admin123456"},
    )
    tok = r.json()["access_token"]
    await client.post(
        "/api/v1/auth/change-password",
        json={"old_password": "Admin123456", "new_password": "AdminPassword2026"},
        headers={"Authorization": f"Bearer {tok}"},
    )
    r2 = await client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "AdminPassword2026"},
    )
    return r2.json()["access_token"]


@pytest.mark.asyncio
async def test_standard_6sheet_template_preview_commit_and_export(client: AsyncClient, auth_headers):
    tok = await _get_admin_token(client)
    hdr = auth_headers(tok)

    # Pre-create subnet so imported IP 10.20.1.10 auto-matches it via LPM!
    sub = (
        await client.post(
            "/api/v1/subnets",
            json={"name": "模板测试网段", "cidr": "10.20.1.0/24", "gateway": "10.20.1.1"},
            headers=hdr,
        )
    ).json()

    # 1. Download 8-sheet standard template (contains 1 complete example chain!)
    tpl_resp = await client.get("/api/v1/excel/template", headers=hdr)
    assert tpl_resp.status_code == 200
    wb = load_workbook(io.BytesIO(tpl_resp.content))
    assert len(wb.sheetnames) == 8
    assert "03_网卡" in wb.sheetnames
    assert "07_端口映射" in wb.sheetnames
    assert "08_白名单" in wb.sheetnames
    for sheet_name in ("03_网卡", "06_URL"):
        sheet = wb[sheet_name]
        headers = [cell.value for cell in sheet[1]]
        cluster_column = headers.index("cluster_names") + 1
        assert "集群" in sheet.cell(2, cluster_column).value
        assert sheet.cell(3, cluster_column).value == "生产核心K8s"

    # 2. Upload the downloaded template directly
    up = await client.post(
        "/api/v1/excel/upload",
        files={"file": ("template.xlsx", tpl_resp.content, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        headers=hdr,
    )
    assert up.status_code == 200
    up_data = up.json()
    assert up_data["detected_mode"] == "multi_sheet"
    upload_id = up_data["upload_id"]

    # 3. Dry-run preview must NOT write anything to DB
    preview = (
        await client.post(
            "/api/v1/excel/preview",
            json={"upload_id": upload_id, "mode": "multi_sheet"},
            headers=hdr,
        )
    ).json()
    assert preview["error_count"] == 0
    assert preview["create_count"] == 8
    assert preview["can_commit"] is True

    # Confirm DB still has 0 devices before commit
    devs_before = (await client.get("/api/v1/devices", headers=hdr)).json()
    assert devs_before["total"] == 0

    # 4. Commit import
    committed = (
        await preview_and_commit(
            client,
            json={"upload_id": upload_id, "mode": "multi_sheet"},
            headers=hdr,
        )
    ).json()
    assert committed["status"] == "completed"
    assert committed["created_count"] == 8
    assert committed["failed_count"] == 0

    # Verify full chain exists and IP auto-matched subnet + NIC!
    ips = (await client.get("/api/v1/ips", headers=hdr)).json()
    assert ips["total"] == 1
    assert ips["items"][0]["ip_address"] == "10.20.1.10"
    assert ips["items"][0]["subnet_id"] == sub["id"]
    assert ips["items"][0]["nic_name"] == "bond0"
    assert ips["items"][0]["device_hostname"] == "prod-node-01"

    # Re-importing with skip strategy skips all 6 cleanly
    re_preview = (
        await client.post(
            "/api/v1/excel/preview",
            json={"upload_id": upload_id, "mode": "multi_sheet", "conflict_strategy": "skip"},
            headers=hdr,
        )
    ).json()
    assert re_preview["create_count"] == 0
    assert re_preview["skip_count"] == 8

    # 5. Export both 8-sheet and wide-table workbooks
    exp6 = await client.post("/api/v1/excel/export", json={"mode": "multi_sheet"}, headers=hdr)
    assert exp6.status_code == 200
    exp6_wb = load_workbook(io.BytesIO(exp6.content))
    assert len(exp6_wb.sheetnames) == 8
    assert exp6_wb["04_IP"].max_row == 3  # 2 headers + 1 IP row
    assert exp6_wb["07_端口映射"].max_row == 3  # 2 headers + 1 PortMapping row
    assert exp6_wb["08_白名单"].max_row == 3  # 2 headers + 1 Whitelist entry row
    for sheet_name in ("03_网卡", "06_URL"):
        sheet = exp6_wb[sheet_name]
        headers = [cell.value for cell in sheet[1]]
        assert sheet.cell(3, headers.index("cluster_names") + 1).value == "生产核心K8s"

    exp_wide = await client.post("/api/v1/excel/export", json={"mode": "wide_table"}, headers=hdr)
    assert exp_wide.status_code == 200


@pytest.mark.asyncio
async def test_wide_table_column_mapping_and_error_report(client: AsyncClient, auth_headers):
    tok = await _get_admin_token(client)
    hdr = auth_headers(tok)

    # Build a messy legacy single-sheet Excel with custom Chinese headers + 1 invalid IP row + unmapped column
    wb = Workbook()
    ws = wb.active
    ws.title = "老旧运维表"
    ws.append(["业务集群", "服务器名", "网卡口", "内网IP", "端口", "应用名", "访问地址", "机柜保修备注"])
    ws.append(["遗留集群A", "legacy-web-01", "eth0", "10.30.0.15", 8080, "legacy-web", "https://legacy.example.com", "2028过保"])
    ws.append(["遗留集群A", "legacy-web-02", "eth0", "999.999.999.1", 8080, "legacy-web", "https://legacy2.example.com", "坏IP行"])
    buf = io.BytesIO()
    wb.save(buf)

    up = (
        await client.post(
            "/api/v1/excel/upload",
            files={"file": ("legacy.xlsx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            headers=hdr,
        )
    ).json()
    assert up["detected_mode"] == "wide_table"
    upload_id = up["upload_id"]

    mapping = {
        "cluster_name": "业务集群",
        "device_hostname": "服务器名",
        "nic_name": "网卡口",
        "ip_address": "内网IP",
        "port": "端口",
        "service_name": "应用名",
        "full_url": "访问地址",
    }

    # All-or-nothing mode rolls back on invalid IP
    rolled = (
        await preview_and_commit(
            client,
            json={
                "upload_id": upload_id,
                "mode": "wide_table",
                "sheet_name": "老旧运维表",
                "column_mapping": mapping,
                "error_mode": "all_or_nothing",
            },
            headers=hdr,
        )
    ).json()
    assert rolled["status"] == "rolled_back"
    assert rolled["failed_count"] == 1
    assert (await client.get("/api/v1/devices", headers=hdr)).json()["total"] == 0

    # Skip-errors mode imports valid entities AND allows downloading error report xlsx!
    partial = (
        await preview_and_commit(
            client,
            json={
                "upload_id": upload_id,
                "mode": "wide_table",
                "sheet_name": "老旧运维表",
                "column_mapping": mapping,
                "error_mode": "skip_errors",
                "store_unmapped_to_extra": True,
            },
            headers=hdr,
        )
    ).json()
    assert partial["status"] == "completed_with_errors"
    assert partial["created_count"] >= 5
    assert partial["failed_count"] == 1

    # Verify unmapped column "机柜保修备注" was captured into device extra_attrs!
    devs = (await client.get("/api/v1/devices", params={"q": "legacy-web-01"}, headers=hdr)).json()
    assert devs["items"][0]["extra_attrs"]["机柜保修备注"] == "2028过保"

    # Download error report Excel for this batch
    err_xlsx = await client.get(f"/api/v1/excel/batches/{partial['batch_id']}/errors", headers=hdr)
    assert err_xlsx.status_code == 200
    err_wb = load_workbook(io.BytesIO(err_xlsx.content))
    assert err_wb.active.max_row == 2  # header + 1 error row


def _xlsx_bytes(sheets: dict[str, list[list[object]]]) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(title=name)
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_multi_sheet_update_device_adds_asset_code_sn_env_and_chinese_headers(
    client: AsyncClient, auth_headers
):
    tok = await _get_admin_token(client)
    hdr = auth_headers(tok)

    # 1. Initial 6-sheet import: device has hostname + NIC + IP, but NO asset_code / serial_number / env
    init_bytes = _xlsx_bytes(
        {
            "02_设备": [["hostname", "device_type"], ["srv-up-01", "vm"]],
            "03_网卡": [["device_hostname", "name"], ["srv-up-01", "eth0"]],
            "04_IP": [
                ["ip_address", "device_hostname", "nic_name"],
                ["10.44.0.10", "srv-up-01", "eth0"],
            ],
        }
    )
    up1 = (
        await client.post(
            "/api/v1/excel/upload",
            files={"file": ("init.xlsx", init_bytes)},
            headers=hdr,
        )
    ).json()
    res1 = (
        await preview_and_commit(
            client,
            json={"upload_id": up1["upload_id"], "mode": "multi_sheet"},
            headers=hdr,
        )
    ).json()
    assert res1["status"] == "completed"
    assert res1["created_count"] == 3

    # 2. Export 6-sheet workbook, fill in asset_code + serial_number + env on srv-up-01, and re-import
    exp_bytes = (
        await client.post("/api/v1/excel/export", json={"mode": "multi_sheet"}, headers=hdr)
    ).content
    wb = load_workbook(io.BytesIO(exp_bytes))
    ws_dev = wb["02_设备"]
    col_idx = {ws_dev.cell(1, c).value: c for c in range(1, ws_dev.max_column + 1)}
    assert ws_dev.cell(3, col_idx["hostname"]).value == "srv-up-01"
    ws_dev.cell(3, col_idx["asset_code"]).value = "ZC-2026-001"
    ws_dev.cell(3, col_idx["serial_number"]).value = "SN-2026-001"
    ws_dev.cell(3, col_idx["env"]).value = "prod"
    buf = io.BytesIO()
    wb.save(buf)

    up2 = (
        await client.post(
            "/api/v1/excel/upload",
            files={"file": ("updated.xlsx", buf.getvalue())},
            headers=hdr,
        )
    ).json()
    res2 = (
        await preview_and_commit(
            client,
            json={
                "upload_id": up2["upload_id"],
                "mode": "multi_sheet",
                "conflict_strategy": "merge_non_empty",
            },
            headers=hdr,
        )
    ).json()
    assert res2["status"] == "completed", res2
    assert res2["created_count"] == 0
    assert res2["updated_count"] == 1

    devs = (await client.get("/api/v1/devices", headers=hdr)).json()
    assert devs["total"] == 1
    dev = devs["items"][0]
    assert dev["hostname"] == "srv-up-01"
    assert dev["asset_code"] == "ZC-2026-001"
    assert dev["serial_number"] == "SN-2026-001"
    assert dev["env"] == "prod"
    assert dev["device_type"] == "vm"

    # 3. Single-row Chinese headers in 02_设备 + overwrite strategy with partial columns updates asset_code cleanly
    cn_bytes = _xlsx_bytes(
        {
            "02_设备": [
                ["主机名", "资产编码"],
                ["srv-up-01", "ZC-2026-002"],
            ]
        }
    )
    up3 = (
        await client.post(
            "/api/v1/excel/upload",
            files={"file": ("cn.xlsx", cn_bytes)},
            headers=hdr,
        )
    ).json()
    res3 = (
        await preview_and_commit(
            client,
            json={
                "upload_id": up3["upload_id"],
                "mode": "multi_sheet",
                "conflict_strategy": "overwrite",
            },
            headers=hdr,
        )
    ).json()
    assert res3["status"] == "completed", res3
    dev_after = (await client.get(f"/api/v1/devices/{dev['id']}", headers=hdr)).json()
    assert dev_after["asset_code"] == "ZC-2026-002"
    assert dev_after["device_type"] == "vm"  # unmapped/absent column preserved!

    # 4. Renaming hostname via matching asset_code updates hostname in place
    rename_bytes = _xlsx_bytes(
        {
            "02_设备": [
                ["hostname", "asset_code"],
                ["srv-up-01-renamed", "ZC-2026-002"],
            ]
        }
    )
    up4 = (
        await client.post(
            "/api/v1/excel/upload",
            files={"file": ("rename.xlsx", rename_bytes)},
            headers=hdr,
        )
    ).json()
    res4 = (
        await preview_and_commit(
            client,
            json={"upload_id": up4["upload_id"], "mode": "multi_sheet"},
            headers=hdr,
        )
    ).json()
    assert res4["status"] == "completed", res4
    devs_final = (await client.get("/api/v1/devices", headers=hdr)).json()
    assert devs_final["total"] == 1
    assert devs_final["items"][0]["hostname"] == "srv-up-01-renamed"


@pytest.mark.asyncio
async def test_wide_table_update_device_with_asset_code_synonym_and_preserves_device_type(
    client: AsyncClient, auth_headers
):
    tok = await _get_admin_token(client)
    hdr = auth_headers(tok)

    created = (
        await client.post(
            "/api/v1/devices",
            json={"hostname": "wide-vm-01", "device_type": "vm"},
            headers=hdr,
        )
    ).json()
    assert created["asset_code"] is None

    # Upload single-sheet Excel using "资产编码" + "序列号" + "机柜" without device_type column
    wide_bytes = _xlsx_bytes(
        {
            "台账更新": [
                ["hostname", "资产编码", "序列号", "机柜位置"],
                ["wide-vm-01", "ASSET-WIDE-888", "SN-WIDE-888", "SH-B02-U12"],
            ]
        }
    )
    up = (
        await client.post(
            "/api/v1/excel/upload",
            files={"file": ("wide_update.xlsx", wide_bytes)},
            headers=hdr,
        )
    ).json()
    assert up["detected_mode"] == "wide_table"
    assert up["suggested_mapping"].get("device_hostname") == "hostname"
    assert up["suggested_mapping"].get("asset_code") == "资产编码"
    assert up["suggested_mapping"].get("serial_number") == "序列号"
    assert up["suggested_mapping"].get("rack_location") == "机柜位置"

    # Simulate UI clearing an optional select (sending None in column_mapping)
    mapping_with_cleared = {**up["suggested_mapping"], "owner": None}
    committed = (
        await preview_and_commit(
            client,
            json={
                "upload_id": up["upload_id"],
                "mode": "wide_table",
                "conflict_strategy": "merge_non_empty",
                "sheet_name": "台账更新",
                "column_mapping": mapping_with_cleared,
                "store_unmapped_to_extra": True,
            },
            headers=hdr,
        )
    ).json()
    assert committed["status"] == "completed", committed
    assert committed["created_count"] == 0
    assert committed["updated_count"] == 1

    updated = (await client.get(f"/api/v1/devices/{created['id']}", headers=hdr)).json()
    assert updated["asset_code"] == "ASSET-WIDE-888"
    assert updated["serial_number"] == "SN-WIDE-888"
    assert updated["rack_location"] == "SH-B02-U12"
    assert updated["device_type"] == "vm"  # NOT clobbered back to "physical"!
    assert "资产编码" not in (updated["extra_attrs"] or {})


@pytest.mark.asyncio
async def test_cluster_hostname_composite_uniqueness_and_excel_isolation(
    client: AsyncClient, auth_headers
):
    """(hostname + cluster_name) is unique within a cluster, allowed across different clusters,
    and isolated during both wide-table and 6-sheet Excel imports/updates/exports."""
    tok = await _get_admin_token(client)
    hdr = auth_headers(tok)

    cl_a = (
        await client.post("/api/v1/clusters", json={"name": "k8s-cluster-A", "env": "prod"}, headers=hdr)
    ).json()
    cl_b = (
        await client.post("/api/v1/clusters", json={"name": "k8s-cluster-B", "env": "prod"}, headers=hdr)
    ).json()

    # 1. Create worker-01 in cluster-A
    dev_a = (
        await client.post(
            "/api/v1/devices",
            json={
                "hostname": "worker-01",
                "env": "prod",
                "description": "node-in-A",
                "cluster_ids": [cl_a["id"]],
            },
            headers=hdr,
        )
    ).json()
    await client.post(
        "/api/v1/nics",
        json={"device_id": dev_a["id"], "name": "eth0"},
        headers=hdr,
    )

    # Same hostname inside the SAME cluster-A must be rejected (409)
    dup_same_cluster = await client.post(
        "/api/v1/devices",
        json={"hostname": "worker-01", "cluster_ids": [cl_a["id"]]},
        headers=hdr,
    )
    assert dup_same_cluster.status_code == 409

    # 2. Wide-table upload for cluster-B's worker-01 (without env column!) must NOT overwrite cluster-A's worker-01
    wide_b = _xlsx_bytes(
        {
            "Sheet1": [
                ["集群名称", "主机名", "资产编码", "网卡名称", "IP地址", "备注"],
                ["k8s-cluster-B", "worker-01", "ZC-B-001", "eth0", "10.88.2.10", "node-in-B"],
            ]
        }
    )
    up_b = (
        await client.post("/api/v1/excel/upload", files={"file": ("b.xlsx", wide_b)}, headers=hdr)
    ).json()
    res_b = (
        await preview_and_commit(
            client,
            json={
                "upload_id": up_b["upload_id"],
                "mode": "wide_table",
                "sheet_name": "Sheet1",
                "column_mapping": up_b["suggested_mapping"],
            },
            headers=hdr,
        )
    ).json()
    assert res_b["status"] == "completed", res_b

    # Verify cluster-A's worker-01 is completely untouched
    dev_a_check = (await client.get(f"/api/v1/devices/{dev_a['id']}", headers=hdr)).json()
    assert dev_a_check["description"] == "node-in-A"
    assert dev_a_check["asset_code"] is None
    assert dev_a_check["cluster_names"] == ["k8s-cluster-A"]

    # Verify cluster-B now has its own worker-01
    devs_b = (
        await client.get("/api/v1/devices", params={"cluster_id": cl_b["id"]}, headers=hdr)
    ).json()["items"]
    assert len(devs_b) == 1
    dev_b = devs_b[0]
    assert dev_b["id"] != dev_a["id"]
    assert dev_b["hostname"] == "worker-01"
    assert dev_b["asset_code"] == "ZC-B-001"
    assert dev_b["description"] == "node-in-B"

    # Attaching cluster-B's worker-01 into cluster-A via API must also be blocked (409)
    attach_dup = await client.post(
        f"/api/v1/clusters/{cl_a['id']}/devices",
        json={"device_id": dev_b["id"]},
        headers=hdr,
    )
    assert attach_dup.status_code == 409

    # 3. Updating ONLY cluster-B's worker-01 via multi_sheet when both clusters have worker-01
    up_only_b_bytes = _xlsx_bytes(
        {
            "02_设备": [
                ["hostname", "cluster_names", "asset_code", "description"],
                ["worker-01", "k8s-cluster-B", "ZC-B-002", "updated-B-v2"],
            ]
        }
    )
    up_b2 = (
        await client.post("/api/v1/excel/upload", files={"file": ("b2.xlsx", up_only_b_bytes)}, headers=hdr)
    ).json()
    res_b2 = (
        await preview_and_commit(
            client,
            json={"upload_id": up_b2["upload_id"], "mode": "multi_sheet"},
            headers=hdr,
        )
    ).json()
    assert res_b2["status"] == "completed", res_b2
    assert res_b2["updated_count"] == 1

    assert (await client.get(f"/api/v1/devices/{dev_a['id']}", headers=hdr)).json()["description"] == "node-in-A"
    dev_b_v2 = (await client.get(f"/api/v1/devices/{dev_b['id']}", headers=hdr)).json()
    assert dev_b_v2["asset_code"] == "ZC-B-002"
    assert dev_b_v2["description"] == "updated-B-v2"

    # 4. 6-sheet export -> edit -> re-import round-trip with two clusters sharing worker-01 + eth0
    exp_all = (
        await client.post("/api/v1/excel/export", json={"mode": "multi_sheet"}, headers=hdr)
    ).content
    up_rt = (
        await client.post("/api/v1/excel/upload", files={"file": ("rt.xlsx", exp_all)}, headers=hdr)
    ).json()
    res_rt = (
        await preview_and_commit(
            client,
            json={"upload_id": up_rt["upload_id"], "mode": "multi_sheet"},
            headers=hdr,
        )
    ).json()
    assert res_rt["status"] == "completed", res_rt
    assert res_rt["failed_count"] == 0


@pytest.mark.asyncio
async def test_template_cluster_validation_and_roundtrip(client: AsyncClient, auth_headers):
    hdr = auth_headers(await _get_admin_token(client))
    template = (await client.get('/api/v1/excel/template', headers=hdr)).content
    uploaded = (await client.post('/api/v1/excel/upload', files={'file': ('template.xlsx', template)}, headers=hdr)).json()
    result = (await preview_and_commit(client, json={'upload_id': uploaded['upload_id'], 'mode': 'multi_sheet'}, headers=hdr)).json()
    assert result['failed_count'] == 0, result
    cluster = await client.post('/api/v1/clusters', json={'name': 'Other', 'env': 'prod'}, headers=hdr)
    assert cluster.status_code == 201, cluster.text

    cases = [
        ('04_IP', ['ip_address', 'device_hostname', 'nic_name', 'cluster_names'],
         ['10.20.1.88', 'prod-node-01', 'eth0', 'Missing'], '集群 \'Missing\' 不存在'),
        ('03_网卡', ['device_hostname', 'name', '集群名称'], ['prod-node-01', 'eth9', 'Missing'], '不存在'),
        ('03_网卡', ['device_hostname', 'name', '集群名称'], ['prod-node-01', 'eth9', 'Other'], '不存在'),
        ('06_URL', ['name', 'full_url', 'service_name', '集群名称', 'env'], ['bad', 'https://bad.example.com', 'order-api', 'Missing', 'prod'], '不存在'),
        ('06_URL', ['name', 'full_url', 'service_name', '集群名称', 'env'], ['bad', 'https://bad.example.com', 'order-api', 'Other', 'prod'], '不属于所填集群'),
        ('06_URL', ['name', 'full_url', 'service_name', '集群名称', 'env'], ['bad', 'https://bad.example.com', '', '生产核心K8s', 'prod'], '必须关联已存在的服务'),
    ]
    for sheet, columns, row, reason in cases:
        content = _xlsx_bytes({sheet: [columns, row]})
        uploaded = (await client.post('/api/v1/excel/upload', files={'file': ('invalid.xlsx', content)}, headers=hdr)).json()
        preview = (await client.post('/api/v1/excel/preview', json={'upload_id': uploaded['upload_id'], 'mode': 'multi_sheet'}, headers=hdr)).json()
        assert preview['error_count'] == 1, preview
        assert reason in preview['rows'][0]['reason'], preview
        assert preview['can_commit'] is False

    exported = (await client.post('/api/v1/excel/export', json={'mode': 'multi_sheet'}, headers=hdr)).content
    uploaded = (await client.post('/api/v1/excel/upload', files={'file': ('roundtrip.xlsx', exported)}, headers=hdr)).json()
    preview = (await client.post('/api/v1/excel/preview', json={'upload_id': uploaded['upload_id'], 'mode': 'multi_sheet'}, headers=hdr)).json()
    assert preview['error_count'] == 0, preview
