"""Regression coverage for the full-project review, using isolated fixtures."""

import io
import subprocess
import time
from pathlib import Path

import jwt
import pytest
import pytest_asyncio
from import_helpers import preview_and_commit
from openpyxl import Workbook, load_workbook
from sqlalchemy import select

from app.core.config import get_settings
from app.models.auth import Role
from app.services.excel_engine import generate_error_report_bytes
from app.services.seed import seed_all


@pytest_asyncio.fixture
async def admin(client):
    login = await client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "Admin123456"}
    )
    headers = {"Authorization": "Bearer " + login.json()["access_token"]}
    r = await client.post(
        "/api/v1/auth/change-password",
        headers=headers,
        json={"old_password": "Admin123456", "new_password": "AdminPassword2026"},
    )
    assert r.status_code == 200
    login = await client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "AdminPassword2026"}
    )
    return {"Authorization": "Bearer " + login.json()["access_token"]}


async def create(client, headers, path, body):
    res = await client.post("/api/v1/" + path, headers=headers, json=body)
    assert res.status_code < 300, res.text
    return res.json()


async def upload(client, headers, sheets):
    wb = Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    res = await client.post(
        "/api/v1/excel/upload", headers=headers, files={"file": ("review.xlsx", buf.getvalue())}
    )
    assert res.status_code == 200
    return {"upload_id": res.json()["upload_id"], "mode": "multi_sheet"}


@pytest.mark.asyncio
async def test_credentials_follow_current_asset_group_and_deletion(client, admin):
    a = await create(client, admin, "groups", {"name": "A", "code": "group-a"})
    b = await create(client, admin, "groups", {"name": "B", "code": "group-b"})
    roles = (await client.get("/api/v1/roles", headers=admin)).json()
    rid = next(r["id"] for r in roles if r["code"] == "group_admin")
    headers = []
    for group in [a, b]:
        await create(
            client,
            admin,
            "users",
            {
                "username": group["code"],
                "display_name": group["name"],
                "password": "TestPassword123",
                "must_change_password": False,
                "assignments": [{"group_id": group["id"], "role_id": rid}],
            },
        )
        tokens = await create(
            client, admin, "auth/login", {"username": group["code"], "password": "TestPassword123"}
        )
        headers.append({"Authorization": "Bearer " + tokens["access_token"]})
    dev = await create(client, admin, "devices", {"hostname": "node", "group_id": a["id"]})
    cred = await create(
        client,
        admin,
        "credentials",
        {
            "target_type": "device",
            "target_id": dev["id"],
            "purpose": "ssh",
            "secret": "test-secret",
        },
    )
    url = f"/api/v1/credentials/{cred['id']}"
    assert (
        await client.put(f"/api/v1/devices/{dev['id']}", headers=admin, json={"group_id": b["id"]})
    ).status_code == 200
    assert (await client.post(url + "/reveal", headers=headers[0])).status_code == 403
    assert (
        await client.put(url, headers=headers[0], json={"secret": "changed"})
    ).status_code == 403
    assert (await client.delete(url, headers=headers[0])).status_code == 403
    assert (await client.post(url + "/reveal", headers=headers[1])).json()[
        "secret"
    ] == "test-secret"
    # Also cover a credential deleted before its target moves to another group.
    await client.put(f"/api/v1/devices/{dev['id']}", headers=admin, json={"group_id": a["id"]})
    assert (await client.delete(url, headers=headers[0])).status_code == 200
    await client.put(f"/api/v1/devices/{dev['id']}", headers=admin, json={"group_id": b["id"]})
    restore = f"/api/v1/recycle-bin/credential/{cred['id']}/restore"
    assert (await client.post(restore, headers=headers[0])).status_code == 403
    assert (await client.post(restore, headers=headers[1])).status_code == 200
    assert (await client.delete(f"/api/v1/devices/{dev['id']}", headers=admin)).status_code == 200
    assert (await client.post(url + "/reveal", headers=headers[1])).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("reset", [False, True])
async def test_password_changes_revoke_access_and_refresh(client, admin, reset):
    user = await create(
        client,
        admin,
        "users",
        {
            "username": "person",
            "display_name": "Person",
            "password": "TestPassword123",
            "must_change_password": False,
        },
    )
    old = await create(
        client, admin, "auth/login", {"username": "person", "password": "TestPassword123"}
    )
    old_headers = {"Authorization": "Bearer " + old["access_token"]}
    if reset:
        await create(
            client,
            admin,
            f"users/{user['id']}/reset-password",
            {"new_password": "NewPassword123", "must_change_password": False},
        )
    else:
        await create(
            client,
            old_headers,
            "auth/change-password",
            {"old_password": "TestPassword123", "new_password": "NewPassword123"},
        )
    assert (await client.get("/api/v1/auth/me", headers=old_headers)).status_code == 401
    assert (
        await client.post("/api/v1/auth/refresh", json={"refresh_token": old["refresh_token"]})
    ).status_code == 401
    new = await create(
        client, admin, "auth/login", {"username": "person", "password": "NewPassword123"}
    )
    assert (
        await client.get(
            "/api/v1/auth/me", headers={"Authorization": "Bearer " + new["access_token"]}
        )
    ).status_code == 200


@pytest.mark.asyncio
async def test_seed_preserves_customized_builtin_permissions(db_session):
    role = (await db_session.execute(select(Role).where(Role.code == "group_admin"))).scalar_one()
    role.permissions = ["asset:read"]
    await db_session.commit()
    await seed_all(db_session)
    assert role.permissions == ["asset:read"]


@pytest.mark.asyncio
async def test_nic_cycles_rejected_and_parent_can_be_cleared(client, admin):
    dev = await create(client, admin, "devices", {"hostname": "node"})
    a = await create(client, admin, "nics", {"device_id": dev["id"], "name": "bond0"})
    b = await create(
        client, admin, "nics", {"device_id": dev["id"], "name": "bond1", "parent_nic_id": a["id"]}
    )
    c = await create(
        client, admin, "nics", {"device_id": dev["id"], "name": "eth0", "parent_nic_id": b["id"]}
    )
    for parent in [a["id"], b["id"], c["id"]]:
        assert (
            await client.put(
                f"/api/v1/nics/{a['id']}", headers=admin, json={"parent_nic_id": parent}
            )
        ).status_code == 400
    unchanged = await client.put(
        f"/api/v1/nics/{c['id']}", headers=admin, json={"description": "keep"}
    )
    assert unchanged.json()["parent_nic_id"] == b["id"]
    cleared = await client.put(
        f"/api/v1/nics/{c['id']}", headers=admin, json={"parent_nic_id": None}
    )
    assert cleared.json()["parent_nic_id"] is None


@pytest.mark.asyncio
async def test_import_keeps_environments_and_rejects_ambiguous_devices(client, admin):
    body = await upload(
        client,
        admin,
        {
            "01_集群": [["name", "env"], ["same", "prod"], ["same", "test"]],
            "05_服务与端点": [
                ["service_name", "env", "cluster_name"],
                ["svc", "prod", "same"],
                ["svc", "test", "same"],
            ],
            "02_设备": [
                ["hostname", "asset_code", "env", "cluster_names"],
                ["node", "A1", "prod", "same"],
                ["node", "A2", "test", "same"],
            ],
        },
    )
    res = await preview_and_commit(client, json=body, headers=admin)
    assert res.json()["failed_count"] == 0, res.text
    for endpoint in ["clusters", "services", "devices"]:
        rows = (await client.get("/api/v1/" + endpoint, headers=admin)).json()["items"]
        assert len(rows) == 2
        assert {r["env"] for r in rows} == {"prod", "test"}
    ambiguous = await upload(
        client, admin, {"02_设备": [["hostname", "description"], ["node", "wrong"]]}
    )
    res = await client.post("/api/v1/excel/preview", headers=admin, json=ambiguous)
    assert res.json()["error_count"] == 1
    assert "不唯一" in res.json()["errors"][0]["reason"]
    exact = await upload(
        client,
        admin,
        {"02_设备": [["hostname", "asset_code", "description"], ["node", "A1", "correct"]]},
    )
    assert (await preview_and_commit(client, json=exact, headers=admin)).json()[
        "updated_count"
    ] == 1
    rows = (await client.get("/api/v1/devices", headers=admin)).json()["items"]
    assert next(r for r in rows if r["asset_code"] == "A1")["description"] == "correct"
    assert next(r for r in rows if r["asset_code"] == "A2")["description"] is None


@pytest.mark.asyncio
async def test_import_preview_proof_required_bound_and_expiring(client, admin):
    body = await upload(client, admin, {"01_集群": [["name", "env"], ["cluster", "prod"]]})
    assert (await client.post("/api/v1/excel/commit", json=body, headers=admin)).status_code == 409
    preview = (await client.post("/api/v1/excel/preview", json=body, headers=admin)).json()
    signed = {**body, "preview_token": preview["preview_token"]}
    assert (
        await client.post(
            "/api/v1/excel/commit", json={**signed, "conflict_strategy": "skip"}, headers=admin
        )
    ).status_code == 409
    other = await upload(client, admin, {"01_集群": [["name"], ["another"]]})
    assert (
        await client.post(
            "/api/v1/excel/commit", json={**signed, "upload_id": other["upload_id"]}, headers=admin
        )
    ).status_code == 409
    settings = get_settings()
    payload = jwt.decode(
        preview["preview_token"], settings.jwt_secret_key, algorithms=[settings.jwt_algorithm]
    )
    for update in [{"sub": "9999"}, {"exp": int(time.time()) - 1}]:
        token = jwt.encode(
            {**payload, **update}, settings.jwt_secret_key, algorithm=settings.jwt_algorithm
        )
        assert (
            await client.post(
                "/api/v1/excel/commit", json={**signed, "preview_token": token}, headers=admin
            )
        ).status_code == 409
    assert (await client.post("/api/v1/excel/commit", json=signed, headers=admin)).json()[
        "created_count"
    ] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["multi_sheet", "wide_table"])
async def test_export_writes_formulas_as_literal_text(client, admin, mode):
    await create(client, admin, "devices", {"hostname": "=1+1"})
    await create(
        client,
        admin,
        "urls",
        {"name": "=1+1", "full_url": "https://example.com", "description": "=2+2"},
    )
    res = await client.post("/api/v1/excel/export", headers=admin, json={"mode": mode})
    wb = load_workbook(io.BytesIO(res.content), data_only=False)
    cells = [cell for sheet in wb for row in sheet for cell in row]
    assert any(cell.value == "=1+1" for cell in cells)
    assert not any(cell.data_type == "f" for cell in cells)


def test_error_report_writes_formula_as_literal():
    content = generate_error_report_bytes([{"natural_key": "=1+1", "reason": "=2+2"}])
    wb = load_workbook(io.BytesIO(content), data_only=False)
    assert wb.active["D2"].value == "=1+1"
    assert wb.active["D2"].data_type == "s"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url", ["https://example.com:invalid", "https://example.com:99999", "https://[bad"]
)
async def test_invalid_url_returns_validation_error(client, admin, url):
    res = await client.post(
        "/api/v1/urls", headers=admin, json={"name": "invalid", "full_url": url}
    )
    assert res.status_code == 400
    good = await create(
        client, admin, "urls", {"name": "good", "full_url": "https://example.com:8443"}
    )
    assert (
        await client.put(f"/api/v1/urls/{good['id']}", headers=admin, json={"full_url": url})
    ).status_code == 400


def test_offline_build_without_env(tmp_path):
    """Exercise the actual script without Docker/network or producing an image bundle."""
    root = Path(__file__).resolve().parents[2]
    deploy = tmp_path / "deploy"
    scripts = deploy / "scripts"
    scripts.mkdir(parents=True)
    script = scripts / "export-offline.sh"
    script.write_text((root / "deploy/scripts/export-offline.sh").read_text())
    binary = tmp_path / "bin"
    binary.mkdir()
    docker = binary / "docker"
    docker.write_text(
        '#!/bin/bash\nif [[ "$1" == compose ]]; then\n test -n "$CSM_SECRET_KEYS" || exit 10\n echo build-config-ok\n exit 0\nfi\nexit 42\n'
    )
    docker.chmod(0o755)
    import os

    env = {**os.environ, "PATH": f"{binary}:" + os.environ["PATH"]}
    env.pop("CSM_SECRET_KEYS", None)
    result = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, check=False
    )
    assert "build-config-ok" in result.stdout
    assert result.returncode == 42  # stopped before pull/save; no deployment side effects


@pytest.mark.asyncio
async def test_excel_rejects_nic_cycle(client, admin):
    dev = await create(client, admin, "devices", {"hostname": "nic-node"})
    bond = await create(client, admin, "nics", {"device_id": dev["id"], "name": "bond0"})
    await create(
        client, admin, "nics", {"device_id": dev["id"], "name": "eth0", "parent_nic_id": bond["id"]}
    )
    body = await upload(
        client,
        admin,
        {
            "03_网卡": [
                ["device_hostname", "name", "parent_nic_name"],
                ["nic-node", "bond0", "eth0"],
            ]
        },
    )
    result = await preview_and_commit(client, json=body, headers=admin)
    assert result.json()["status"] == "rolled_back"
    assert result.json()["failed_count"] == 1
    assert (await client.get(f"/api/v1/nics/{bond['id']}", headers=admin)).json()[
        "parent_nic_id"
    ] is None


@pytest.mark.asyncio
async def test_preview_does_not_authorize_changed_file_or_revoked_permissions(
    client, admin, db_session
):
    from app.models.auth import UserGroupRole
    from app.services.excel_engine import UPLOAD_STAGING_DIR

    body = await upload(client, admin, {"01_集群": [["name"], ["pending"]]})
    preview = (await client.post("/api/v1/excel/preview", json=body, headers=admin)).json()
    signed = {**body, "preview_token": preview["preview_token"]}
    path = UPLOAD_STAGING_DIR / (body["upload_id"] + ".xlsx")
    original = path.read_bytes()
    try:
        path.write_bytes(original + b"changed")
        assert (
            await client.post("/api/v1/excel/commit", json=signed, headers=admin)
        ).status_code == 409
    finally:
        path.write_bytes(original)
    from sqlalchemy import delete

    await db_session.execute(delete(UserGroupRole))
    await db_session.commit()
    assert (
        await client.post("/api/v1/excel/commit", json=signed, headers=admin)
    ).status_code == 403


def test_access_token_has_no_extra_expiry_window():
    from app.core.security import decode_token

    settings = get_settings()
    token = jwt.encode(
        {"exp": int(time.time()) - 1},
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )
    with pytest.raises(jwt.ExpiredSignatureError):
        decode_token(token)


@pytest.mark.asyncio
async def test_search_preserves_same_named_cluster_ids(client, admin):
    clusters = [
        await create(client, admin, "clusters", {"name": "app", "env": env})
        for env in ("prod", "test")
    ]
    await create(
        client,
        admin,
        "devices",
        {
            "hostname": "shared-worker",
            "cluster_ids": [c["id"] for c in clusters],
        },
    )
    search = await client.get("/api/v1/search", params={"q": "shared-worker"}, headers=admin)
    hit = search.json()["groups"][0]["items"][0]
    assert hit["clusters"] == [
        {"id": c["id"], "name": c["name"], "env": c["env"]} for c in clusters
    ]


@pytest.mark.asyncio
async def test_excel_group_transfer_requires_both_groups(client, admin):
    source = await create(client, admin, "groups", {"name": "Source", "code": "source"})
    dest = await create(client, admin, "groups", {"name": "Dest", "code": "dest"})
    cluster = await create(client, admin, "clusters", {"name": "shared"})
    device = await create(
        client,
        admin,
        "devices",
        {
            "hostname": "shared-host",
            "group_id": source["id"],
            "cluster_ids": [cluster["id"]],
        },
    )
    roles = (await client.get("/api/v1/roles", headers=admin)).json()
    role = next(r["id"] for r in roles if r["code"] == "ops_editor")
    login = {"username": "dest_editor", "password": "EditorPassword123"}
    await create(
        client,
        admin,
        "users",
        {
            **login,
            "display_name": "Editor",
            "must_change_password": False,
            "assignments": [{"group_id": dest["id"], "role_id": role}],
            "cluster_assignments": [{"cluster_id": cluster["id"], "role_id": role}],
        },
    )
    token = await create(client, admin, "auth/login", login)
    headers = {"Authorization": "Bearer " + token["access_token"]}
    for target in ("dest", ""):
        body = await upload(
            client,
            headers,
            {
                "02_设备": [
                    ["hostname", "cluster_names", "group_code"],
                    ["shared-host", "shared", target],
                ]
            },
        )
        body["conflict_strategy"] = "overwrite"
        preview = await create(client, headers, "excel/preview", body)
        assert not preview["can_commit"]
        assert "权限" in preview["errors"][0]["reason"]
    saved = await client.get(f"/api/v1/devices/{device['id']}", headers=admin)
    assert saved.json()["group_id"] == source["id"]


@pytest.mark.asyncio
async def test_wide_import_links_endpoint_and_url_in_mapped_zone(client, admin, db_session):
    from app.models.assets import IPAddress, ServiceEndpoint, UrlEntry

    zone = await create(client, admin, "network-zones", {"name": "Isolated", "code": "isolated"})
    address = "10.2.3.4"
    await create(client, admin, "ips", {"ip_address": address})
    columns = ["network_zone_code", "ip_address", "service_name", "port", "full_url"]
    body = await upload(
        client,
        admin,
        {"Sheet1": [columns, ["isolated", address, "api", 443, "https://api.example.com"]]},
    )
    body.update(mode="wide_table", sheet_name="Sheet1", column_mapping={c: c for c in columns})
    result = await preview_and_commit(client, headers=admin, json=body)
    assert result.json()["failed_count"] == 0, result.text
    ip_id = (
        await db_session.execute(
            select(IPAddress.id).where(IPAddress.network_zone_id == zone["id"])
        )
    ).scalar_one()
    assert (await db_session.execute(select(ServiceEndpoint.ip_id))).scalar_one() == ip_id
    assert (await db_session.execute(select(UrlEntry.entry_ip_id))).scalar_one() == ip_id


@pytest.mark.asyncio
async def test_postgres_cluster_hostname_writers_serialize(db_session):
    import asyncio

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.assets import Cluster, ClusterDevice, Device
    from app.services.assets import get_default_zone_id, has_cluster_hostname_conflict

    if db_session.bind.dialect.name != "postgresql":
        pytest.skip("Row locks require PostgreSQL")
    cluster = Cluster(name="concurrent")
    device = Device(hostname="worker", network_zone_id=await get_default_zone_id(db_session))
    db_session.add_all([cluster, device])
    await db_session.commit()
    assert not await has_cluster_hostname_conflict(db_session, "worker", [cluster.id])
    db_session.add(ClusterDevice(cluster_id=cluster.id, device_id=device.id))
    await db_session.flush()
    async with AsyncSession(db_session.bind) as other:
        await other.execute(select(Cluster.id))
        waiter = asyncio.create_task(has_cluster_hostname_conflict(other, "worker", [cluster.id]))
        try:
            done, _ = await asyncio.wait({waiter}, timeout=0.2)
        finally:
            await db_session.commit()
        assert await asyncio.wait_for(waiter, 5)
        assert not done
