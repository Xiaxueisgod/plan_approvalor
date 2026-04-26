import json
import re
import unicodedata
from pathlib import Path


RULES_PATH = Path(__file__).resolve().parent / "asset_rules.json"
REQUIRED_INVENTORY_FIELD_COUNT = 17

STRICT_FIELD_LABELS = {
    "ship_function_system": [
        "船舶功能和系统",
        "ship functions and systems",
        "ship function and system",
        "ship functions & systems",
        "ship function & system"
    ],
    "system": [
        "系统",
        "system"
    ],
    "system_category": [
        "系统类别",
        "类别",
        "system category",
        "cbs category",
        "category"
    ]
}

FIELD_DISPLAY_HINTS = {
    "ship_function_system": "B 列应为系统相关内容；若能识别 B 列和 C 列均包含“系统 / system”，则按 B/C 系统字段通过。",
    "system": "C 列应为系统相关内容；若能识别 B 列和 C 列均包含“系统 / system”，则按 B/C 系统字段通过。",
    "system_category": "若能识别 B 列和 C 列均为系统相关项目名，则该系统相关字段组按通过处理。"
}

FIELD_HEADER_ALIASES = {
    "item_no": ["项目编号", "序号", "编号", "item number", "item no", "no."],
    "ship_function_system": ["船舶功能和系统", "ship functions and systems", "ship function and system"],
    "system": ["系统", "system"],
    "equipment": ["设备", "equipment"],
    "system_category": ["系统类别", "系统分类", "system category", "category"],
    "manufacturer": ["品牌/厂家", "品牌/制造商", "品牌", "厂家", "制造商", "brand/manufacturer", "brand manufacturer", "brand", "manufacturer"],
    "model_type": ["型号", "型号/类型", "model/type", "model type", "model"],
    "unique_id": ["唯一识别号", "唯一标识符", "唯一标识", "unique identifier", "unique id"],
    "os": ["操作系统版本和补丁", "操作系统-含版本和补丁信息", "operating system version and patch", "operating system os version and patch level included", "os version and patch level included"],
    "firmware": ["固件-版本和补丁", "固件-含版本和补丁信息", "firmware version and patch", "firmware version and patch level included"],
    "software": ["软件和版本", "software and version", "software version"],
    "location": ["位置", "部署位置", "安装位置", "location"],
    "security_zone": ["所属安全区域", "安全区域", "security zone"],
    "function_purpose": ["功能/目的的描述", "功能和目的的描述", "功能/目的", "功能和目的", "short description functionality purpose", "short description of functionality purpose", "functionality purpose", "function and purpose", "description of function and purpose"],
    "physical_interface": ["物理接口", "physical interface"],
    "communication_protocol": ["支持的通讯协议", "支持的通信协议", "通讯协议", "通信协议", "supported communication protocols", "supported communication protocol", "communication protocols", "communication protocol"],
    "update_record": ["更新记录", "update record"]
}

BC_SYSTEM_COLUMN_PATTERNS = [
    re.compile(r"(?:^|\b)b(?:列|栏|\.|:|：|\s)+(.{0,80}?)(?:^|\b)c(?:列|栏|\.|:|：|\s)+(.{0,80}?)(?:^|\b)d(?:列|栏|\.|:|：|\s)+", re.I | re.S),
    re.compile(r"(?:^|\b)column\s*b\s*[:：]?\s*(.{0,80}?)(?:^|\b)column\s*c\s*[:：]?\s*(.{0,80}?)(?:^|\b)column\s*d\s*[:：]?", re.I | re.S),
]


def load_asset_rules():
    with RULES_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def normalize_text(text):
    text = unicodedata.normalize("NFKC", text or "")
    text = text.lower()
    return re.sub(r"[\s\-_·•:：；;,.，。/\\()[\]【】{}]+", "", text)


def match_aliases(text, items):
    normalized = normalize_text(text)
    results = []
    for item in items:
        matched_alias = None
        for alias in item.get("aliases", []):
            if normalize_text(alias) in normalized:
                matched_alias = alias
                break
        results.append({
            "id": item["id"],
            "name": item["name"],
            "matched": matched_alias is not None,
            "matched_alias": matched_alias
        })
    return results


def compact_header_text(text):
    text = unicodedata.normalize("NFKC", text or "")
    text = text.lower()
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", text)


def extract_header_candidates(text):
    candidates = []
    lines = (text or "").splitlines()
    include_next = 0
    for line in lines:
        lower = line.lower()
        if include_next > 0:
            if "column" in lower:
                include_next = 8
                continue
            candidates.append(line)
            include_next -= 1
            continue
        if "|" in line or "\t" in line:
            cells = split_inventory_row(line)
            normalized_cells = [normalize_text(cell) for cell in cells]
            header_hits = sum(
                1 for cell in normalized_cells
                if cell in ("项目编号", "itemnumber", "itemno", "no", "序号", "编号")
                or "shipfunction" in cell
                or cell in ("系统", "system", "设备", "equipment")
            )
            if header_hits >= 2:
                candidates.append(line)
            continue
        if "column" in lower:
            include_next = 8
            continue
        if "item" in lower or "系统" in line or "型号" in line or "固件" in line or "功能" in line or "接口" in line or "协议" in line:
            candidates.append(line)
    return "\n".join(candidates[:80])


def match_inventory_field_headers(text, field_items):
    header_text = extract_header_candidates(text) or text[:5000]
    compact = compact_header_text(header_text)
    results = []
    bc_system_columns = detect_bc_system_columns(text)
    for item in field_items:
        matched_alias = None
        aliases = FIELD_HEADER_ALIASES.get(item["id"], item.get("aliases", []))
        for alias in aliases:
            if compact_header_text(alias) in compact:
                matched_alias = alias
                break
        if item["id"] in ("ship_function_system", "system", "system_category") and bc_system_columns["matched"]:
            matched_alias = bc_system_columns["matched_alias"]
        results.append({
            "id": item["id"],
            "name": item["name"],
            "matched": matched_alias is not None,
            "matched_alias": matched_alias,
            "header_field_check": True,
            "bc_system_column_check": item["id"] in ("ship_function_system", "system", "system_category") and bc_system_columns["matched"],
            "bc_system_columns": bc_system_columns if item["id"] in ("ship_function_system", "system", "system_category") else None,
            "hint": FIELD_DISPLAY_HINTS.get(item["id"], "资产清单表头中未识别到该必备字段。")
        })
    return results


def has_strict_field_label(text, aliases, field_id=None):
    source = unicodedata.normalize("NFKC", text or "").lower()
    for alias in aliases:
        label = unicodedata.normalize("NFKC", alias).lower()
        if re.search(r"[a-z]", label):
            suffix_guard = r"(?![a-z])"
            if field_id == "system" and label == "system":
                suffix_guard = r"(?!\s+categor(?:y|ies))(?![a-z])"
            pattern = r"(?<![a-z])" + re.escape(label).replace(r"\ ", r"\s+") + suffix_guard
            if re.search(pattern, source):
                return alias
        else:
            pattern = r"(?<![\u4e00-\u9fff])" + re.escape(label) + r"(?![\u4e00-\u9fff])"
            if re.search(pattern, source):
                return alias
    return None


def contains_system_word(text):
    source = unicodedata.normalize("NFKC", text or "").lower()
    return "系统" in source or re.search(r"(?<![a-z])system(?![a-z])", source) is not None


def detect_bc_system_columns(text):
    source = unicodedata.normalize("NFKC", text or "")
    for pattern in BC_SYSTEM_COLUMN_PATTERNS:
        match = pattern.search(source)
        if not match:
            continue
        b_label = match.group(1)
        c_label = match.group(2)
        if contains_system_word(b_label) and contains_system_word(c_label):
            return {
                "matched": True,
                "matched_alias": "B/C列均包含系统",
                "b_label": " ".join(b_label.split()),
                "c_label": " ".join(c_label.split())
            }
    return {"matched": False}


def enforce_strict_field_labels(text, field_results):
    strict_ids = set(STRICT_FIELD_LABELS)
    bc_system_columns = detect_bc_system_columns(text)
    adjusted = []
    for item in field_results:
        if item["id"] not in strict_ids:
            adjusted.append(item)
            continue
        matched_alias = has_strict_field_label(text, STRICT_FIELD_LABELS[item["id"]], item["id"])
        if item["id"] in ("ship_function_system", "system", "system_category") and bc_system_columns["matched"]:
            matched_alias = bc_system_columns["matched_alias"]
        adjusted.append({
            **item,
            "matched": matched_alias is not None,
            "matched_alias": matched_alias,
            "strict_field_check": True,
            "bc_system_column_check": item["id"] in ("ship_function_system", "system", "system_category") and bc_system_columns["matched"],
            "bc_system_columns": bc_system_columns if item["id"] in ("ship_function_system", "system", "system_category") else None,
            "hint": FIELD_DISPLAY_HINTS.get(item["id"], "")
        })
    return adjusted


def summarize_matches(results):
    matched = [item for item in results if item["matched"]]
    missing = [item for item in results if not item["matched"]]
    return {
        "matched": matched,
        "missing": missing,
        "total": len(results),
        "matched_count": len(matched),
        "missing_count": len(missing)
    }


def split_inventory_row(line):
    if "|" in line:
        return [part.strip() for part in line.split("|")]
    if "\t" in line:
        return [part.strip() for part in line.split("\t")]
    return []


def is_probable_inventory_data_row(cells, min_cells=REQUIRED_INVENTORY_FIELD_COUNT):
    if len(cells) < min_cells:
        return False
    first = normalize_text(cells[0])
    if first in ("项目编号", "itemnumber", "itemno", "no", "序号", "列号"):
        return False
    return bool(first and (re.search(r"\d", cells[0]) or len(cells) >= 8))


def extract_inventory_rows(asset_text, min_cells=REQUIRED_INVENTORY_FIELD_COUNT):
    rows = []
    for line in (asset_text or "").splitlines():
        cells = split_inventory_row(line)
        if not is_probable_inventory_data_row(cells, min_cells):
            continue
        rows.append(cells)
    return rows


def review_filling_completeness(asset_text):
    rows = extract_inventory_rows(asset_text)
    issues = []
    if not rows:
        return {
            "ok": False,
            "checked_rows": 0,
            "issues": [{
                "row": "",
                "missing_fields": ["无法识别资产清单数据行"],
                "detail": "未能从文本中稳定识别资产清单表格行，请结合 PDF 原文人工确认填写完整性。"
            }],
            "warnings": ["未能稳定识别表格行，填写完整性结果需要人工确认。"]
        }

    rules = load_asset_rules()
    field_names = [item["name"] for item in rules["inventory_fields"]]
    for index, cells in enumerate(rows, start=1):
        missing_fields = []
        for field_index, field_name in enumerate(field_names[:REQUIRED_INVENTORY_FIELD_COUNT]):
            if field_index >= len(cells) or not cells[field_index].strip():
                missing_fields.append(field_name)
        if missing_fields:
            row_label = cells[0].strip() if cells and cells[0].strip() else f"第 {index} 行"
            issues.append({
                "row": row_label,
                "missing_fields": missing_fields,
                "detail": f"{row_label} 缺少：{'、'.join(missing_fields)}"
            })
    return {
        "ok": len(issues) == 0,
        "checked_rows": len(rows),
        "issues": issues,
        "warnings": []
    }


def extract_asset_c_column_systems(asset_text):
    systems = []
    seen = set()
    for cells in extract_inventory_rows(asset_text, min_cells=3):
        if len(cells) < 3:
            continue
        value = cells[2].strip()
        key = normalize_text(value)
        if not key or key in seen:
            continue
        seen.add(key)
        systems.append({
            "row": cells[0].strip() if cells and cells[0].strip() else "",
            "system": value
        })
    return systems


def review_topology_consistency(asset_text, topology_text):
    systems = extract_asset_c_column_systems(asset_text)
    normalized_topology = normalize_text(topology_text)
    missing = []
    matched = []
    for item in systems:
        system_name = item["system"]
        if normalize_text(system_name) and normalize_text(system_name) in normalized_topology:
            matched.append(item)
        else:
            missing.append(item)
    warnings = []
    if not systems:
        warnings.append("未能从资产清单中稳定识别 C 列系统，无法完整核查拓扑图一致性。")
    if not topology_text.strip():
        warnings.append("网络拓扑图未识别到文本，无法核查资产清单 C 列系统是否体现。")
    return {
        "ok": bool(systems) and len(missing) == 0,
        "asset_c_systems": systems,
        "matched": matched,
        "missing": missing,
        "warnings": warnings
    }


def review_asset_inventory(asset_text):
    rules = load_asset_rules()
    system_results = match_aliases(asset_text, rules["system_scope"])
    field_results = match_inventory_field_headers(asset_text, rules["inventory_fields"])
    system_summary = summarize_matches(system_results)
    field_summary = summarize_matches(field_results)

    warnings = []
    if len(asset_text.strip()) < 30:
        warnings.append("资产清单 PDF 中可复制文字较少，可能需要 OCR 后再进行完整检验。")

    ok = (
        system_summary["missing_count"] == 0
        and field_summary["missing_count"] == 0
    )

    return {
        "ok": ok,
        "system_scope": system_summary,
        "fields": field_summary,
        "warnings": warnings
    }
