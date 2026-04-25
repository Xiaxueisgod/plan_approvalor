import json
import re
import unicodedata
from pathlib import Path


RULES_PATH = Path(__file__).resolve().parent / "asset_rules.json"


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


def review_closure(asset_text, topology_text="", design_text=""):
    warnings = []
    checks = []

    if not topology_text.strip():
        warnings.append("未上传网络拓扑图，无法核查资产清单与网络拓扑图的一致性。")
    if not design_text.strip():
        warnings.append("未上传网络安全设计说明书，无法核查资产清单与设计说明书的一致性。")

    rules = load_asset_rules()
    asset_systems = match_aliases(asset_text, rules["system_scope"])
    asset_matched_ids = {item["id"] for item in asset_systems if item["matched"]}

    for doc_key, doc_name, doc_text in [
        ("topology", "网络拓扑图", topology_text),
        ("design", "网络安全设计说明书", design_text)
    ]:
        if not doc_text.strip():
            continue
        doc_systems = match_aliases(doc_text, rules["system_scope"])
        doc_matched_ids = {item["id"] for item in doc_systems if item["matched"]}
        missing_in_doc = [
            item for item in asset_systems
            if item["matched"] and item["id"] not in doc_matched_ids
        ]
        extra_in_doc = [
            item for item in doc_systems
            if item["matched"] and item["id"] not in asset_matched_ids
        ]
        checks.append({
            "document": doc_key,
            "document_name": doc_name,
            "ok": len(missing_in_doc) == 0 and len(extra_in_doc) == 0,
            "missing_in_document": missing_in_doc,
            "extra_in_document": extra_in_doc
        })

    return checks, warnings


def review_asset_inventory(asset_text, topology_text="", design_text=""):
    rules = load_asset_rules()
    system_results = match_aliases(asset_text, rules["system_scope"])
    field_results = match_aliases(asset_text, rules["inventory_fields"])
    closure_checks, closure_warnings = review_closure(asset_text, topology_text, design_text)

    system_summary = summarize_matches(system_results)
    field_summary = summarize_matches(field_results)
    closure_ok = bool(closure_checks) and all(item["ok"] for item in closure_checks)

    warnings = []
    warnings.extend(closure_warnings)
    if len(asset_text.strip()) < 30:
        warnings.append("资产清单 PDF 中可复制文字较少，可能需要 OCR 后再进行完整检验。")

    ok = (
        system_summary["missing_count"] == 0
        and field_summary["missing_count"] == 0
        and closure_ok
    )

    return {
        "ok": ok,
        "system_scope": system_summary,
        "fields": field_summary,
        "closure": {
            "ok": closure_ok,
            "checks": closure_checks
        },
        "warnings": warnings
    }
