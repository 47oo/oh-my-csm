"""Excel bidirectional import/export engine: 8-sheet standard template, wide-table column mapping, Dry-run, and error report."""

from __future__ import annotations

import io
import ipaddress
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException, status
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from sqlalchemy import delete, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import AuthContext
from app.models.assets import (
    NIC,
    Cluster,
    ClusterDevice,
    Device,
    IPAddress,
    Service,
    ServiceEndpoint,
    Subnet,
    UrlEntry,
)
from app.models.audit import ImportBatch
from app.models.port_mappings import (
    PortMapping,
    PortMappingWhitelistGroup,
    WhitelistEntry,
    WhitelistGroup,
)
from app.models.system import NetworkZone, OpsGroup
from app.schemas.excel import (
    ExcelCommitOut,
    ExcelPreviewOut,
    ExcelPreviewRequest,
    ExcelRowResult,
    ExcelUploadOut,
    UploadedSheetInfo,
    WideFieldMeta,
)
from app.services.assets import (
    build_duplicate_hostname_warning,
    ensure_cluster_hostname_unique,
    format_ip_str,
    get_default_zone_id,
    load_device_cluster_labels,
    match_subnet_for_ip,
    normalize_cidr,
    normalize_ip,
    normalize_mac,
    parse_full_url,
    require_device_group_change,
    validate_ip_in_subnet,
    validate_nic_parent,
)
from app.services.audit import record_audit
from app.services.port_mappings import (
    PortRange,
    apply_whitelist_group_read_filter,
    ensure_port_mapping_no_conflict,
    ensure_utc,
    format_display_cidr,
    format_endpoint,
    format_port_range,
    normalize_access_policy,
    normalize_endpoint_addr,
    normalize_protocol,
    normalize_source_cidr,
    parse_port_spec,
    require_whitelist_group_write_permission,
    validate_port_pair,
)
from app.services.scope import apply_scope_filter, resolve_scope

UPLOAD_STAGING_DIR = Path("/tmp/oh_my_csm_uploads")
UPLOAD_STAGING_DIR.mkdir(parents=True, exist_ok=True)

SHEET_DEFINITIONS: list[tuple[str, list[tuple[str, str]], list[Any]]] = [
    (
        "01_集群",
        [
            ("name", "集群名称*"),
            ("code", "集群编码"),
            ("cluster_type", "集群类型"),
            ("env", "环境(prod/test/dev)"),
            ("status", "状态(in_use/standby)"),
            ("owner", "负责人"),
            ("group_code", "归属分组编码"),
            ("network_zone_code", "网络域编码"),
            ("description", "备注"),
        ],
        ["生产核心K8s", "prod-k8s-01", "K8s", "prod", "in_use", "张三", "", "default", "示例集群"],
    ),
    (
        "02_设备",
        [
            ("hostname", "主机名*"),
            ("asset_code", "资产编号"),
            ("serial_number", "序列号SN"),
            ("device_type", "设备类型(physical/vm/switch)"),
            ("env", "环境"),
            ("status", "状态"),
            ("os_info", "操作系统"),
            ("spec_summary", "配置摘要"),
            ("rack_location", "机房机柜"),
            ("owner", "负责人"),
            ("cluster_names", "所属集群(逗号分隔)"),
            ("group_code", "归属分组编码"),
            ("network_zone_code", "网络域编码"),
            ("description", "备注"),
        ],
        [
            "prod-node-01",
            "AST-2026-001",
            "SN0001",
            "physical",
            "prod",
            "in_use",
            "Rocky Linux 9.4",
            "32C 128G",
            "BJ-A01-U10",
            "张三",
            "生产核心K8s",
            "",
            "default",
            "示例物理机",
        ],
    ),
    (
        "03_网卡",
        [
            ("device_hostname", "所属设备主机名*"),
            ("name", "网卡名*"),
            ("nic_type", "网卡类型(business/ipmi/bond/virtual)"),
            ("parent_nic_name", "上级Bond网卡名"),
            ("mac_address", "MAC地址"),
            ("speed_mbps", "速率Mbps"),
            ("vlan_id", "VLAN"),
            ("bond_mode", "Bond模式"),
            ("switch_port", "上联交换机口"),
            ("status", "状态(up/down)"),
            ("description", "备注"),
            ("cluster_names", "所属设备集群(逗号分隔)"),
        ],
        ["prod-node-01", "bond0", "bond", "", "aa:bb:cc:dd:ee:01", 10000, 120, "mode4-802.3ad", "SW01:GE1/0/1", "up", "示例聚合口", "生产核心K8s"],
    ),
    (
        "04_IP",
        [
            ("ip_address", "IP地址*"),
            ("ip_type", "IP类型(host/vip/reserved/gateway)"),
            ("status", "状态(allocated/reserved/free)"),
            ("network_zone_code", "网络域编码"),
            ("subnet_cidr", "所属网段CIDR(可自动匹配)"),
            ("device_hostname", "绑定设备主机名"),
            ("nic_name", "绑定网卡名"),
            ("is_primary", "是否主IP(true/false)"),
            ("usage", "用途"),
            ("group_code", "归属分组编码"),
            ("description", "备注"),
            ("cluster_names", "绑定设备集群(可选)"),
        ],
        ["10.20.1.10", "host", "allocated", "default", "", "prod-node-01", "bond0", "true", "节点业务主IP", "", "", "生产核心K8s"],
    ),
    (
        "05_服务与端点",
        [
            ("service_name", "服务名称*"),
            ("service_type", "服务类型(application/database/middleware/gateway)"),
            ("env", "环境"),
            ("status", "状态"),
            ("version", "版本"),
            ("owner", "负责人"),
            ("group_code", "归属分组编码"),
            ("cluster_name", "运行集群名"),
            ("device_hostname", "运行设备主机名"),
            ("ip_address", "监听IP"),
            ("port", "监听端口"),
            ("protocol", "协议(http/https/tcp/grpc)"),
            ("endpoint_role", "端点角色"),
            ("description", "备注"),
        ],
        ["order-api", "application", "prod", "in_use", "v1.2.0", "李四", "", "生产核心K8s", "prod-node-01", "10.20.1.10", 8080, "http", "api", ""],
    ),
    (
        "06_URL",
        [
            ("name", "URL入口名称*"),
            ("full_url", "完整URL*"),
            ("access_type", "访问类型(internal/external/vpn)"),
            ("service_name", "关联服务名称"),
            ("entry_ip", "入口IP"),
            ("env", "环境"),
            ("status", "状态"),
            ("ssl_expires_at", "SSL到期日(YYYY-MM-DD)"),
            ("group_code", "归属分组编码"),
            ("description", "备注"),
            ("cluster_names", "关联服务集群(逗号分隔)"),
        ],
        ["订单生产入口", "https://order.example.com/api", "external", "order-api", "10.20.1.10", "prod", "in_use", "2027-06-30", "", "", "生产核心K8s"],
    ),
    (
        "07_端口映射",
        [
            ("name", "映射名称*"),
            ("public_ip", "公网IP或域名*"),
            ("protocol", "协议(tcp/udp/tcp_udp)*"),
            ("public_port", "公网端口或端口段*"),
            ("private_ip", "私网IP或地址"),
            ("private_port", "私网端口或端口段(空同公网)"),
            ("access_policy", "访问策略(whitelist_only/public_open)"),
            ("whitelist_groups", "引用白名单地址组(逗号分隔)"),
            ("gateway_name", "边界网关/设备"),
            ("private_cluster_name", "目标集群名"),
            ("private_device_hostname", "目标设备主机名"),
            ("service_name", "目标服务名"),
            ("env", "环境"),
            ("status", "状态"),
            ("owner", "负责人"),
            ("ticket_no", "工单号"),
            ("expires_at", "到期日(YYYY-MM-DD)"),
            ("group_code", "归属分组编码"),
            ("description", "备注"),
        ],
        [
            "订单网关HTTPS映射",
            "203.0.113.10",
            "tcp",
            "443",
            "10.20.1.10",
            "8080",
            "whitelist_only",
            "办公出口白名单",
            "边界防火墙-01",
            "生产核心K8s",
            "prod-node-01",
            "order-api",
            "prod",
            "in_use",
            "张三",
            "CHG-2026-001",
            "",
            "",
            "示例端口映射",
        ],
    ),
    (
        "08_白名单",
        [
            ("target_type", "归属类型(group/mapping)*"),
            ("target_name", "白名单组名或映射名称*"),
            ("source_cidr", "源IP或CIDR(空地址组留空)"),
            ("label", "来源说明"),
            ("is_enabled", "是否启用(true/false)"),
            ("ticket_no", "工单号"),
            ("expires_at", "到期日(YYYY-MM-DD)"),
            ("group_code", "地址组归属分组编码(空为公共组)"),
            ("description", "备注"),
        ],
        [
            "group",
            "办公出口白名单",
            "198.51.100.0/24",
            "公司总部办公出口",
            "true",
            "CHG-2026-001",
            "",
            "",
            "示例可复用白名单地址组",
        ],
    ),
]

STANDARD_SHEET_NAMES = {s[0] for s in SHEET_DEFINITIONS}

WIDE_FIELDS: list[WideFieldMeta] = [
    WideFieldMeta(key="cluster_name", label="集群名称"),
    WideFieldMeta(key="device_hostname", label="设备主机名"),
    WideFieldMeta(key="asset_code", label="资产编号/编码"),
    WideFieldMeta(key="serial_number", label="序列号 SN"),
    WideFieldMeta(key="device_type", label="设备类型"),
    WideFieldMeta(key="os_info", label="操作系统"),
    WideFieldMeta(key="spec_summary", label="配置摘要"),
    WideFieldMeta(key="rack_location", label="机房机柜"),
    WideFieldMeta(key="status", label="状态"),
    WideFieldMeta(key="nic_name", label="网卡名称"),
    WideFieldMeta(key="mac_address", label="MAC 地址"),
    WideFieldMeta(key="vlan_id", label="VLAN ID"),
    WideFieldMeta(key="ip_address", label="IP 地址"),
    WideFieldMeta(key="ip_type", label="IP 类型"),
    WideFieldMeta(key="service_name", label="服务名称"),
    WideFieldMeta(key="port", label="服务端口"),
    WideFieldMeta(key="protocol", label="协议"),
    WideFieldMeta(key="url_name", label="URL 入口名"),
    WideFieldMeta(key="full_url", label="完整 URL"),
    WideFieldMeta(key="access_type", label="内外网类型"),
    WideFieldMeta(key="env", label="环境"),
    WideFieldMeta(key="owner", label="负责人"),
    WideFieldMeta(key="group_code", label="归属分组编码"),
    WideFieldMeta(key="network_zone_code", label="网络域编码"),
    WideFieldMeta(key="description", label="备注"),
]

WIDE_HEADER_HINTS: dict[str, list[str]] = {
    "cluster_name": ["集群名称", "业务集群", "所属集群", "集群", "cluster_name", "cluster"],
    "device_hostname": ["设备主机名", "主机名", "服务器名", "设备名称", "设备名", "主机", "服务器", "设备", "device_hostname", "hostname"],
    "asset_code": ["资产编号", "资产编码", "固资编号", "固资编码", "资产号", "asset_code", "asset"],
    "serial_number": ["序列号sn", "序列号", "设备sn", "serial_number", "serial", "sn"],
    "device_type": ["设备类型", "主机类型", "device_type"],
    "os_info": ["操作系统", "系统版本", "os_info"],
    "spec_summary": ["配置摘要", "硬件配置", "配置", "规格", "spec_summary", "spec"],
    "rack_location": ["机房机柜", "机柜位置", "所在机柜", "机柜", "机房", "位置", "rack_location", "rack"],
    "status": ["运行状态", "资产状态", "状态", "status"],
    "nic_name": ["网卡名称", "网卡名", "网卡口", "网卡", "接口", "nic_name", "nic"],
    "mac_address": ["mac地址", "物理地址", "mac_address", "mac"],
    "vlan_id": ["vlan_id", "vlan"],
    "ip_address": ["ip地址", "内网ip", "业务ip", "管理ip", "ip_address", "ip", "地址"],
    "ip_type": ["ip类型", "ip_type", "vip"],
    "service_name": ["服务名称", "应用名称", "应用名", "服务名", "服务", "应用", "service_name", "service"],
    "port": ["服务端口", "监听端口", "端口号", "端口", "port"],
    "protocol": ["协议", "protocol"],
    "url_name": ["url入口名", "入口名称", "入口名", "站点名", "url名称", "url_name"],
    "full_url": ["完整url", "访问地址", "链接地址", "full_url", "url", "域名", "链接"],
    "access_type": ["内外网类型", "访问类型", "内外网", "access_type", "access"],
    "env": ["所属环境", "环境", "env"],
    "owner": ["负责人", "维护人", "责任人", "owner"],
    "group_code": ["归属分组编码", "归属分组", "运维分组", "业务组", "分组", "group_code", "group"],
    "network_zone_code": ["网络域编码", "网络域", "安全域", "network_zone_code", "network_zone"],
    "description": ["备注", "说明", "描述", "description", "desc"],
}

EXTRA_SHEET_SYNONYMS: dict[str, dict[str, str]] = {
    "02_设备": {
        "资产编码": "asset_code",
        "固资编号": "asset_code",
        "固资编码": "asset_code",
        "资产号": "asset_code",
        "主机": "hostname",
        "服务器名": "hostname",
        "设备名": "hostname",
        "设备名称": "hostname",
        "序列号": "serial_number",
        "sn": "serial_number",
        "配置": "spec_summary",
        "机柜": "rack_location",
        "机柜位置": "rack_location",
        "所属集群": "cluster_names",
        "集群": "cluster_names",
        "集群名称": "cluster_names",
        "归属分组": "group_code",
        "网络域": "network_zone_code",
    },
    "03_网卡": {
        "cluster_name": "cluster_names",
        "所属集群": "cluster_names",
        "集群": "cluster_names",
        "集群名称": "cluster_names",
    },
    "04_IP": {
        "所属集群": "cluster_names",
        "集群": "cluster_names",
        "集群名称": "cluster_names",
    },
    "06_URL": {
        "cluster_name": "cluster_names",
        "所属集群": "cluster_names",
        "集群": "cluster_names",
        "集群名称": "cluster_names",
    },
}


def _strip_header_label(raw: str) -> str:
    s = re.sub(r"\(.*?\)|（.*?）", "", raw.strip())
    return s.replace("*", "").strip().lower()


def _build_sheet_header_aliases() -> dict[str, dict[str, str]]:
    aliases: dict[str, dict[str, str]] = {}
    for sheet_name, cols, _ in SHEET_DEFINITIONS:
        mapping: dict[str, str] = {}
        for key, label in cols:
            mapping[key.lower()] = key
            mapping[label.strip().lower()] = key
            stripped = _strip_header_label(label)
            if stripped:
                mapping[stripped] = key
        for syn, target_key in EXTRA_SHEET_SYNONYMS.get(sheet_name, {}).items():
            mapping[syn.lower()] = target_key
        aliases[sheet_name] = mapping
    return aliases


SHEET_HEADER_ALIASES = _build_sheet_header_aliases()


def _hint_matches_header(hint: str, header_low: str) -> bool:
    if hint == header_low:
        return True
    # Short pure-ASCII tokens like "ip", "sn", "mac", "env", "url" must match on Latin boundaries
    # so "ip" never matches inside "description" or "vip".
    if hint.isascii() and hint.isalpha() and len(hint) <= 3:
        return bool(re.search(rf"(?<![a-z]){re.escape(hint)}(?![a-z])", header_low))
    return hint in header_low


def _clean_cell(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    return str(val).strip()


def _parse_int(val: Any) -> int | None:
    s = _clean_cell(val)
    if not s:
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def _parse_bool(val: Any) -> bool:
    return _clean_cell(val).lower() in {"1", "true", "yes", "y", "是"}


def _parse_date(val: Any) -> datetime | None:
    if isinstance(val, datetime):
        return val
    s = _clean_cell(val)
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _workbook_bytes(wb: Workbook) -> bytes:
    """All exported cells are data. Preserve user text without executing Excel formulas."""
    for sheet in wb:
        for row in sheet:
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def generate_standard_template_bytes() -> bytes:
    wb = Workbook()
    # Remove default sheet
    wb.remove(wb.active)

    header_fill = PatternFill(start_color="1677FF", end_color="1677FF", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    sub_fill = PatternFill(start_color="E6F4FF", end_color="E6F4FF", fill_type="solid")

    for sheet_name, cols, example in SHEET_DEFINITIONS:
        ws = wb.create_sheet(title=sheet_name)
        ws.append([c[0] for c in cols])
        ws.append([c[1] for c in cols])
        ws.append(example)
        ws.freeze_panes = "A3"
        for col_idx in range(1, len(cols) + 1):
            cell1 = ws.cell(row=1, column=col_idx)
            cell1.fill = header_fill
            cell1.font = header_font
            cell2 = ws.cell(row=2, column=col_idx)
            cell2.fill = sub_fill
            ws.column_dimensions[cell1.column_letter].width = 20

    return _workbook_bytes(wb)


def generate_error_report_bytes(errors: list[dict[str, Any]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "导入错误清单"
    ws.append(["Sheet", "行号", "资产类型", "自然键/标识", "错误原因"])
    header_fill = PatternFill(start_color="D03050", end_color="D03050", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    for idx in range(1, 6):
        c = ws.cell(row=1, column=idx)
        c.fill = header_fill
        c.font = header_font
        ws.column_dimensions[c.column_letter].width = 24
    ws.column_dimensions["E"].width = 48

    for err in errors:
        ws.append(
            [
                err.get("sheet", ""),
                err.get("row_num", ""),
                err.get("entity_type", ""),
                err.get("natural_key", ""),
                err.get("reason", ""),
            ]
        )

    return _workbook_bytes(wb)


def save_and_inspect_upload(filename: str, content: bytes) -> ExcelUploadOut:
    try:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"无法解析 Excel 文件（请上传标准 .xlsx 文件）: {exc}",
        ) from exc

    upload_id = uuid.uuid4().hex
    target_path = UPLOAD_STAGING_DIR / f"{upload_id}.xlsx"
    meta_path = UPLOAD_STAGING_DIR / f"{upload_id}.name"
    target_path.write_bytes(content)
    meta_path.write_text(filename, encoding="utf-8")

    sheets: list[UploadedSheetInfo] = []
    for sname in wb.sheetnames:
        ws = wb[sname]
        rows_iter = ws.iter_rows(values_only=True)
        first = next(rows_iter, None)
        headers = [_clean_cell(c) for c in (first or [])]
        non_empty_headers = [h for h in headers if h]
        samples: list[dict[str, Any]] = []
        row_count = 0
        for row in rows_iter:
            vals = [_clean_cell(c) for c in row]
            if not any(vals):
                continue
            row_count += 1
            if len(samples) < 5:
                samples.append({headers[i]: vals[i] for i in range(min(len(headers), len(vals))) if headers[i]})
        sheets.append(
            UploadedSheetInfo(
                name=sname,
                headers=non_empty_headers,
                row_count=row_count,
                sample_rows=samples,
            )
        )
    wb.close()

    detected_mode = "multi_sheet" if any(s.name in STANDARD_SHEET_NAMES for s in sheets) else "wide_table"

    # Suggest column mapping for the first sheet if wide_table (scored by exact match then hint length)
    suggested: dict[str, str] = {}
    if sheets:
        first_headers = sheets[0].headers
        candidates: list[tuple[int, int, int, str, str]] = []
        for f_idx, (field_key, hints) in enumerate(WIDE_HEADER_HINTS.items()):
            for h_idx, h in enumerate(first_headers):
                low = _strip_header_label(h)
                best_score: tuple[int, int] | None = None
                for hint in hints:
                    if _hint_matches_header(hint, low):
                        score = (1 if hint == low else 0, len(hint))
                        if best_score is None or score > best_score:
                            best_score = score
                if best_score is not None:
                    candidates.append((best_score[0], best_score[1], -f_idx - h_idx, field_key, h))
        candidates.sort(reverse=True)
        used_fields: set[str] = set()
        used_headers: set[str] = set()
        for _, _, _, field_key, h in candidates:
            if field_key not in used_fields and h not in used_headers:
                suggested[field_key] = h
                used_fields.add(field_key)
                used_headers.add(h)

    return ExcelUploadOut(
        upload_id=upload_id,
        filename=filename,
        detected_mode=detected_mode,
        sheets=sheets,
        wide_fields=WIDE_FIELDS,
        suggested_mapping=suggested,
    )


def _normalize_sheet_header(sheet_name: str, raw_header: str) -> str:
    cleaned = raw_header.strip()
    if not cleaned:
        return ""
    alias_map = SHEET_HEADER_ALIASES.get(sheet_name)
    if not alias_map:
        return cleaned
    low = cleaned.lower()
    if low in alias_map:
        return alias_map[low]
    stripped = _strip_header_label(cleaned)
    if stripped in alias_map:
        return alias_map[stripped]
    return cleaned


def _read_sheet_dicts(ws: Any, sheet_name: str = "") -> list[tuple[int, dict[str, str]]]:
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    raw_headers = [_clean_cell(c) for c in rows[0]]
    headers = [_normalize_sheet_header(sheet_name, h) for h in raw_headers]
    alias_map = SHEET_HEADER_ALIASES.get(sheet_name, {})
    start_idx = 1
    # Standard template has human-readable Chinese subtitle in row 2
    if len(rows) > 1:
        row2 = [_clean_cell(c) for c in rows[1]]
        non_empty_row2 = [x for x in row2 if x]
        is_subtitle_row = any("*" in x for x in non_empty_row2) or (
            bool(alias_map)
            and bool(non_empty_row2)
            and all(
                (x.lower() in alias_map or _strip_header_label(x) in alias_map)
                and _normalize_sheet_header(sheet_name, x) == headers[idx]
                for idx, x in enumerate(row2)
                if x and idx < len(headers)
            )
        )
        if is_subtitle_row:
            start_idx = 2
    out: list[tuple[int, dict[str, str]]] = []
    for idx in range(start_idx, len(rows)):
        vals = [_clean_cell(c) for c in rows[idx]]
        if not any(vals):
            continue
        rec = {headers[i]: vals[i] for i in range(min(len(headers), len(vals))) if headers[i]}
        out.append((idx + 1, rec))
    return out


NON_NULLABLE_DEFAULTS: dict[str, str] = {
    "device_type": "physical",
    "status": "in_use",
    "nic_type": "business",
    "ip_type": "host",
    "service_type": "application",
    "access_type": "internal",
}


def _apply_field_update(
    obj: Any,
    updates: dict[str, Any],
    strategy: str,
) -> bool:
    changed = False
    for k, v in updates.items():
        if strategy == "merge_non_empty" and (v is None or v == ""):
            continue
        if (v is None or v == "") and (k in NON_NULLABLE_DEFAULTS or k in {"hostname", "name"}):
            continue
        current = getattr(obj, k)
        if isinstance(current, datetime) and isinstance(v, datetime) and ensure_utc(current) == ensure_utc(v):
            continue
        if current != v:
            setattr(obj, k, v)
            changed = True
    return changed


PM_IMPORT_COLUMNS = {
    "group_id": "group_code",
    "gateway_device_id": "gateway_name",
    "public_ip_id": "public_ip",
    "public_ip_text": "public_ip",
    "public_port_start": "public_port",
    "public_port_end": "public_port",
    "private_ip_id": "private_ip",
    "private_ip_text": "private_ip",
    "private_port_start": "private_port",
    "private_port_end": "private_port",
    "private_device_id": "private_device_hostname",
    "private_cluster_id": "private_cluster_name",
    "service_id": "service_name",
}

UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{32}$")


async def run_excel_import(
    db: AsyncSession,
    auth: AuthContext,
    req: ExcelPreviewRequest,
    *,
    commit_mode: bool,
) -> ExcelPreviewOut | ExcelCommitOut:
    if not UPLOAD_ID_RE.match(req.upload_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的上传会话 ID",
        )
    staging_root = UPLOAD_STAGING_DIR.resolve()
    xlsx_path = (staging_root / f"{req.upload_id}.xlsx").resolve()
    name_path = (staging_root / f"{req.upload_id}.name").resolve()
    if xlsx_path.parent != staging_root or name_path.parent != staging_root:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="非法的上传会话路径",
        )
    if not xlsx_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="上传会话已过期或不存在，请重新上传 Excel 文件",
        )
    filename = name_path.read_text(encoding="utf-8") if name_path.exists() else "upload.xlsx"

    wb = load_workbook(xlsx_path, read_only=True, data_only=True)

    # Pre-load lookup maps
    groups_by_code = {
        g.code: g.id
        for g in (
            await db.execute(select(OpsGroup).where(OpsGroup.deleted_at.is_(None)))
        )
        .scalars()
        .all()
    }
    zones_by_code = {
        z.code: z.id
        for z in (
            await db.execute(select(NetworkZone).where(NetworkZone.deleted_at.is_(None)))
        )
        .scalars()
        .all()
    }
    default_zone_id = await get_default_zone_id(db)

    # Normalize input into ordered lists of (sheet, row_num, payload_dict)
    stage_rows: dict[str, list[tuple[str, int, dict[str, Any]]]] = {
        "cluster": [],
        "device": [],
        "nic": [],
        "ip": [],
        "service": [],
        "url": [],
        "whitelist_group_entry": [],
        "port_mapping": [],
        "mapping_whitelist_entry": [],
    }

    if req.mode == "multi_sheet":
        sheet_to_stage = {
            "01_集群": "cluster",
            "02_设备": "device",
            "03_网卡": "nic",
            "04_IP": "ip",
            "05_服务与端点": "service",
            "06_URL": "url",
            "07_端口映射": "port_mapping",
        }
        for sname, stage_key in sheet_to_stage.items():
            if sname in wb.sheetnames:
                for row_num, rec in _read_sheet_dicts(wb[sname], sname):
                    stage_rows[stage_key].append((sname, row_num, rec))
        if "08_白名单" in wb.sheetnames:
            for row_num, rec in _read_sheet_dicts(wb["08_白名单"], "08_白名单"):
                tt = str(rec.get("target_type") or "").strip().lower()
                if tt in {"mapping", "port_mapping", "端口映射"}:
                    stage_rows["mapping_whitelist_entry"].append(("08_白名单", row_num, rec))
                else:
                    stage_rows["whitelist_group_entry"].append(("08_白名单", row_num, rec))
    else:
        sname = req.sheet_name or wb.sheetnames[0]
        if sname not in wb.sheetnames:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Sheet '{sname}' 不存在")
        mapped_sources = set(req.column_mapping.values())
        def _pick_mapped(src: dict[str, str], mapping_map: dict[str, str]) -> dict[str, Any]:
            return {
                stage_k: src[wide_k]
                for wide_k, stage_k in mapping_map.items()
                if wide_k in src
            }

        for row_num, raw_rec in _read_sheet_dicts(wb[sname]):
            mapped: dict[str, str] = {}
            for target_k, source_h in req.column_mapping.items():
                if source_h:
                    mapped[target_k] = raw_rec.get(source_h, "")
            extra_kv: dict[str, Any] = {}
            if req.store_unmapped_to_extra:
                for k, v in raw_rec.items():
                    if k not in mapped_sources and v != "":
                        extra_kv[k] = v

            if mapped.get("cluster_name"):
                cl_rec = _pick_mapped(
                    mapped,
                    {
                        "cluster_name": "name",
                        "env": "env",
                        "owner": "owner",
                        "group_code": "group_code",
                        "network_zone_code": "network_zone_code",
                    },
                )
                stage_rows["cluster"].append((sname, row_num, cl_rec))
            if mapped.get("device_hostname"):
                dev_rec = _pick_mapped(
                    mapped,
                    {
                        "device_hostname": "hostname",
                        "asset_code": "asset_code",
                        "serial_number": "serial_number",
                        "device_type": "device_type",
                        "os_info": "os_info",
                        "spec_summary": "spec_summary",
                        "rack_location": "rack_location",
                        "status": "status",
                        "env": "env",
                        "owner": "owner",
                        "cluster_name": "cluster_names",
                        "group_code": "group_code",
                        "network_zone_code": "network_zone_code",
                        "description": "description",
                    },
                )
                dev_rec["_extra_attrs"] = extra_kv
                stage_rows["device"].append((sname, row_num, dev_rec))
            if mapped.get("device_hostname") and mapped.get("nic_name"):
                nic_rec = _pick_mapped(
                    mapped,
                    {
                        "device_hostname": "device_hostname",
                        "nic_name": "name",
                        "mac_address": "mac_address",
                        "vlan_id": "vlan_id",
                        "cluster_name": "cluster_names",
                        "env": "env",
                    },
                )
                stage_rows["nic"].append((sname, row_num, nic_rec))
            if mapped.get("ip_address"):
                ip_rec = _pick_mapped(
                    mapped,
                    {
                        "ip_address": "ip_address",
                        "ip_type": "ip_type",
                        "device_hostname": "device_hostname",
                        "nic_name": "nic_name",
                        "cluster_name": "cluster_names",
                        "env": "env",
                        "group_code": "group_code",
                        "network_zone_code": "network_zone_code",
                        "description": "usage",
                    },
                )
                stage_rows["ip"].append((sname, row_num, ip_rec))
            if mapped.get("service_name"):
                svc_rec = _pick_mapped(
                    mapped,
                    {
                        "service_name": "service_name",
                        "network_zone_code": "network_zone_code",
                        "env": "env",
                        "owner": "owner",
                        "group_code": "group_code",
                        "cluster_name": "cluster_name",
                        "device_hostname": "device_hostname",
                        "ip_address": "ip_address",
                        "port": "port",
                        "protocol": "protocol",
                    },
                )
                stage_rows["service"].append((sname, row_num, svc_rec))
            if mapped.get("full_url"):
                url_rec = _pick_mapped(
                    mapped,
                    {
                        "url_name": "name",
                        "network_zone_code": "network_zone_code",
                        "cluster_name": "cluster_names",
                        "full_url": "full_url",
                        "access_type": "access_type",
                        "service_name": "service_name",
                        "ip_address": "entry_ip",
                        "env": "env",
                        "group_code": "group_code",
                        "description": "description",
                    },
                )
                stage_rows["url"].append((sname, row_num, url_rec))
    wb.close()

    def _resolve_group(code: str) -> int | None:
        if code:
            if code not in groups_by_code:
                raise ValueError(f"归属分组编码 '{code}' 不存在")
            return groups_by_code[code]
        return req.default_group_id

    def _resolve_zone(code: str) -> int:
        if code:
            if code not in zones_by_code:
                raise ValueError(f"网络域编码 '{code}' 不存在")
            return zones_by_code[code]
        return default_zone_id

    def _check_import_perm(
        group_id: int | None,
        cluster_ids: list[int] | None = None,
    ) -> None:
        if group_id is not None:
            if auth.has_permission_in_group(
                "excel:import", group_id
            ) and auth.has_permission_in_group("asset:write", group_id):
                return
            raise ValueError("缺少所填归属分组的 excel:import / asset:write 权限")
        if auth.has_permission_in_group("excel:import", None) and auth.has_permission_in_group(
            "asset:write", None
        ):
            return
        if cluster_ids and all(
            auth.has_permission_in_cluster("excel:import", cid)
            and auth.has_permission_in_cluster("asset:write", cid)
            for cid in cluster_ids
        ):
            return
        raise ValueError("缺少目标分组或集群的 excel:import / asset:write 权限")

    async def _require_existing_perm(
        entity_type: str, obj_id: int, obj_gid: int | None
    ) -> None:
        if auth.has_permission_in_group("excel:import", obj_gid) and auth.has_permission_in_group(
            "asset:write", obj_gid
        ):
            return
        imp_scope = await resolve_scope(db, auth, "excel:import")
        wrt_scope = await resolve_scope(db, auth, "asset:write")
        if imp_scope.allows(entity_type, obj_id, obj_gid) and wrt_scope.allows(
            entity_type, obj_id, obj_gid
        ):
            return
        raise ValueError(f"无权操作已有 {entity_type} 记录（超出当前分组或集群授权范围）")

    results: list[ExcelRowResult] = []
    batch_obj: ImportBatch | None = None

    # Use a savepoint so preview mode rolls back cleanly without leaving any writes!
    outer_sp = await db.begin_nested()
    try:
        if commit_mode:
            batch_obj = ImportBatch(
                user_id=auth.user.id,
                filename=filename,
                mode=req.mode,
                conflict_strategy=req.conflict_strategy,
                error_mode=req.error_mode,
                status="running",
            )
            db.add(batch_obj)
            await db.flush()

        async def _named_id(model: Any, name: str, env: str | None, *, exact: bool = False) -> int | None:
            if not name:
                return None
            clean_env = (env or "").strip() or None
            rows = (
                await db.execute(
                    select(model.id, model.env).where(model.name == name, model.deleted_at.is_(None))
                )
            ).all()
            if not rows:
                return None
            if clean_env is not None:
                exact_matches = [r[0] for r in rows if r[1] == clean_env]
                if len(exact_matches) > 1:
                    raise ValueError(f"名称 '{name}' 对应多个环境，请明确填写环境")
                if len(exact_matches) == 1:
                    return exact_matches[0]
                if not exact and len(rows) == 1 and rows[0][1] is None:
                    return rows[0][0]
                return None
            # When env is omitted/empty: if only one record with this name exists, match it
            # rather than duplicating an env=None shadow record in wide-table / partial imports.
            if len(rows) == 1:
                return rows[0][0]
            null_env_matches = [r[0] for r in rows if r[1] is None]
            if exact and len(null_env_matches) == 1:
                return null_env_matches[0]
            raise ValueError(f"名称 '{name}' 对应多个环境，请明确填写环境")

        async def _cluster(name: str, rec: dict, *, exact: bool = False) -> int | None:
            return await _named_id(Cluster, name, rec.get("env"), exact=exact)

        async def _service(name: str, rec: dict, *, exact: bool = False) -> int | None:
            return await _named_id(Service, name, rec.get("env"), exact=exact)

        async def _load_active_device_clusters(device_ids: list[int]) -> dict[int, set[int]]:
            if not device_ids:
                return {}
            links = (
                await db.execute(
                    select(ClusterDevice.device_id, ClusterDevice.cluster_id)
                    .join(Cluster, Cluster.id == ClusterDevice.cluster_id)
                    .where(
                        ClusterDevice.device_id.in_(device_ids),
                        Cluster.deleted_at.is_(None),
                    )
                )
            ).all()
            out_map: dict[int, set[int]] = {}
            for did, cid in links:
                out_map.setdefault(did, set()).add(cid)
            return out_map

        async def _resolve_row_cluster_ids(rec: dict[str, Any]) -> list[int]:
            raw_cl = (rec.get("cluster_names") or rec.get("cluster_name") or "").strip()
            if not raw_cl:
                return []
            resolved: list[int] = []
            for cname in [c.strip() for c in raw_cl.replace("，", ",").split(",") if c.strip()]:
                cid = await _cluster(cname, rec)
                if cid is None:
                    raise ValueError(f"引用的集群 '{cname}' 不存在")
                if cid not in resolved:
                    resolved.append(cid)
            return resolved

        async def _device(
            host: str,
            rec: dict[str, Any],
            *,
            identity: bool = False,
            seen_ids: set[int] | None = None,
            target_cids: list[int] | None = None,
        ) -> tuple[int, int | None] | None:
            req_cids = set(
                target_cids
                if target_cids is not None
                else await _resolve_row_cluster_ids(rec)
            )
            asset_code = (rec.get("asset_code") or "").strip() if identity else ""
            serial = (rec.get("serial_number") or "").strip() if identity else ""
            if asset_code or serial:
                terms = []
                if asset_code:
                    terms.append(Device.asset_code == asset_code)
                if serial:
                    terms.append(Device.serial_number == serial)
                id_rows = (
                    await db.execute(
                        select(Device.id, Device.group_id).where(
                            Device.deleted_at.is_(None),
                            or_(*terms),
                        )
                    )
                ).all()
                if len(id_rows) > 1:
                    raise ValueError(
                        f"设备 '{host}' 的资产编号与序列号分别命中了不同设备，存在冲突"
                    )
                if len(id_rows) == 1:
                    matched_id, matched_gid = id_rows[0][0], id_rows[0][1]
                    if req_cids:
                        existing_cl_map = await _load_active_device_clusters([matched_id])
                        existing_cids = existing_cl_map.get(matched_id, set())
                        if existing_cids and not (existing_cids & req_cids):
                            raise ValueError(
                                f"设备 '{host}' 的资产编号或序列号已被其他集群设备占用"
                            )
                    return (matched_id, matched_gid)

            if not host:
                return None
            host_rows = (
                await db.execute(
                    select(
                        Device.id,
                        Device.group_id,
                        Device.env,
                        Device.asset_code,
                        Device.serial_number,
                    ).where(
                        Device.deleted_at.is_(None),
                        Device.hostname == host,
                    )
                )
            ).all()
            if not host_rows:
                return None

            dev_cids = await _load_active_device_clusters([r[0] for r in host_rows])
            row_env = (rec.get("env") or "").strip() or None

            if req_cids:
                # Composite natural key: (hostname + cluster). Never match a device belonging ONLY to other clusters!
                in_cluster = [r for r in host_rows if dev_cids.get(r[0], set()) & req_cids]
                if in_cluster:
                    candidates = in_cluster
                    if row_env is not None and len(candidates) > 1:
                        env_filtered = [r for r in candidates if r[2] == row_env]
                        if env_filtered:
                            candidates = env_filtered
                elif identity:
                    # Only an unclustered orphan device (not yet assigned to any cluster and not created in this batch)
                    # may be claimed into the target cluster; devices in other clusters are strictly isolated.
                    candidates = [
                        r
                        for r in host_rows
                        if not dev_cids.get(r[0])
                        and (not seen_ids or r[0] not in seen_ids)
                        and (row_env is None or r[2] == row_env or r[2] is None)
                    ]
                else:
                    candidates = []
            else:
                if row_env is not None:
                    exact_env = [r for r in host_rows if r[2] == row_env]
                    if exact_env:
                        candidates = exact_env
                    elif identity:
                        candidates = [r for r in host_rows if r[2] is None]
                    else:
                        candidates = []
                else:
                    candidates = list(host_rows)

            if identity and seen_ids and (asset_code or serial):
                filtered = []
                for r in candidates:
                    rid, _, _, r_ac, r_sn = r
                    if rid in seen_ids:
                        ac_conflict = bool(asset_code and r_ac and r_ac != asset_code)
                        sn_conflict = bool(serial and r_sn and r_sn != serial)
                        if ac_conflict or sn_conflict:
                            continue
                    filtered.append(r)
                candidates = filtered

            if not candidates:
                return None
            if len(candidates) > 1:
                if identity and (asset_code or serial):
                    unassigned = [
                        r
                        for r in candidates
                        if (not asset_code or not r[3]) and (not serial or not r[4])
                    ]
                    if len(unassigned) == 1:
                        return (unassigned[0][0], unassigned[0][1])
                raise ValueError(f"设备 '{host}' 匹配不唯一，请使用资产编号/SN、所属集群或明确环境")
            return (candidates[0][0], candidates[0][1])

        nic_id_cache: dict[tuple[int, str], int] = {
            (did, nname): nid
            for nid, did, nname in (
                await db.execute(select(NIC.id, NIC.device_id, NIC.name).where(NIC.deleted_at.is_(None)))
            ).all()
        }
        ip_id_cache: dict[tuple[int, str], int] = {
            (zid, format_ip_str(addr)): iid
            for iid, zid, addr in (
                await db.execute(
                    select(IPAddress.id, IPAddress.network_zone_id, IPAddress.ip_address).where(
                        IPAddress.deleted_at.is_(None)
                    )
                )
            ).all()
        }
        def _try_lookup_ip_id(raw_ip_text: str, zone_code: str) -> int | None:
            cleaned = raw_ip_text.strip()
            if not cleaned:
                return None
            try:
                norm = normalize_ip(cleaned)
            except HTTPException:
                return None
            return ip_id_cache.get((_resolve_zone(zone_code), norm))

        async def _audit_if_commit(
            action: str, etype: str, obj_id: int, label: str, gid: int | None,
            *, before: dict | None = None, after: dict | None = None,
        ):
            if commit_mode and batch_obj is not None:
                await record_audit(
                    db,
                    action=f"import_{action}",
                    before=before,
                    after=after,
                    target_type=etype,
                    target_id=obj_id,
                    target_label=label,
                    group_id=gid,
                    import_batch_id=batch_obj.id,
                    auth=auth,
                )

        # ---- Stage 1: Clusters ----
        for sname, row_num, rec in stage_rows["cluster"]:
            name = (rec.get("name") or "").strip()
            key = name or f"row-{row_num}"
            row_sp = await db.begin_nested()
            try:
                if not name:
                    raise ValueError("集群名称不能为空")
                gid = _resolve_group(rec.get("group_code") or "")
                zid = _resolve_zone(rec.get("network_zone_code") or "")
                env = rec.get("env") or None
                existing_id = await _cluster(name, rec, exact=True)
                if existing_id is not None:
                    existing = await db.get(Cluster, existing_id)
                    assert existing is not None
                    await _require_existing_perm("cluster", existing.id, existing.group_id)
                    if req.conflict_strategy == "skip":
                        results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="cluster", natural_key=key, operation="skip", reason="已存在"))
                    else:
                        changed = _apply_field_update(
                            existing,
                            {
                                "code": rec.get("code") or None,
                                "cluster_type": rec.get("cluster_type") or None,
                                "env": env,
                                "status": rec.get("status") or None,
                                "owner": rec.get("owner") or None,
                                "description": rec.get("description") or None,
                            },
                            req.conflict_strategy,
                        )
                        existing.updated_by = auth.user.id
                        await db.flush()
                        op_type = "update" if changed else "skip"
                        if changed:
                            await _audit_if_commit("update", "cluster", existing.id, existing.name, existing.group_id)
                        results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="cluster", natural_key=key, operation=op_type))
                else:
                    _check_import_perm(gid)
                    obj = Cluster(
                        name=name,
                        code=rec.get("code") or None,
                        cluster_type=rec.get("cluster_type") or None,
                        env=env,
                        status=rec.get("status") or "in_use",
                        owner=rec.get("owner") or None,
                        group_id=gid,
                        network_zone_id=zid,
                        description=rec.get("description") or None,
                        created_by=auth.user.id,
                        updated_by=auth.user.id,
                    )
                    db.add(obj)
                    await db.flush()
                    await _audit_if_commit("create", "cluster", obj.id, obj.name, obj.group_id)
                    results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="cluster", natural_key=key, operation="create"))
                await row_sp.commit()
            except (ValueError, HTTPException, SQLAlchemyError) as exc:
                await row_sp.rollback()
                reason = exc.detail if isinstance(exc, HTTPException) else str(exc)
                results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="cluster", natural_key=key, operation="error", reason=str(reason)))

        # ---- Stage 2: Devices ----
        seen_device_ids: set[int] = set()
        stage2_preview_checks: list[tuple[int, int, str]] = []
        for sname, row_num, rec in stage_rows["device"]:
            hostname = (rec.get("hostname") or "").strip()
            key = hostname or f"row-{row_num}"
            row_sp = await db.begin_nested()
            try:
                if not hostname:
                    raise ValueError("设备主机名不能为空")
                gid = _resolve_group(rec.get("group_code") or "")
                target_cids = await _resolve_row_cluster_ids(rec)
                _check_import_perm(gid, target_cids or None)
                for cl_id in target_cids:
                    cl_obj = await db.get(Cluster, cl_id)
                    assert cl_obj is not None
                    await _require_existing_perm("cluster", cl_obj.id, cl_obj.group_id)
                zid = _resolve_zone(rec.get("network_zone_code") or "")
                extra_kv = rec.get("_extra_attrs") or {}

                existing_dev_info = await _device(
                    hostname,
                    rec,
                    identity=True,
                    seen_ids=seen_device_ids,
                    target_cids=target_cids,
                )
                row_op: Any = "skip"
                final_hostname = hostname
                if existing_dev_info is not None:
                    target_dev_id = existing_dev_info[0]
                    existing = await db.get(Device, target_dev_id, with_for_update=True)
                    assert existing is not None
                    await _require_existing_perm("device", existing.id, existing.group_id)
                    existing_cl_map = await _load_active_device_clusters([target_dev_id])
                    combined_cids = existing_cl_map.get(target_dev_id, set()) | set(target_cids)
                    await ensure_cluster_hostname_unique(
                        db,
                        existing.hostname if req.conflict_strategy == "skip" else hostname,
                        combined_cids,
                        exclude_device_id=target_dev_id,
                    )
                    seen_device_ids.add(target_dev_id)
                    if req.conflict_strategy == "skip":
                        row_op = "skip"
                        final_hostname = existing.hostname
                        results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="device", natural_key=key, operation="skip", reason="已存在"))
                    else:
                        dev_updates: dict[str, Any] = {"hostname": hostname}
                        for col_key in (
                            "asset_code",
                            "serial_number",
                            "device_type",
                            "env",
                            "status",
                            "os_info",
                            "spec_summary",
                            "rack_location",
                            "owner",
                            "description",
                        ):
                            if col_key in rec:
                                dev_updates[col_key] = rec.get(col_key) or None
                        if "group_code" in rec and (rec.get("group_code") or req.conflict_strategy == "overwrite"):
                            require_device_group_change(auth, existing.group_id, gid)
                            dev_updates["group_id"] = gid
                        if "network_zone_code" in rec and rec.get("network_zone_code"):
                            dev_updates["network_zone_id"] = zid
                        if extra_kv:
                            dev_updates["extra_attrs"] = {**(existing.extra_attrs or {}), **extra_kv}
                        changed = _apply_field_update(
                            existing,
                            dev_updates,
                            req.conflict_strategy,
                        )
                        existing.updated_by = auth.user.id
                        await db.flush()
                        op_type = "update" if changed else "skip"
                        row_op = op_type
                        final_hostname = existing.hostname
                        if changed:
                            await _audit_if_commit("update", "device", existing.id, existing.hostname, existing.group_id)
                        results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="device", natural_key=key, operation=op_type))
                else:
                    await ensure_cluster_hostname_unique(db, hostname, target_cids)
                    target_dev = Device(
                        hostname=hostname,
                        asset_code=rec.get("asset_code") or None,
                        serial_number=rec.get("serial_number") or None,
                        device_type=rec.get("device_type") or "physical",
                        env=rec.get("env") or None,
                        status=rec.get("status") or "in_use",
                        os_info=rec.get("os_info") or None,
                        spec_summary=rec.get("spec_summary") or None,
                        rack_location=rec.get("rack_location") or None,
                        owner=rec.get("owner") or None,
                        group_id=gid,
                        network_zone_id=zid,
                        description=rec.get("description") or None,
                        extra_attrs=extra_kv,
                        created_by=auth.user.id,
                        updated_by=auth.user.id,
                    )
                    db.add(target_dev)
                    await db.flush()
                    target_dev_id = target_dev.id
                    seen_device_ids.add(target_dev_id)
                    row_op = "create"
                    await _audit_if_commit("create", "device", target_dev_id, hostname, gid)
                    results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="device", natural_key=key, operation="create"))

                # All target clusters were authorized before matching the device.
                for cl_id in target_cids:
                    link_exists = (
                        await db.execute(
                            select(ClusterDevice.cluster_id).where(
                                ClusterDevice.cluster_id == cl_id,
                                ClusterDevice.device_id == target_dev_id,
                            )
                        )
                    ).scalar_one_or_none()
                    if link_exists is None:
                        db.add(ClusterDevice(cluster_id=cl_id, device_id=target_dev_id))
                await db.flush()
                await row_sp.commit()
                if not commit_mode and row_op in {"create", "update"}:
                    stage2_preview_checks.append((len(results) - 1, target_dev_id, final_hostname))
            except (ValueError, HTTPException, SQLAlchemyError) as exc:
                await row_sp.rollback()
                reason = exc.detail if isinstance(exc, HTTPException) else str(exc)
                results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="device", natural_key=key, operation="error", reason=str(reason)))

        if not commit_mode and stage2_preview_checks:
            preview_read_scope = await resolve_scope(db, auth, "asset:read")
            final_cl_map = await _load_active_device_clusters(
                [dev_id for _, dev_id, _ in stage2_preview_checks]
            )
            for res_idx, dev_id, dev_host in stage2_preview_checks:
                if results[res_idx].reason:
                    continue
                dup_warn = await build_duplicate_hostname_warning(
                    db,
                    dev_host,
                    final_cl_map.get(dev_id, set()),
                    scope=preview_read_scope,
                    exclude_device_id=dev_id,
                )
                if dup_warn:
                    results[res_idx].reason = dup_warn

        # ---- Stage 3: NICs (support Bond parent_nic_name) ----
        for sname, row_num, rec in stage_rows["nic"]:
            dhost = (rec.get("device_hostname") or "").strip()
            nname = (rec.get("name") or "").strip()
            key = f"{dhost}:{nname}"
            row_sp = await db.begin_nested()
            try:
                if not dhost or not nname:
                    raise ValueError("所属设备主机名与网卡名均不能为空")
                target_cids = await _resolve_row_cluster_ids(rec)
                dev_info = await _device(dhost, rec, target_cids=target_cids)
                if dev_info is None:
                    raise ValueError(f"所属设备 '{dhost}' 不存在")
                dev_id, dev_gid = dev_info
                await _require_existing_perm("device", dev_id, dev_gid)
                mac = normalize_mac(rec.get("mac_address") or None)
                parent_name = (rec.get("parent_nic_name") or "").strip()
                parent_id: int | None = None
                if parent_name:
                    parent_id = nic_id_cache.get((dev_id, parent_name))
                    if parent_id is None:
                        raise ValueError(f"上级聚合网卡 '{parent_name}' 在设备 '{dhost}' 上不存在（请将聚合口放在成员口之前）")

                existing_nic_id = nic_id_cache.get((dev_id, nname))
                if existing_nic_id is not None:
                    if req.conflict_strategy == "skip":
                        results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="nic", natural_key=key, operation="skip", reason="已存在"))
                    else:
                        existing = await db.get(NIC, existing_nic_id)
                        assert existing is not None
                        await validate_nic_parent(db, existing.id, parent_id, dev_id)
                        changed = _apply_field_update(
                            existing,
                            {
                                "nic_type": rec.get("nic_type") or None,
                                "parent_nic_id": parent_id,
                                "mac_address": mac,
                                "speed_mbps": _parse_int(rec.get("speed_mbps")),
                                "vlan_id": _parse_int(rec.get("vlan_id")),
                                "bond_mode": rec.get("bond_mode") or None,
                                "switch_port": rec.get("switch_port") or None,
                                "status": rec.get("status") or None,
                                "description": rec.get("description") or None,
                            },
                            req.conflict_strategy,
                        )
                        existing.updated_by = auth.user.id
                        await db.flush()
                        op_type = "update" if changed else "skip"
                        if changed:
                            await _audit_if_commit("update", "nic", existing.id, key, dev_gid)
                        results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="nic", natural_key=key, operation=op_type))
                else:
                    obj = NIC(
                        device_id=dev_id,
                        parent_nic_id=parent_id,
                        name=nname,
                        nic_type=rec.get("nic_type") or "business",
                        mac_address=mac,
                        speed_mbps=_parse_int(rec.get("speed_mbps")),
                        vlan_id=_parse_int(rec.get("vlan_id")),
                        bond_mode=rec.get("bond_mode") or None,
                        switch_port=rec.get("switch_port") or None,
                        status=rec.get("status") or "up",
                        description=rec.get("description") or None,
                        created_by=auth.user.id,
                        updated_by=auth.user.id,
                    )
                    db.add(obj)
                    await db.flush()
                    nic_id_cache[(dev_id, nname)] = obj.id
                    await _audit_if_commit("create", "nic", obj.id, key, dev_gid)
                    results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="nic", natural_key=key, operation="create"))
                await row_sp.commit()
            except (ValueError, HTTPException, SQLAlchemyError) as exc:
                await row_sp.rollback()
                reason = exc.detail if isinstance(exc, HTTPException) else str(exc)
                results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="nic", natural_key=key, operation="error", reason=str(reason)))

        # ---- Stage 4: IPs ----
        for sname, row_num, rec in stage_rows["ip"]:
            raw_ip = (rec.get("ip_address") or "").strip()
            key = raw_ip or f"row-{row_num}"
            row_sp = await db.begin_nested()
            try:
                if not raw_ip:
                    raise ValueError("IP 地址不能为空")
                ip_str = normalize_ip(raw_ip)
                zid = _resolve_zone(rec.get("network_zone_code") or "")
                gid = _resolve_group(rec.get("group_code") or "")

                nic_id: int | None = None
                nic_dev_id: int | None = None
                nic_dev_gid: int | None = None
                dhost = (rec.get("device_hostname") or "").strip()
                nname = (rec.get("nic_name") or "").strip()
                target_cids = await _resolve_row_cluster_ids(rec)
                if dhost and nname:
                    dev_info = await _device(dhost, rec, target_cids=target_cids)
                    if dev_info is None:
                        raise ValueError(f"绑定设备 '{dhost}' 不存在")
                    dev_id, dev_gid = dev_info
                    nic_id = nic_id_cache.get((dev_id, nname))
                    if nic_id is None:
                        raise ValueError(f"绑定网卡 '{dhost}:{nname}' 不存在")
                    nic_dev_id = dev_id
                    nic_dev_gid = dev_gid
                    await _require_existing_perm("device", dev_id, dev_gid)
                    if gid is None:
                        gid = dev_gid

                if nic_dev_id is None:
                    _check_import_perm(gid)
                else:
                    # Also validate explicit group_code if provided separately
                    if rec.get("group_code"):
                        _check_import_perm(gid)
                    _ = nic_dev_gid

                subnet_id: int | None = None
                cidr_raw = (rec.get("subnet_cidr") or "").strip()
                if cidr_raw:
                    cidr_norm = normalize_cidr(cidr_raw)
                    validate_ip_in_subnet(ip_str, cidr_norm)
                    sub = (
                        await db.execute(
                            select(Subnet).where(
                                Subnet.network_zone_id == zid,
                                Subnet.cidr == cidr_norm,
                                Subnet.deleted_at.is_(None),
                            )
                        )
                    ).scalar_one_or_none()
                    if sub is None:
                        raise ValueError(f"指定网段 '{cidr_norm}' 在目标网络域不存在")
                    subnet_id = sub.id
                else:
                    matched = await match_subnet_for_ip(db, zid, ip_str)
                    subnet_id = matched.id if matched else None

                existing_ip_id = ip_id_cache.get((zid, ip_str))
                if existing_ip_id is not None:
                    existing = await db.get(IPAddress, existing_ip_id)
                    assert existing is not None
                    await _require_existing_perm("ip", existing.id, existing.group_id)
                    if req.conflict_strategy == "skip":
                        results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="ip", natural_key=ip_str, operation="skip", reason="已存在"))
                    else:
                        changed = _apply_field_update(
                            existing,
                            {
                                "subnet_id": subnet_id,
                                "nic_id": nic_id,
                                "ip_type": rec.get("ip_type") or None,
                                "status": rec.get("status") or None,
                                "usage": rec.get("usage") or None,
                                "description": rec.get("description") or None,
                            },
                            req.conflict_strategy,
                        )
                        existing.updated_by = auth.user.id
                        await db.flush()
                        op_type = "update" if changed else "skip"
                        if changed:
                            await _audit_if_commit("update", "ip", existing.id, ip_str, existing.group_id)
                        results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="ip", natural_key=ip_str, operation=op_type))
                else:
                    obj = IPAddress(
                        network_zone_id=zid,
                        subnet_id=subnet_id,
                        nic_id=nic_id,
                        group_id=gid,
                        ip_address=ip_str,
                        ip_type=rec.get("ip_type") or "host",
                        is_primary=_parse_bool(rec.get("is_primary")),
                        status=rec.get("status") or "allocated",
                        usage=rec.get("usage") or None,
                        description=rec.get("description") or None,
                        created_by=auth.user.id,
                        updated_by=auth.user.id,
                    )
                    db.add(obj)
                    await db.flush()
                    ip_id_cache[(zid, ip_str)] = obj.id
                    await _audit_if_commit("create", "ip", obj.id, ip_str, gid)
                    results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="ip", natural_key=ip_str, operation="create"))
                await row_sp.commit()
            except (ValueError, HTTPException, SQLAlchemyError) as exc:
                await row_sp.rollback()
                reason = exc.detail if isinstance(exc, HTTPException) else str(exc)
                results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="ip", natural_key=key, operation="error", reason=str(reason)))

        # ---- Stage 5: Services & Endpoints ----
        for sname, row_num, rec in stage_rows["service"]:
            svc_name = (rec.get("service_name") or "").strip()
            key = svc_name or f"row-{row_num}"
            row_sp = await db.begin_nested()
            try:
                if not svc_name:
                    raise ValueError("服务名称不能为空")
                gid = _resolve_group(rec.get("group_code") or "")
                cname_single = (rec.get("cluster_name") or "").strip()
                target_cid = await _cluster(cname_single, rec)
                target_cids = [target_cid] if target_cid is not None else None
                _check_import_perm(gid, target_cids)

                existing_svc_id = await _service(svc_name, rec, exact=True)
                if existing_svc_id is not None:
                    svc_id = existing_svc_id
                    existing = await db.get(Service, existing_svc_id)
                    assert existing is not None
                    await _require_existing_perm("service", existing.id, existing.group_id)
                    if req.conflict_strategy == "skip":
                        op_type: Any = "skip"
                    else:
                        changed = _apply_field_update(
                            existing,
                            {
                                "service_type": rec.get("service_type") or None,
                                "env": rec.get("env") or None,
                                "status": rec.get("status") or None,
                                "version": rec.get("version") or None,
                                "owner": rec.get("owner") or None,
                                "description": rec.get("description") or None,
                            },
                            req.conflict_strategy,
                        )
                        existing.updated_by = auth.user.id
                        op_type = "update" if changed else "skip"
                        if changed:
                            await _audit_if_commit("update", "service", existing.id, existing.name, existing.group_id)
                else:
                    svc_obj = Service(
                        name=svc_name,
                        service_type=rec.get("service_type") or "application",
                        env=rec.get("env") or None,
                        status=rec.get("status") or "in_use",
                        version=rec.get("version") or None,
                        owner=rec.get("owner") or None,
                        group_id=gid,
                        description=rec.get("description") or None,
                        created_by=auth.user.id,
                        updated_by=auth.user.id,
                    )
                    db.add(svc_obj)
                    await db.flush()
                    svc_id = svc_obj.id
                    await _audit_if_commit("create", "service", svc_id, svc_name, gid)
                    op_type = "create"

                # Optional endpoint row attached to service
                ep_port = _parse_int(rec.get("port"))
                ep_cluster_id = await _cluster((rec.get("cluster_name") or "").strip(), rec)
                ep_dev_info = await _device((rec.get("device_hostname") or "").strip(), rec)
                ep_device_id = ep_dev_info[0] if ep_dev_info else None
                ep_ip_str = (rec.get("ip_address") or "").strip()
                ep_ip_id = _try_lookup_ip_id(ep_ip_str, rec.get("network_zone_code") or "")
                if ep_port or ep_cluster_id or ep_device_id or ep_ip_id:
                    read_scope = await resolve_scope(db, auth, "asset:read")
                    if ep_cluster_id is not None:
                        ep_cl = await db.get(Cluster, ep_cluster_id)
                        assert ep_cl is not None
                        await _require_existing_perm("cluster", ep_cl.id, ep_cl.group_id)
                    if (
                        ep_device_id is not None
                        and ep_dev_info is not None
                        and not read_scope.allows("device", ep_device_id, ep_dev_info[1])
                    ):
                        raise ValueError(f"无权关联设备 '{rec.get('device_hostname')}'")
                    if ep_ip_id is not None:
                        ep_ip_obj = await db.get(IPAddress, ep_ip_id)
                        if ep_ip_obj is not None and not read_scope.allows(
                            "ip", ep_ip_obj.id, ep_ip_obj.group_id
                        ):
                            raise ValueError(f"无权关联 IP '{ep_ip_str}'")
                    ep_exists = (
                        await db.execute(
                            select(ServiceEndpoint.id).where(
                                ServiceEndpoint.service_id == svc_id,
                                ServiceEndpoint.cluster_id == ep_cluster_id,
                                ServiceEndpoint.device_id == ep_device_id,
                                ServiceEndpoint.ip_id == ep_ip_id,
                                ServiceEndpoint.port == ep_port,
                            )
                        )
                    ).scalar_one_or_none()
                    if ep_exists is None:
                        db.add(
                            ServiceEndpoint(
                                service_id=svc_id,
                                cluster_id=ep_cluster_id,
                                device_id=ep_device_id,
                                ip_id=ep_ip_id,
                                listen_ip_text=ep_ip_str if (ep_ip_str and ep_ip_id is None) else None,
                                port=ep_port,
                                protocol=(rec.get("protocol") or "tcp").lower(),
                                endpoint_role=rec.get("endpoint_role") or None,
                            )
                        )
                        await db.flush()
                        if op_type == "skip":
                            op_type = "update"

                results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="service", natural_key=key, operation=op_type))
                await row_sp.commit()
            except (ValueError, HTTPException, SQLAlchemyError) as exc:
                await row_sp.rollback()
                reason = exc.detail if isinstance(exc, HTTPException) else str(exc)
                results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="service", natural_key=key, operation="error", reason=str(reason)))

        # ---- Stage 6: URLs ----
        url_id_cache: dict[str, int] = {
            f_url: uid
            for uid, f_url in (
                await db.execute(select(UrlEntry.id, UrlEntry.full_url).where(UrlEntry.deleted_at.is_(None)))
            ).all()
        }
        for sname, row_num, rec in stage_rows["url"]:
            raw_url = (rec.get("full_url") or "").strip()
            key = raw_url or f"row-{row_num}"
            row_sp = await db.begin_nested()
            try:
                if not raw_url:
                    raise ValueError("完整 URL 不能为空")
                parsed = parse_full_url(raw_url)
                gid = _resolve_group(rec.get("group_code") or "")
                svc_name = (rec.get("service_name") or "").strip()
                svc_id = await _service(svc_name, rec) if svc_name else None
                target_cids = await _resolve_row_cluster_ids(rec)
                if target_cids:
                    if svc_id is None:
                        raise ValueError("填写集群名称时必须关联已存在的服务")
                    service_cluster_ids = set((
                        await db.execute(
                            select(ServiceEndpoint.cluster_id).where(
                                ServiceEndpoint.service_id == svc_id,
                                ServiceEndpoint.cluster_id.is_not(None),
                            )
                        )
                    ).scalars().all())
                    if not set(target_cids).issubset(service_cluster_ids):
                        raise ValueError(f"关联服务 '{svc_name}' 不属于所填集群")
                entry_ip_id = _try_lookup_ip_id(rec.get("entry_ip") or "", rec.get("network_zone_code") or "")

                read_scope = await resolve_scope(db, auth, "asset:read")
                svc_gid: int | None = None
                if svc_id is not None:
                    svc_obj_ref = await db.get(Service, svc_id)
                    if svc_obj_ref is not None:
                        svc_gid = svc_obj_ref.group_id
                        if not read_scope.allows("service", svc_obj_ref.id, svc_gid):
                            raise ValueError(f"无权关联服务 '{svc_name}'")
                eip_gid: int | None = None
                if entry_ip_id is not None:
                    eip_obj_ref = await db.get(IPAddress, entry_ip_id)
                    if eip_obj_ref is not None:
                        eip_gid = eip_obj_ref.group_id
                        if not read_scope.allows("ip", eip_obj_ref.id, eip_gid):
                            raise ValueError(f"无权关联入口 IP '{rec.get('entry_ip')}'")

                if gid is not None:
                    if not (
                        auth.has_permission_in_group("excel:import", gid)
                        and auth.has_permission_in_group("asset:write", gid)
                    ):
                        raise ValueError("缺少所填归属分组的 excel:import / asset:write 权限")
                elif not (
                    auth.has_permission_in_group("excel:import", None)
                    and auth.has_permission_in_group("asset:write", None)
                ):
                    imp_scope = await resolve_scope(db, auth, "excel:import")
                    wrt_scope = await resolve_scope(db, auth, "asset:write")
                    ok_via_svc = (
                        svc_id is not None
                        and imp_scope.allows("service", svc_id, svc_gid)
                        and wrt_scope.allows("service", svc_id, svc_gid)
                    )
                    ok_via_ip = (
                        entry_ip_id is not None
                        and imp_scope.allows("ip", entry_ip_id, eip_gid)
                        and wrt_scope.allows("ip", entry_ip_id, eip_gid)
                    )
                    if not (ok_via_svc or ok_via_ip):
                        raise ValueError("缺少目标分组或关联集群的 excel:import / asset:write 权限")
                ssl_dt = _parse_date(rec.get("ssl_expires_at"))

                existing_url_id = url_id_cache.get(parsed["full_url"])
                if existing_url_id is not None:
                    existing = await db.get(UrlEntry, existing_url_id)
                    assert existing is not None
                    await _require_existing_perm("url", existing.id, existing.group_id)
                    if req.conflict_strategy == "skip":
                        results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="url", natural_key=parsed["full_url"], operation="skip", reason="已存在"))
                    else:
                        changed = _apply_field_update(
                            existing,
                            {
                                "name": (rec.get("name") or "").strip() or None,
                                "access_type": rec.get("access_type") or None,
                                "service_id": svc_id,
                                "entry_ip_id": entry_ip_id,
                                "env": rec.get("env") or None,
                                "status": rec.get("status") or None,
                                "ssl_expires_at": ssl_dt,
                                "description": rec.get("description") or None,
                            },
                            req.conflict_strategy,
                        )
                        existing.updated_by = auth.user.id
                        await db.flush()
                        op_type = "update" if changed else "skip"
                        if changed:
                            await _audit_if_commit("update", "url", existing.id, existing.name, existing.group_id)
                        results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="url", natural_key=parsed["full_url"], operation=op_type))
                else:
                    obj = UrlEntry(
                        name=(rec.get("name") or rec.get("service_name") or parsed["domain"]).strip(),
                        full_url=parsed["full_url"],
                        protocol=parsed["protocol"],
                        domain=parsed["domain"],
                        port=parsed["port"],
                        path=parsed["path"],
                        is_https=parsed["is_https"],
                        access_type=rec.get("access_type") or "internal",
                        service_id=svc_id,
                        entry_ip_id=entry_ip_id,
                        env=rec.get("env") or None,
                        status=rec.get("status") or "in_use",
                        ssl_expires_at=ssl_dt,
                        group_id=gid,
                        description=rec.get("description") or None,
                        created_by=auth.user.id,
                        updated_by=auth.user.id,
                    )
                    db.add(obj)
                    await db.flush()
                    url_id_cache[parsed["full_url"]] = obj.id
                    await _audit_if_commit("create", "url", obj.id, obj.name, gid)
                    results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="url", natural_key=parsed["full_url"], operation="create"))
                await row_sp.commit()
            except (ValueError, HTTPException, SQLAlchemyError) as exc:
                await row_sp.rollback()
                reason = exc.detail if isinstance(exc, HTTPException) else str(exc)
                results.append(ExcelRowResult(sheet=sname, row_num=row_num, entity_type="url", natural_key=key, operation="error", reason=str(reason)))

        async def _upsert_whitelist_entry(
            target: WhitelistGroup | PortMapping, cidr: str, row: dict[str, str]
        ) -> str:
            is_group = isinstance(target, WhitelistGroup)
            parent = "whitelist_group_id" if is_group else "port_mapping_id"
            existing = await db.scalar(
                select(WhitelistEntry).filter_by(**{parent: target.id}, source_cidr=cidr)
            )
            if existing and req.conflict_strategy == "skip":
                return "skip"
            values = {
                "label": row.get("label") or None,
                "ticket_no": row.get("ticket_no") or None,
                "description": row.get("description") or None,
                "expires_at": ensure_utc(_parse_date(row.get("expires_at"))),
            }
            if row.get("expires_at") and values["expires_at"] is None:
                raise ValueError("白名单到期时间格式非法")
            if row.get("is_enabled"):
                values["is_enabled"] = _parse_bool(row["is_enabled"])
            elif not existing or req.conflict_strategy == "overwrite":
                values["is_enabled"] = True
            before = None
            if existing:
                values = {key: value for key, value in values.items() if key in row}
                before = {k: getattr(existing, k) for k in values}
                if not _apply_field_update(existing, values, req.conflict_strategy):
                    return "skip"
                entry = existing
            else:
                entry = WhitelistEntry(**{parent: target.id}, source_cidr=cidr, **values)
                db.add(entry)
            await db.flush()
            field = "entries" if is_group else "whitelist_entries"
            await _audit_if_commit(
                "update",
                "whitelist_group" if is_group else "port_mapping",
                target.id,
                target.name,
                target.group_id,
                before={field: [{"source_cidr": cidr, **before}]} if before else None,
                after={field: [{"source_cidr": cidr, **{k: getattr(entry, k) for k in values}}]},
            )
            return "update" if existing else "create"

        # Stage 7: create reusable groups before importing mappings that reference them.
        for sname, row_num, rec in stage_rows["whitelist_group_entry"]:
            tname = str(rec.get("target_name") or "").strip()
            raw_cidr = str(rec.get("source_cidr") or "").strip()
            key = f"group:{tname}/{raw_cidr}"
            row_sp = await db.begin_nested()
            try:
                tt = str(rec.get("target_type") or "").strip().lower()
                if tt not in {"group", "whitelist_group", "白名单组", "地址组"}:
                    raise ValueError(f"归属类型非法: '{tt}'（仅支持 group 或 mapping）")
                if not tname:
                    raise ValueError("白名单组名不能为空")
                if not raw_cidr and any(
                    rec.get(k)
                    for k in ("label", "is_enabled", "expires_at", "ticket_no", "description")
                ):
                    raise ValueError("填写白名单条目时源 IP/CIDR 不能为空")
                cidr = normalize_source_cidr(raw_cidr) if raw_cidr else None
                gid = _resolve_group(str(rec.get("group_code") or "").strip())
                require_whitelist_group_write_permission(auth, gid)
                auth.require_group_permission("excel:import", gid)
                wg = await db.scalar(
                    select(WhitelistGroup).filter_by(name=tname, group_id=gid, deleted_at=None)
                )
                op_type = "skip"
                if wg is None:
                    wg = WhitelistGroup(
                        group_id=gid, name=tname, created_by=auth.user.id, updated_by=auth.user.id
                    )
                    db.add(wg)
                    await db.flush()
                    await _audit_if_commit("create", "whitelist_group", wg.id, wg.name, gid)
                    op_type = "create"
                if cidr:
                    op_type = await _upsert_whitelist_entry(wg, cidr, rec)
                results.append(
                    ExcelRowResult(
                        sheet=sname,
                        row_num=row_num,
                        entity_type="whitelist_group",
                        natural_key=key,
                        operation=op_type,
                    )
                )
                await row_sp.commit()
            except (ValueError, HTTPException, SQLAlchemyError) as exc:
                await row_sp.rollback()
                reason = exc.detail if isinstance(exc, HTTPException) else str(exc)
                results.append(
                    ExcelRowResult(
                        sheet=sname,
                        row_num=row_num,
                        entity_type="whitelist_group",
                        natural_key=key,
                        operation="error",
                        reason=str(reason),
                    )
                )

        # Stage 8: Port Mappings (from 07_端口映射)
        if stage_rows["port_mapping"]:
            pm_read_scope = await resolve_scope(db, auth, "asset:read")
            pm_write_scope = await resolve_scope(db, auth, "asset:write")
            pm_import_scope = await resolve_scope(db, auth, "excel:import")

        async def _linked_ip(addr: str | None) -> IPAddress | None:
            try:
                ipaddress.ip_address(addr)
            except ValueError:
                return None  # A free-text host must never be compared against PostgreSQL INET.
            return await db.scalar(
                apply_scope_filter(
                    select(IPAddress).filter_by(ip_address=addr, deleted_at=None),
                    IPAddress,
                    "ip",
                    pm_read_scope,
                )
            )

        async def _linked_asset(model: Any, kind: str, ident: int | None) -> Any:
            obj = await db.get(model, ident) if ident is not None else None
            if obj is None or not pm_read_scope.allows(kind, obj.id, obj.group_id):
                raise ValueError("目标资产不存在或无权限读取")
            return obj

        for sname, row_num, rec in stage_rows["port_mapping"]:
            name = str(rec.get("name") or "").strip()
            pub_raw = str(rec.get("public_ip") or "").strip()
            pub_port_raw = str(rec.get("public_port") or "").strip()
            key = f"{name} ({pub_raw}:{pub_port_raw})" if name else f"{pub_raw}:{pub_port_raw}"
            row_sp = await db.begin_nested()
            try:
                if not name:
                    raise ValueError("映射名称不能为空")
                if not pub_raw:
                    raise ValueError("公网IP或域名不能为空")
                if not pub_port_raw:
                    raise ValueError("公网端口不能为空")

                pub_pair = parse_port_spec(pub_port_raw)
                assert pub_pair is not None
                pub_norm = normalize_endpoint_addr(pub_raw)
                proto = normalize_protocol(rec.get("protocol"))
                candidates = []
                if rec.get("protocol"):
                    candidates = list(
                        (
                            await db.scalars(
                                select(PortMapping).filter_by(
                                    deleted_at=None,
                                    public_ip_text=pub_norm,
                                    protocol=proto,
                                    public_port_start=pub_pair.start,
                                    public_port_end=pub_pair.end,
                                )
                            )
                        ).all()
                    )
                if not candidates:
                    candidates = list(
                        (
                            await db.scalars(
                                select(PortMapping).filter_by(deleted_at=None, name=name)
                            )
                        ).all()
                    )
                if len(candidates) > 1:
                    raise ValueError("映射名称匹配不唯一")
                existing_pm = candidates[0] if candidates else None
                merge = existing_pm is not None and req.conflict_strategy == "merge_non_empty"
                if existing_pm:
                    await _require_existing_perm(
                        "port_mapping", existing_pm.id, existing_pm.group_id
                    )
                    if req.conflict_strategy == "skip":
                        await row_sp.commit()
                        results.append(
                            ExcelRowResult(
                                sheet=sname,
                                row_num=row_num,
                                entity_type="port_mapping",
                                natural_key=key,
                                operation="skip",
                                reason="已存在",
                            )
                        )
                        continue
                    if not rec.get("protocol") and (merge or "protocol" not in rec):
                        proto = existing_pm.protocol
                policy = normalize_access_policy(rec.get("access_policy"))
                priv_pair = parse_port_spec(rec.get("private_port"))
                if not priv_pair and existing_pm and (merge or "private_port" not in rec):
                    priv_pair = PortRange(
                        existing_pm.private_port_start, existing_pm.private_port_end
                    )
                pub_pair, priv_pair = validate_port_pair(pub_pair, priv_pair)

                gid = _resolve_group(str(rec.get("group_code") or "").strip())
                env_val = str(rec.get("env") or "").strip() or None
                status_val = str(rec.get("status") or "").strip() or "in_use"
                owner_val = str(rec.get("owner") or "").strip() or None
                ticket_val = str(rec.get("ticket_no") or "").strip() or None
                exp_dt = ensure_utc(_parse_date(rec.get("expires_at")))
                desc_val = str(rec.get("description") or "").strip() or None

                if rec.get("expires_at") and exp_dt is None:
                    raise ValueError("映射到期时间格式非法")
                pub_ip_obj = await _linked_ip(pub_norm)
                priv_norm = normalize_endpoint_addr(rec.get("private_ip"))
                priv_ip_obj = await _linked_ip(priv_norm)
                gw_name = rec.get("gateway_name") or None
                gw_dev = None
                if gw_name:
                    gw_dev = await db.scalar(
                        apply_scope_filter(
                            select(Device).filter_by(hostname=gw_name, deleted_at=None),
                            Device,
                            "device",
                            pm_read_scope,
                        )
                    )
                cluster = device = service = None
                if cl_name := rec.get("private_cluster_name"):
                    cluster = await _linked_asset(
                        Cluster, "cluster", await _named_id(Cluster, cl_name, env_val)
                    )
                if hostname := rec.get("private_device_hostname"):
                    dev_q = apply_scope_filter(
                        select(Device).filter_by(hostname=hostname, deleted_at=None),
                        Device,
                        "device",
                        pm_read_scope,
                    )
                    if cluster:
                        dev_q = dev_q.join(
                            ClusterDevice, ClusterDevice.device_id == Device.id
                        ).where(ClusterDevice.cluster_id == cluster.id)
                    matches = list((await db.scalars(dev_q)).all())
                    if len(matches) != 1:
                        raise ValueError("目标设备不存在、无权限读取或匹配不唯一，请确认目标集群名")
                    device = matches[0]
                if svc_name := rec.get("service_name"):
                    service = await _linked_asset(
                        Service, "service", await _named_id(Service, svc_name, env_val)
                    )
                targets = [
                    ("cluster", cluster),
                    ("device", device),
                    ("ip", priv_ip_obj),
                    ("service", service),
                ]
                if not existing_pm and not (priv_norm or cluster or device or service):
                    raise ValueError("私网IP、目标集群、目标设备、目标服务至少填写一项")
                if existing_pm:
                    if rec.get("group_code") and gid != existing_pm.group_id:
                        _check_import_perm(existing_pm.group_id)
                        _check_import_perm(gid)
                elif gid is not None or not any(
                    obj
                    and pm_write_scope.allows(kind, obj.id, obj.group_id)
                    and pm_import_scope.allows(kind, obj.id, obj.group_id)
                    for kind, obj in targets
                ):
                    _check_import_perm(gid)

                # Resolve linked whitelist groups
                wg_names_raw = str(rec.get("whitelist_groups") or "").strip()
                linked_wg_ids: list[int] | None = None
                if wg_names_raw:
                    linked_wg_ids = []
                    for reference in (
                        x.strip() for x in re.split(r"[,，;；]", wg_names_raw) if x.strip()
                    ):
                        code, qualified, wg_nm = reference.partition("::")
                        if not qualified:
                            wg_nm = reference
                        wg_candidates = list(
                            (
                                await db.execute(
                                    apply_whitelist_group_read_filter(
                                        select(WhitelistGroup).where(
                                            WhitelistGroup.name == wg_nm,
                                            WhitelistGroup.deleted_at.is_(None),
                                        ),
                                        auth,
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        if not wg_candidates:
                            raise ValueError(f"引用的白名单地址组 '{wg_nm}' 不存在或无权限读取")
                        if qualified:
                            owner_gid = _resolve_group(code) if code else None
                            wg_candidates = [g for g in wg_candidates if g.group_id == owner_gid]
                        if len(wg_candidates) != 1:
                            raise ValueError(
                                "地址组不存在或名称不唯一，请使用 分组编码::组名，公共组用 ::组名"
                            )
                        chosen_wg = wg_candidates[0]
                        if chosen_wg.id not in linked_wg_ids:
                            linked_wg_ids.append(chosen_wg.id)

                effective_addr = await ensure_port_mapping_no_conflict(
                    db,
                    public_ip_id=pub_ip_obj.id if pub_ip_obj else None,
                    public_ip_text=pub_norm,
                    protocol=proto,
                    public_range=pub_pair,
                    exclude_id=existing_pm.id if existing_pm else None,
                )
                values = {
                    "name": name,
                    "env": env_val,
                    "status": rec.get("status") if merge else status_val,
                    "access_policy": policy if not merge or rec.get("access_policy") else None,
                    "gateway_device_id": gw_dev.id if gw_dev else None,
                    "gateway_name": None if gw_dev else gw_name,
                    "public_ip_id": pub_ip_obj.id if pub_ip_obj else None,
                    "public_ip_text": effective_addr,
                    "protocol": proto,
                    "public_port_start": pub_pair.start,
                    "public_port_end": pub_pair.end,
                    "private_ip_id": priv_ip_obj.id if priv_ip_obj else None,
                    "private_ip_text": priv_norm,
                    "private_port_start": priv_pair.start,
                    "private_port_end": priv_pair.end,
                    "private_device_id": device.id if device else None,
                    "private_cluster_id": cluster.id if cluster else None,
                    "service_id": service.id if service else None,
                    "owner": owner_val,
                    "ticket_no": ticket_val,
                    "expires_at": exp_dt,
                    "description": desc_val,
                }
                before = None
                old_links: set[int] = set()
                if existing_pm:
                    pm_obj = existing_pm
                    if rec.get("group_code"):
                        values["group_id"] = gid
                    values = {
                        key: value
                        for key, value in values.items()
                        if PM_IMPORT_COLUMNS.get(key, key) in rec
                    }
                    before = {k: getattr(pm_obj, k) for k in values}
                    changed = _apply_field_update(pm_obj, values, req.conflict_strategy)
                    # A supplied free-text address replaces its old ledger binding atomically.
                    for field, addr, linked in (
                        ("private_ip", priv_norm, priv_ip_obj),
                        ("public_ip", effective_addr, pub_ip_obj),
                        ("gateway", gw_name, gw_dev),
                    ):
                        text_key = "gateway_name" if field == "gateway" else f"{field}_text"
                        id_key = "gateway_device_id" if field == "gateway" else f"{field}_id"
                        if addr and addr != before[text_key] and not linked:
                            setattr(pm_obj, id_key, None)
                    if not any(
                        (
                            pm_obj.private_ip_id,
                            pm_obj.private_ip_text,
                            pm_obj.private_device_id,
                            pm_obj.private_cluster_id,
                            pm_obj.service_id,
                        )
                    ):
                        raise ValueError("更新后必须至少保留一个私网目标")
                    old_links = set(
                        (
                            await db.scalars(
                                select(PortMappingWhitelistGroup.whitelist_group_id).filter_by(
                                    port_mapping_id=pm_obj.id
                                )
                            )
                        ).all()
                    )
                    before["whitelist_group_ids"] = sorted(old_links)
                else:
                    pm_obj = PortMapping(
                        **values, group_id=gid, created_by=auth.user.id, updated_by=auth.user.id
                    )
                    db.add(pm_obj)
                    await db.flush()
                    changed = True
                new_links = set(linked_wg_ids or [])
                if merge or "whitelist_groups" not in rec:
                    new_links |= old_links
                if old_links - new_links:
                    await db.execute(
                        delete(PortMappingWhitelistGroup).where(
                            PortMappingWhitelistGroup.port_mapping_id == pm_obj.id,
                            PortMappingWhitelistGroup.whitelist_group_id.in_(old_links - new_links),
                        )
                    )
                for wgid in new_links - old_links:
                    db.add(
                        PortMappingWhitelistGroup(
                            port_mapping_id=pm_obj.id, whitelist_group_id=wgid
                        )
                    )
                op_type = "skip"
                if changed or old_links != new_links:
                    pm_obj.updated_by = auth.user.id
                    await db.flush()
                    op_type = "update" if existing_pm else "create"
                    after = {k: getattr(pm_obj, k) for k in values}
                    after["whitelist_group_ids"] = sorted(new_links)
                    await _audit_if_commit(
                        op_type,
                        "port_mapping",
                        pm_obj.id,
                        pm_obj.name,
                        pm_obj.group_id,
                        before=before,
                        after=after,
                    )
                results.append(
                    ExcelRowResult(
                        sheet=sname,
                        row_num=row_num,
                        entity_type="port_mapping",
                        natural_key=key,
                        operation=op_type,
                    )
                )
                await row_sp.commit()
            except (ValueError, HTTPException, SQLAlchemyError) as exc:
                await row_sp.rollback()
                reason = exc.detail if isinstance(exc, HTTPException) else str(exc)
                results.append(
                    ExcelRowResult(
                        sheet=sname,
                        row_num=row_num,
                        entity_type="port_mapping",
                        natural_key=key,
                        operation="error",
                        reason=str(reason),
                    )
                )

        # Stage 9: Direct PortMapping whitelist entries (from 08_白名单 target_type=mapping)
        for sname, row_num, rec in stage_rows["mapping_whitelist_entry"]:
            tname = str(rec.get("target_name") or "").strip()
            raw_cidr = str(rec.get("source_cidr") or "").strip()
            key = f"mapping:{tname}/{raw_cidr}"
            row_sp = await db.begin_nested()
            try:
                if not tname or not raw_cidr:
                    raise ValueError("映射名称与源 IP/CIDR 均不能为空")
                cidr = normalize_source_cidr(raw_cidr)
                stmt = select(PortMapping).filter_by(name=tname, deleted_at=None)
                if rec.get("group_code"):
                    stmt = stmt.filter_by(group_id=_resolve_group(rec["group_code"]))
                matches = list((await db.scalars(stmt)).all())
                if len(matches) != 1:
                    raise ValueError("端口映射不存在或名称匹配不唯一")
                pm_obj = matches[0]
                await _require_existing_perm("port_mapping", pm_obj.id, pm_obj.group_id)
                op_type = await _upsert_whitelist_entry(pm_obj, cidr, rec)
                results.append(
                    ExcelRowResult(
                        sheet=sname,
                        row_num=row_num,
                        entity_type="port_mapping",
                        natural_key=key,
                        operation=op_type,
                    )
                )
                await row_sp.commit()
            except (ValueError, HTTPException, SQLAlchemyError) as exc:
                await row_sp.rollback()
                reason = exc.detail if isinstance(exc, HTTPException) else str(exc)
                results.append(
                    ExcelRowResult(
                        sheet=sname,
                        row_num=row_num,
                        entity_type="port_mapping",
                        natural_key=key,
                        operation="error",
                        reason=str(reason),
                    )
                )

        create_cnt = sum(1 for r in results if r.operation == "create")
        update_cnt = sum(1 for r in results if r.operation == "update")
        skip_cnt = sum(1 for r in results if r.operation == "skip")
        errors = [r for r in results if r.operation == "error"]

        if not commit_mode:
            await outer_sp.rollback()
            can_commit = (len(errors) == 0) or (req.error_mode == "skip_errors")
            return ExcelPreviewOut(
                upload_id=req.upload_id,
                mode=req.mode,
                total_rows=len(results),
                create_count=create_cnt,
                update_count=update_cnt,
                skip_count=skip_cnt,
                error_count=len(errors),
                can_commit=can_commit,
                rows=results[:200],
                errors=errors,
            )

        # Commit mode
        if errors and req.error_mode == "all_or_nothing":
            await outer_sp.rollback()
            failed_batch = ImportBatch(
                user_id=auth.user.id,
                filename=filename,
                mode=req.mode,
                conflict_strategy=req.conflict_strategy,
                error_mode=req.error_mode,
                total_rows=len(results),
                created_count=0,
                updated_count=0,
                skipped_count=0,
                failed_count=len(errors),
                status="rolled_back",
                error_report_json=[e.model_dump() for e in errors],
            )
            db.add(failed_batch)
            await db.flush()
            return ExcelCommitOut(
                batch_id=failed_batch.id,
                status="rolled_back",
                total_rows=len(results),
                created_count=0,
                updated_count=0,
                skipped_count=0,
                failed_count=len(errors),
                errors=errors,
            )

        assert batch_obj is not None
        batch_obj.total_rows = len(results)
        batch_obj.created_count = create_cnt
        batch_obj.updated_count = update_cnt
        batch_obj.skipped_count = skip_cnt
        batch_obj.failed_count = len(errors)
        batch_obj.status = "completed_with_errors" if errors else "completed"
        batch_obj.error_report_json = [e.model_dump() for e in errors] if errors else None
        await db.flush()
        await outer_sp.commit()

        return ExcelCommitOut(
            batch_id=batch_obj.id,
            status=batch_obj.status,
            total_rows=len(results),
            created_count=create_cnt,
            updated_count=update_cnt,
            skipped_count=skip_cnt,
            failed_count=len(errors),
            errors=errors,
        )
    except Exception:
        await outer_sp.rollback()
        raise


async def export_assets_workbook(
    db: AsyncSession,
    auth: AuthContext,
    *,
    mode: str,
    group_id: int | None,
    env: str | None,
) -> bytes:
    """Export scoped assets to 8-sheet standard workbook or flattened wide-table (never exports credentials)."""
    if not auth.has_any_permission("excel:export") and not auth.is_superadmin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="缺少 excel:export 导出权限")

    group_codes = {
        g.id: g.code
        for g in (await db.execute(select(OpsGroup).where(OpsGroup.deleted_at.is_(None)))).scalars().all()
    }
    zone_codes = {
        z.id: z.code
        for z in (await db.execute(select(NetworkZone).where(NetworkZone.deleted_at.is_(None)))).scalars().all()
    }

    scope = await resolve_scope(db, auth, "excel:export")

    def _scope_filter(model: Any, entity_type: str, has_env: bool = True):
        stmt = apply_scope_filter(
            select(model).where(model.deleted_at.is_(None)), model, entity_type, scope
        )
        if group_id is not None and hasattr(model, "group_id"):
            stmt = stmt.where(model.group_id == group_id)
        if env and has_env and hasattr(model, "env"):
            stmt = stmt.where(model.env == env)
        return stmt

    clusters = list((await db.execute(_scope_filter(Cluster, "cluster"))).scalars().all())
    devices = list((await db.execute(_scope_filter(Device, "device"))).scalars().all())
    dev_by_id = {d.id: d for d in devices}
    cl_by_id = {c.id: c for c in clusters}

    nics = (
        list(
            (
                await db.execute(
                    select(NIC).where(
                        NIC.device_id.in_(list(dev_by_id.keys())), NIC.deleted_at.is_(None)
                    )
                )
            )
            .scalars()
            .all()
        )
        if dev_by_id
        else []
    )
    nic_by_id = {n.id: n for n in nics}

    ips = list((await db.execute(_scope_filter(IPAddress, "ip", has_env=False))).scalars().all())
    ip_by_id = {i.id: i for i in ips}
    subnets_by_id = {
        s.id: str(s.cidr)
        for s in (await db.execute(select(Subnet).where(Subnet.deleted_at.is_(None)))).scalars().all()
    }

    services = list((await db.execute(_scope_filter(Service, "service"))).scalars().all())
    svc_by_id = {s.id: s for s in services}
    endpoints = (
        list(
            (
                await db.execute(
                    select(ServiceEndpoint).where(ServiceEndpoint.service_id.in_(list(svc_by_id.keys())))
                )
            )
            .scalars()
            .all()
        )
        if svc_by_id
        else []
    )
    urls = list((await db.execute(_scope_filter(UrlEntry, "url"))).scalars().all())
    port_mappings = list(
        (await db.execute(_scope_filter(PortMapping, "port_mapping"))).scalars().all()
    )
    wg_stmt = apply_whitelist_group_read_filter(
        select(WhitelistGroup).where(WhitelistGroup.deleted_at.is_(None)), auth, "excel:export"
    )
    if group_id is not None:
        wg_stmt = wg_stmt.where(
            or_(WhitelistGroup.group_id == group_id, WhitelistGroup.group_id.is_(None))
        )
    whitelist_groups = list((await db.execute(wg_stmt.order_by(WhitelistGroup.id.asc()))).scalars().all())
    # Never render a deleted private scope as an empty (public) group code.
    whitelist_groups = [
        g for g in whitelist_groups if g.group_id is None or g.group_id in group_codes
    ]
    wg_by_id = {g.id: g for g in whitelist_groups}
    pm_ids = [p.id for p in port_mappings]
    pm_wg_links = (
        await db.execute(
            select(
                PortMappingWhitelistGroup.port_mapping_id,
                PortMappingWhitelistGroup.whitelist_group_id,
            ).where(PortMappingWhitelistGroup.port_mapping_id.in_(pm_ids))
        )
    ).all() if pm_ids else []
    pm_wg_names: dict[int, list[str]] = {}
    group_scopes: dict[str, set[int | None]] = {}
    for wg in whitelist_groups:
        group_scopes.setdefault(wg.name, set()).add(wg.group_id)
    for pmid, wgid in pm_wg_links:
        if wgid in wg_by_id:
            wg = wg_by_id[wgid]
            ref = wg.name
            if len(group_scopes[wg.name]) > 1 or "::" in wg.name:
                ref = f"{group_codes[wg.group_id] if wg.group_id else ''}::{wg.name}"
            pm_wg_names.setdefault(pmid, []).append(ref)

    direct_wl_entries = (
        list(
            (
                await db.execute(
                    select(WhitelistEntry)
                    .where(WhitelistEntry.port_mapping_id.in_(pm_ids))
                    .order_by(WhitelistEntry.id.asc())
                )
            )
            .scalars()
            .all()
        )
        if pm_ids
        else []
    )
    group_wl_entries = (
        list(
            (
                await db.execute(
                    select(WhitelistEntry)
                    .where(WhitelistEntry.whitelist_group_id.in_(list(wg_by_id.keys())))
                    .order_by(WhitelistEntry.id.asc())
                )
            )
            .scalars()
            .all()
        )
        if wg_by_id
        else []
    )

    wb = Workbook()
    wb.remove(wb.active)
    header_fill = PatternFill(start_color="1677FF", end_color="1677FF", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)

    if mode == "multi_sheet":
        # Cluster -> Device map
        cd_rows = (
            await db.execute(
                select(ClusterDevice.device_id, ClusterDevice.cluster_id).where(
                    ClusterDevice.device_id.in_(list(dev_by_id.keys()))
                )
            )
        ).all() if dev_by_id else []
        dev_clusters: dict[int, list[str]] = {}
        for did, cid in cd_rows:
            if cid in cl_by_id:
                dev_clusters.setdefault(did, []).append(cl_by_id[cid].name)

        def _make_sheet(name: str, cols: list[tuple[str, str]], data_rows: list[list[Any]]):
            ws = wb.create_sheet(title=name)
            ws.append([c[0] for c in cols])
            ws.append([c[1] for c in cols])
            for r in data_rows:
                ws.append(r)
            ws.freeze_panes = "A3"
            for idx in range(1, len(cols) + 1):
                c = ws.cell(row=1, column=idx)
                c.fill = header_fill
                c.font = header_font
                ws.column_dimensions[c.column_letter].width = 20

        _make_sheet(
            "01_集群",
            SHEET_DEFINITIONS[0][1],
            [
                [
                    c.name,
                    c.code or "",
                    c.cluster_type or "",
                    c.env or "",
                    c.status,
                    c.owner or "",
                    group_codes.get(c.group_id, "") if c.group_id else "",
                    zone_codes.get(c.network_zone_id, "") if c.network_zone_id else "",
                    c.description or "",
                ]
                for c in clusters
            ],
        )
        _make_sheet(
            "02_设备",
            SHEET_DEFINITIONS[1][1],
            [
                [
                    d.hostname,
                    d.asset_code or "",
                    d.serial_number or "",
                    d.device_type,
                    d.env or "",
                    d.status,
                    d.os_info or "",
                    d.spec_summary or "",
                    d.rack_location or "",
                    d.owner or "",
                    ",".join(dev_clusters.get(d.id, [])),
                    group_codes.get(d.group_id, "") if d.group_id else "",
                    zone_codes.get(d.network_zone_id, "") if d.network_zone_id else "",
                    d.description or "",
                ]
                for d in devices
            ],
        )
        _make_sheet(
            "03_网卡",
            SHEET_DEFINITIONS[2][1],
            [
                [
                    dev_by_id[n.device_id].hostname if n.device_id in dev_by_id else "",
                    n.name,
                    n.nic_type,
                    nic_by_id[n.parent_nic_id].name if n.parent_nic_id in nic_by_id else "",
                    str(n.mac_address) if n.mac_address else "",
                    n.speed_mbps or "",
                    n.vlan_id or "",
                    n.bond_mode or "",
                    n.switch_port or "",
                    n.status,
                    n.description or "",
                    ",".join(dev_clusters.get(n.device_id, [])),
                ]
                for n in nics
            ],
        )
        _make_sheet(
            "04_IP",
            SHEET_DEFINITIONS[3][1],
            [
                [
                    format_ip_str(i.ip_address),
                    i.ip_type,
                    i.status,
                    zone_codes.get(i.network_zone_id, "default"),
                    subnets_by_id.get(i.subnet_id, "") if i.subnet_id else "",
                    dev_by_id[nic_by_id[i.nic_id].device_id].hostname
                    if (i.nic_id in nic_by_id and nic_by_id[i.nic_id].device_id in dev_by_id)
                    else "",
                    nic_by_id[i.nic_id].name if i.nic_id in nic_by_id else "",
                    "true" if i.is_primary else "false",
                    i.usage or "",
                    group_codes.get(i.group_id, "") if i.group_id else "",
                    i.description or "",
                    ",".join(dev_clusters.get(nic_by_id[i.nic_id].device_id, []))
                    if i.nic_id in nic_by_id
                    else "",
                ]
                for i in ips
            ],
        )
        svc_rows: list[list[Any]] = []
        eps_by_svc: dict[int, list[ServiceEndpoint]] = {}
        for ep in endpoints:
            eps_by_svc.setdefault(ep.service_id, []).append(ep)
        for s in services:
            s_eps = eps_by_svc.get(s.id) or [None]
            for ep in s_eps:
                svc_rows.append(
                    [
                        s.name,
                        s.service_type,
                        s.env or "",
                        s.status,
                        s.version or "",
                        s.owner or "",
                        group_codes.get(s.group_id, "") if s.group_id else "",
                        cl_by_id[ep.cluster_id].name if (ep and ep.cluster_id in cl_by_id) else "",
                        dev_by_id[ep.device_id].hostname if (ep and ep.device_id in dev_by_id) else "",
                        format_ip_str(ip_by_id[ep.ip_id].ip_address)
                        if (ep and ep.ip_id in ip_by_id)
                        else (ep.listen_ip_text if ep and ep.listen_ip_text else ""),
                        ep.port if ep and ep.port else "",
                        ep.protocol if ep else "",
                        ep.endpoint_role if ep and ep.endpoint_role else "",
                        s.description or "",
                    ]
                )
        _make_sheet("05_服务与端点", SHEET_DEFINITIONS[4][1], svc_rows)

        _make_sheet(
            "06_URL",
            SHEET_DEFINITIONS[5][1],
            [
                [
                    u.name,
                    u.full_url,
                    u.access_type,
                    svc_by_id[u.service_id].name if u.service_id in svc_by_id else "",
                    format_ip_str(ip_by_id[u.entry_ip_id].ip_address)
                    if u.entry_ip_id in ip_by_id
                    else "",
                    u.env or "",
                    u.status,
                    u.ssl_expires_at.strftime("%Y-%m-%d") if u.ssl_expires_at else "",
                    group_codes.get(u.group_id, "") if u.group_id else "",
                    u.description or "",
                    ",".join(sorted({
                        cl_by_id[ep.cluster_id].name
                        for ep in endpoints
                        if ep.service_id == u.service_id and ep.cluster_id in cl_by_id
                    })),
                ]
                for u in urls
            ],
        )

        pm_by_id = {p.id: p for p in port_mappings}
        _make_sheet(
            "07_端口映射",
            SHEET_DEFINITIONS[6][1],
            [
                [
                    pm.name,
                    format_ip_str(ip_by_id[pm.public_ip_id].ip_address)
                    if pm.public_ip_id in ip_by_id
                    else (pm.public_ip_text or ""),
                    pm.protocol,
                    format_port_range(pm.public_port_start, pm.public_port_end),
                    format_ip_str(ip_by_id[pm.private_ip_id].ip_address)
                    if pm.private_ip_id in ip_by_id
                    else (pm.private_ip_text or ""),
                    format_port_range(pm.private_port_start, pm.private_port_end),
                    pm.access_policy,
                    ",".join(pm_wg_names.get(pm.id, [])),
                    dev_by_id[pm.gateway_device_id].hostname
                    if pm.gateway_device_id in dev_by_id
                    else (pm.gateway_name or "") if pm.gateway_device_id is None else "",
                    cl_by_id[pm.private_cluster_id].name
                    if pm.private_cluster_id in cl_by_id
                    else "",
                    dev_by_id[pm.private_device_id].hostname
                    if pm.private_device_id in dev_by_id
                    else "",
                    svc_by_id[pm.service_id].name if pm.service_id in svc_by_id else "",
                    pm.env or "",
                    pm.status,
                    pm.owner or "",
                    pm.ticket_no or "",
                    ensure_utc(pm.expires_at).isoformat() if pm.expires_at else "",
                    group_codes.get(pm.group_id, "") if pm.group_id else "",
                    pm.description or "",
                ]
                for pm in port_mappings
            ],
        )

        populated = {e.whitelist_group_id for e in group_wl_entries}
        wl_export_rows: list[list[Any]] = [
            ["group", wg.name, "", "", "", "", "", group_codes.get(wg.group_id, ""), ""]
            for wg in whitelist_groups if wg.id not in populated
        ]
        for e in group_wl_entries:
            wg = wg_by_id.get(e.whitelist_group_id) if e.whitelist_group_id else None
            if wg is None:
                continue
            wl_export_rows.append(
                [
                    "group",
                    wg.name,
                    format_display_cidr(str(e.source_cidr)),
                    e.label or "",
                    "true" if e.is_enabled else "false",
                    e.ticket_no or "",
                    ensure_utc(e.expires_at).isoformat() if e.expires_at else "",
                    group_codes.get(wg.group_id, "") if wg.group_id else "",
                    e.description or "",
                ]
            )
        for e in direct_wl_entries:
            pm = pm_by_id.get(e.port_mapping_id) if e.port_mapping_id else None
            if pm is None:
                continue
            wl_export_rows.append(
                [
                    "mapping",
                    pm.name,
                    format_display_cidr(str(e.source_cidr)),
                    e.label or "",
                    "true" if e.is_enabled else "false",
                    e.ticket_no or "",
                    ensure_utc(e.expires_at).isoformat() if e.expires_at else "",
                    group_codes.get(pm.group_id, ""),
                    e.description or "",
                ]
            )
        _make_sheet("08_白名单", SHEET_DEFINITIONS[7][1], wl_export_rows)
    else:
        # Flattened wide-table overview
        _, wide_dev_clusters = await load_device_cluster_labels(db, dev_by_id.keys())
        ws = wb.create_sheet(title="运维台账宽表")
        headers = [
            "资产类型",
            "主名称/标识",
            "IP地址",
            "网卡/MAC",
            "所属设备/集群",
            "服务/URL",
            "环境",
            "状态",
            "归属分组",
            "备注",
        ]
        ws.append(headers)
        for idx in range(1, len(headers) + 1):
            c = ws.cell(row=1, column=idx)
            c.fill = header_fill
            c.font = header_font
            ws.column_dimensions[c.column_letter].width = 20

        for i in ips:
            nic = nic_by_id.get(i.nic_id) if i.nic_id else None
            dev = dev_by_id.get(nic.device_id) if nic else None
            dev_label = ""
            if dev:
                cl_labels = wide_dev_clusters.get(dev.id, [])
                dev_label = f"{dev.hostname} ({', '.join(cl_labels)})" if cl_labels else dev.hostname
            ws.append(
                [
                    f"IP({i.ip_type})",
                    format_ip_str(i.ip_address),
                    format_ip_str(i.ip_address),
                    f"{nic.name} ({nic.mac_address or '-'})" if nic else "",
                    dev_label,
                    "",
                    dev.env if dev and dev.env else "",
                    i.status,
                    group_codes.get(i.group_id, "") if i.group_id else "",
                    i.usage or i.description or "",
                ]
            )
        for u in urls:
            ws.append(
                [
                    f"URL({u.access_type})",
                    u.name,
                    format_ip_str(ip_by_id[u.entry_ip_id].ip_address) if u.entry_ip_id in ip_by_id else "",
                    "",
                    "",
                    f"{svc_by_id[u.service_id].name if u.service_id in svc_by_id else '-'} | {u.full_url}",
                    u.env or "",
                    u.status,
                    group_codes.get(u.group_id, "") if u.group_id else "",
                    u.description or "",
                ]
            )
        for pm in port_mappings:
            pub_ep = format_endpoint(
                format_ip_str(ip_by_id[pm.public_ip_id].ip_address)
                if pm.public_ip_id in ip_by_id
                else pm.public_ip_text,
                pm.public_port_start,
                pm.public_port_end,
            )
            priv_ep = format_endpoint(
                format_ip_str(ip_by_id[pm.private_ip_id].ip_address)
                if pm.private_ip_id in ip_by_id
                else pm.private_ip_text,
                pm.private_port_start,
                pm.private_port_end,
            )
            ws.append(
                [
                    f"端口映射({pm.protocol.upper()})",
                    pm.name,
                    f"{pub_ep} -> {priv_ep}",
                    pm.access_policy,
                    dev_by_id[pm.private_device_id].hostname
                    if pm.private_device_id in dev_by_id
                    else (
                        cl_by_id[pm.private_cluster_id].name
                        if pm.private_cluster_id in cl_by_id
                        else ""
                    ),
                    svc_by_id[pm.service_id].name if pm.service_id in svc_by_id else "",
                    pm.env or "",
                    pm.status,
                    group_codes.get(pm.group_id, "") if pm.group_id else "",
                    pm.description or "",
                ]
            )

    return _workbook_bytes(wb)
