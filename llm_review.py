import json
import os
import re
import socket
import urllib.error
import urllib.request
from pathlib import Path


PROJECT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PROJECT_DIR / "llm_config.json"
ENV_PATH = PROJECT_DIR / ".env"

DISTINCT_REQUIRED_FIELDS = {
    "ship_function_system": {
        "name": "船舶功能和系统（B列）",
        "examples": ["Ship functions and systems", "船舶功能和系统"]
    },
    "system": {
        "name": "系统（C列）",
        "examples": ["System", "系统"]
    },
    "system_category": {
        "name": "系统相关字段组",
        "examples": ["B列和C列均为系统相关项目名", "B/C列均包含系统"]
    }
}

FIELD_SUBSTITUTION_RULES = {
    "ship_function_system": {
        "forbidden_only_terms": ["系统", "system", "system category", "category"],
        "required_hint": "未识别到 B 列系统相关字段。"
    },
    "system": {
        "forbidden_only_terms": ["船舶功能和系统", "ship functions and systems", "system category", "category"],
        "required_hint": "未识别到 C 列系统相关字段。"
    }
}

FIELD_HEADER_ALIASES = {
    "system_category": ["系统分类", "系统类别", "system category", "category"],
    "manufacturer": ["品牌/厂家", "品牌/制造商", "品牌", "厂家", "制造商", "brand/manufacturer", "brand manufacturer", "manufacturer"],
    "model_type": ["型号", "型号/类型", "model/type", "model type", "model"],
    "unique_id": ["唯一识别号", "唯一标识符", "unique identifier", "unique id"],
    "os": ["操作系统版本和补丁", "操作系统", "operating system", "os version and patch"],
    "firmware": ["固件-版本和补丁", "固件-含版本和补丁信息", "固件版本", "firmware version and patch", "firmware"],
    "software": ["软件和版本", "software and version", "software version"],
    "location": ["位置", "部署位置", "安装位置", "location"],
    "security_zone": ["所属安全区域", "安全区域", "security zone"],
    "function_purpose": ["功能/目的的描述", "功能和目的的描述", "functionality purpose", "function and purpose"],
    "physical_interface": ["物理接口", "physical interface"],
    "communication_protocol": ["支持的通讯协议", "支持的通信协议", "communication protocols", "communication protocol"],
    "update_record": ["更新日志", "更新记录", "update log", "update record"]
}

FIELD_FORBIDDEN_EVIDENCE = {
    "firmware": ["更新日志", "更新记录", "update log", "update record", "software", "软件"],
    "software": ["更新日志", "更新记录", "update log", "update record"],
    "os": ["更新日志", "更新记录", "update log", "update record"],
    "model_type": ["更新日志", "更新记录", "update log", "update record"],
    "unique_id": ["更新日志", "更新记录", "update log", "update record"]
}


def load_dotenv():
    if not ENV_PATH.exists():
        return
    with ENV_PATH.open("r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and not os.environ.get(key):
                os.environ[key] = value


def load_llm_config():
    load_dotenv()
    if not CONFIG_PATH.exists():
        return {"enabled": False}
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        config = json.load(f)

    env_enabled = os.environ.get("PLAN_APPROVAL_LLM_ENABLED")
    if env_enabled is not None:
        config["enabled"] = env_enabled.strip().lower() in ("1", "true", "yes", "on")

    config["model"] = os.environ.get("PLAN_APPROVAL_LLM_MODEL", config.get("model", "qwen2.5:3b"))
    config["endpoint"] = os.environ.get("PLAN_APPROVAL_LLM_ENDPOINT", config.get("endpoint", "http://127.0.0.1:11434/api/chat"))
    cloud = config.setdefault("cloud", {})
    env_cloud_enabled = os.environ.get("PLAN_APPROVAL_CLOUD_LLM_ENABLED")
    if env_cloud_enabled is not None:
        cloud["enabled"] = env_cloud_enabled.strip().lower() in ("1", "true", "yes", "on")
    cloud["endpoint"] = os.environ.get("PLAN_APPROVAL_CLOUD_LLM_ENDPOINT", cloud.get("endpoint", ""))
    cloud["model"] = os.environ.get("PLAN_APPROVAL_CLOUD_LLM_MODEL", cloud.get("model", ""))
    cloud["api_key_env"] = os.environ.get("PLAN_APPROVAL_CLOUD_LLM_API_KEY_ENV", cloud.get("api_key_env", "PLAN_APPROVAL_CLOUD_API_KEY"))
    return config


def clip_text(text, limit):
    text = text or ""
    if not limit or limit <= 0:
        return text
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[文本较长，系统已截取前部内容用于本次复核]"


def extract_json_object(text):
    text = (text or "").strip()
    if not text:
        raise ValueError("模型返回为空。")
    fence_match = re.search(r"```(?:json)?\s*(.*?)```", text, re.S | re.I)
    if fence_match:
        text = fence_match.group(1).strip()
    if text.startswith("{") and text.endswith("}"):
        return json.loads(text)
    start = text.find("{")
    if start < 0:
        raise ValueError("模型未返回 JSON 对象。")

    depth = 0
    in_string = False
    escape = False
    for index, char in enumerate(text[start:], start=start):
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start:index + 1])
    raise ValueError("模型返回的 JSON 不完整。")


def disabled_result(reason="本地大模型未启用。"):
    return {
        "enabled": False,
        "status": "disabled",
        "provider": "none",
        "model": "",
        "summary": reason,
        "findings": [],
        "suggestions": [
            "后续安装本地大模型后，可启用语义一致性、同义名称匹配、疑似遗漏项识别和审查意见归纳。"
        ]
    }


def missing_items_for_recheck(deterministic_result):
    items = []
    for item in deterministic_result["system_scope"]["missing"]:
        items.append({
            "category": "系统范围",
            "id": item["id"],
            "name": item["name"]
        })
    for item in deterministic_result["fields"]["missing"]:
        items.append({
            "category": "清单字段",
            "id": item["id"],
            "name": item["name"]
        })
    return items


def build_asset_prompt(asset_text, topology_text, design_text, deterministic_result, max_text_chars):
    missing_items = missing_items_for_recheck(deterministic_result)[:8]
    matched_summary = {
        "matched_system_scope": [item["name"] for item in deterministic_result["system_scope"]["matched"]],
        "matched_fields": [item["name"] for item in deterministic_result["fields"]["matched"]]
    }
    return f"""
你是船舶网络安全审图辅助审核员。规则已先检验资产清单，下面只需要复核“规则判为缺失”的项目是否可能被同义词、缩写、英文表达、OCR 错字覆盖。
不要重审全部文件，不要替代人工最终结论。

只输出 JSON。格式：
{{"summary":"一句话总结","rechecks":[{{"category":"系统范围|清单字段","item":"缺失项名称","decision":"confirmed_missing|alias_matched|ocr_uncertain|manual_review","evidence":"原文证据，没有则为空","reason":"判断理由","recommendation":"建议"}}],"suggestions":["人工复核建议"]}}

需复核缺失项:
{json.dumps(missing_items, ensure_ascii=False)}

已命中摘要:
{json.dumps(matched_summary, ensure_ascii=False)}

资产清单片段:
{clip_text(asset_text, max_text_chars)}
""".strip()


def build_single_recheck_prompt(asset_text, item, max_text_chars):
    return f"""
文本:
{clip_text(asset_text, max_text_chars)}

问题: 是否包含“{item['name']}”的等效表达/英文缩写/OCR近似写法?
只回答 A 或 B 或 C。A=有; B=没有; C=不确定
""".strip()


def build_cloud_recheck_prompt(asset_text, item, local_recheck, max_text_chars):
    return f"""
你是船舶网络安全审图辅助审核员。请只复核一个规则缺失项，不要重审整份文件。
本地模型快速判断只作为触发原因，不作为最终结论。你的任务是基于下方更长的 OCR/提取文本给出相对确定的复核结论。

规则缺失项：
{json.dumps({"category": item.get("category"), "id": item.get("id"), "name": item.get("name")}, ensure_ascii=False)}

重要字段区分规则：
{json.dumps(DISTINCT_REQUIRED_FIELDS, ensure_ascii=False)}

禁止替代规则：
{json.dumps(FIELD_SUBSTITUTION_RULES.get(item.get("id"), {}), ensure_ascii=False)}

本地模型快速判断：
{json.dumps(local_recheck, ensure_ascii=False)}

资产清单 OCR/提取文本：
{clip_text(asset_text, max_text_chars)}

请判断该缺失项是否被文本中的同义词、英文缩写、近似 OCR 文本覆盖。
判断要求：
1. 若文本中能找到明确或高度相近的证据，decision 使用 alias_matched，并摘录证据。
2. 若文本中没有直接或近似证据，decision 使用 confirmed_missing。
3. 只有当文本明显乱码、缺页或上下文完全不足时，才允许使用 ocr_uncertain 或 manual_review。
4. 不要因为本地模型说“不确定”就继续输出不确定；需要重新独立判断。
5. 对清单字段复核时，必须以“字段/列标题是否存在”为准；同一行里的系统名称、设备名称或内容值不能替代表头字段。
6. 试验规则：若 OCR/提取文本能明确识别 B 列和 C 列，且 B 列、C 列表头均包含“系统 / system”，则 B/C 两个系统相关字段可判为已覆盖。
7. 若无法明确识别 B/C 列位置，则仍按具体字段名称判断，不要用正文内容里的系统名称替代表头字段。
8. 不再要求“系统类别 / System category / Category”必须作为独立字段出现；若 B 列和 C 列都能确认为系统相关项目名，则该系统相关字段组满足要求。
9. 对“固件、软件、操作系统、型号、唯一识别号”等清单字段，只有出现对应表头才算覆盖；更新日志、更新记录、备注列或数据行内容不能替代这些表头。

只输出 JSON：
{{"decision":"confirmed_missing|alias_matched|ocr_uncertain|manual_review","evidence":"原文证据，没有则为空","reason":"简短理由","recommendation":"审图建议"}}
""".strip()


def build_cloud_batch_recheck_prompt(asset_text, items, max_text_chars):
    return f"""
你是船舶网络安全审图辅助审核员。请批量复核规则检出的缺失项，只基于下方资产清单 OCR/提取文本判断。

待复核项目：
{json.dumps(items, ensure_ascii=False)}

资产清单 OCR/提取文本：
{clip_text(asset_text, max_text_chars)}

判断要求：
1. 对“清单字段”，只检查表头/列标题是否存在对应字段；数据行内容、更新日志、备注、说明文字不能替代表头。
2. 对“固件、软件、操作系统、型号、唯一识别号”等字段，只有出现对应表头才算覆盖；更新日志/更新记录不能覆盖这些字段。
3. 若 B 列和 C 列都能确认为系统相关项目名，则系统相关字段组满足要求。
4. 对“系统范围”，可用中文、英文、缩写、明显同义表达判断是否覆盖。
5. 每个待复核项目都必须返回一条 recheck，不要遗漏。

只输出 JSON：
{{"rechecks":[{{"id":"待复核项目id","decision":"confirmed_missing|alias_matched|ocr_uncertain|manual_review","evidence":"原文证据，没有则为空","reason":"简短理由","recommendation":"审图建议"}}]}}
""".strip()


def parse_single_recheck_response(text, item):
    raw = (text or "").strip()
    first = raw[:1].upper()
    evidence = ""
    reason = raw
    if first == "A":
        decision = "alias_matched"
        reason = "模型快速分类为：文本中可能存在等效表达。"
        recommendation = "建议人工在 PDF 原文中确认该表达是否可覆盖规则缺失项。"
    elif first == "C":
        decision = "ocr_uncertain"
        reason = "模型快速分类为：OCR 或上下文不确定。"
        recommendation = "建议查看 PDF 原文或提高 OCR 质量后复核。"
    else:
        decision = "confirmed_missing"
        reason = "模型快速分类为：未发现等效表达。"
        recommendation = "建议补充该项或说明不适用原因。"
    return {
        "category": item.get("category", "人工确认"),
        "item": item.get("name", "未命名项"),
        "decision": decision,
        "evidence": evidence,
        "reason": reason,
        "recommendation": recommendation,
        "raw_response": raw
    }


def text_has_any(text, terms):
    normalized = (text or "").lower()
    return any((term or "").lower() in normalized for term in terms)


def compact_header_text(text):
    text = (text or "").lower()
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", text)


def validate_inventory_field_header_recheck(recheck, item):
    if item.get("category") != "清单字段" or recheck.get("decision") != "alias_matched":
        return recheck

    field_id = item.get("id", "")
    evidence = recheck.get("evidence", "")
    reason = recheck.get("reason", "")
    combined = f"{evidence}\n{reason}"
    compact = compact_header_text(combined)
    aliases = FIELD_HEADER_ALIASES.get(field_id, [item.get("name", "")])
    has_header_alias = any(compact_header_text(alias) in compact for alias in aliases if alias)
    has_forbidden_evidence = text_has_any(combined, FIELD_FORBIDDEN_EVIDENCE.get(field_id, []))

    if not has_header_alias or has_forbidden_evidence:
        corrected = dict(recheck)
        corrected["decision"] = "confirmed_missing"
        corrected["evidence"] = ""
        corrected["reason"] = f"清单项目完整性只核查表头字段，未识别到“{item.get('name')}”对应的独立表头。"
        corrected["recommendation"] = f"请在资产清单表头中补充或确认“{item.get('name')}”字段。"
        corrected["field_header_corrected"] = True
        return corrected
    return recheck


def validate_field_substitution(recheck, item):
    if recheck.get("decision") != "alias_matched":
        return recheck
    rule = FIELD_SUBSTITUTION_RULES.get(item.get("id"))
    if not rule:
        return recheck

    evidence = recheck.get("evidence", "")
    reason = recheck.get("reason", "")
    combined = f"{evidence}\n{reason}"
    forbidden_terms = rule.get("forbidden_only_terms", [])
    required_terms = {
        "ship_function_system": ["船舶功能和系统", "ship functions and systems", "ship function and system"],
        "system": ["系统", "system"]
    }.get(item.get("id"), [])

    if text_has_any(combined, forbidden_terms) and not text_has_any(evidence, required_terms):
        corrected = dict(recheck)
        corrected["decision"] = "confirmed_missing"
        corrected["evidence"] = ""
        corrected["reason"] = rule["required_hint"]
        corrected["recommendation"] = f"请在资产清单表头中补充或确认“{item.get('name')}”字段。"
        corrected["field_substitution_corrected"] = True
        return corrected
    return recheck


def normalize_cloud_recheck(parsed, item):
    decision = parsed.get("decision", "manual_review")
    if decision not in ("confirmed_missing", "alias_matched", "ocr_uncertain", "manual_review"):
        decision = "manual_review"
    recheck = {
        "category": item.get("category", "人工确认"),
        "item": item.get("name", "未命名项"),
        "decision": decision,
        "evidence": parsed.get("evidence", ""),
        "reason": parsed.get("reason", "网络复核未给出明确理由。"),
        "recommendation": parsed.get("recommendation", "请人工复核该项。"),
        "raw_response": parsed.get("raw_response", ""),
        "deep_rechecked": True
    }
    recheck = validate_inventory_field_header_recheck(recheck, item)
    return validate_field_substitution(recheck, item)


def findings_from_rechecks(rechecks):
    findings = []
    for item in rechecks:
        decision = item.get("decision", "manual_review")
        recheck_source = "网络模型深度复核" if item.get("deep_rechecked") else "本机快速复核"
        evidence = item.get("evidence", "")
        reason = item.get("reason", "")
        if decision == "alias_matched":
            severity = "low"
            detail = f"{recheck_source}认为该项已覆盖。{reason}"
        elif decision == "ocr_uncertain":
            severity = "medium"
            detail = f"{recheck_source}仍无法确认该项是否存在。{reason}"
        elif decision == "confirmed_missing":
            severity = "high"
            detail = f"{recheck_source}确认该项缺失。{reason}"
        else:
            severity = "medium"
            detail = f"{recheck_source}建议人工确认该项。{reason}"
        if evidence:
            detail = f"{detail} 证据：{evidence}"
        findings.append({
            "severity": severity,
            "category": item.get("category", "人工确认"),
            "item": item.get("item", "未命名项"),
            "detail": detail.strip(),
            "recommendation": item.get("recommendation", "请人工复核该项。"),
            "decision": decision,
            "evidence": evidence
        })
    return findings


def call_ollama_chat(config, prompt):
    payload = {
        "model": config.get("model", "qwen2.5:3b"),
        "messages": [
            {
                "role": "system",
                "content": "你是严谨的船舶网络安全审图辅助审核员。只输出合法 JSON。"
            },
            {"role": "user", "content": prompt}
        ],
        "stream": False,
        "options": {
            "temperature": 0.1,
            "num_ctx": int(config.get("num_ctx", 2048)),
            "num_predict": int(config.get("num_predict", 800))
        }
    }
    request = urllib.request.Request(
        config.get("endpoint", "http://127.0.0.1:11434/api/chat"),
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    timeout = int(config.get("timeout_seconds", 180))
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read().decode("utf-8"))
    return data.get("message", {}).get("content", "")


def call_cloud_chat(config, prompt):
    cloud = config.get("cloud", {})
    endpoint = cloud.get("endpoint", "")
    model = cloud.get("model", "")
    api_key_env = cloud.get("api_key_env", "PLAN_APPROVAL_CLOUD_API_KEY")
    api_key = os.environ.get(api_key_env, "")
    if not endpoint or not model:
        raise ValueError("AI 深度复核服务地址或模型未配置。")
    if not api_key:
        raise ValueError(f"AI 深度复核凭证未配置，请在启动前设置环境变量：{api_key_env}。")

    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": "你是严谨的船舶网络安全审图辅助审核员。只输出合法 JSON。"
            },
            {"role": "user", "content": prompt}
        ],
        "temperature": float(cloud.get("temperature", 0.1)),
        "max_tokens": int(cloud.get("max_tokens", 300)),
        "response_format": {"type": "json_object"}
    }
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}"
        },
        method="POST"
    )
    timeout = int(cloud.get("timeout_seconds", 60))
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read().decode("utf-8"))
    if "error" in data:
        message = data.get("error", {}).get("message") or data.get("error")
        raise ValueError(f"AI 深度复核接口返回错误：{message}")
    choices = data.get("choices") or []
    if not choices:
        raise ValueError("AI 深度复核接口未返回候选结果。")
    message = choices[0].get("message", {})
    content = message.get("content", "")
    if not content:
        finish_reason = choices[0].get("finish_reason", "")
        raise ValueError(f"AI 深度复核返回为空，结束原因：{finish_reason or '未知'}。")
    return content


def call_single_recheck(config, asset_text, item):
    single_config = dict(config)
    single_config["num_ctx"] = int(config.get("single_num_ctx", 512))
    single_config["num_predict"] = int(config.get("single_num_predict", 32))
    prompt = build_single_recheck_prompt(
        asset_text,
        item,
        int(config.get("single_text_chars", config.get("max_text_chars", 300)))
    )
    content = call_ollama_chat(single_config, prompt)
    return parse_single_recheck_response(content, item)


def should_cloud_recheck(recheck):
    return recheck.get("decision") in ("ocr_uncertain", "manual_review")


def call_cloud_recheck(config, asset_text, item, local_recheck):
    prompt = build_cloud_recheck_prompt(
        asset_text,
        item,
        local_recheck,
        int(config.get("cloud", {}).get("text_chars", 1400))
    )
    content = call_cloud_chat(config, prompt)
    try:
        parsed = extract_json_object(content)
    except (ValueError, json.JSONDecodeError) as exc:
        parsed = {
            "decision": "manual_review",
            "evidence": "",
            "reason": f"AI 深度复核返回格式异常，解析原因：{exc}",
            "recommendation": "请重新点击检验；若持续出现，请减少 PDF 页数或改用更高上限的模型配置。",
            "raw_response": content
        }
    return normalize_cloud_recheck(parsed, item)


def call_cloud_batch_recheck(config, asset_text, items):
    if not items:
        return []
    prompt = build_cloud_batch_recheck_prompt(
        asset_text,
        items,
        int(config.get("cloud", {}).get("text_chars", 1400))
    )
    content = call_cloud_chat(config, prompt)
    parsed = extract_json_object(content)
    recheck_data = parsed.get("rechecks", [])
    by_id = {item.get("id"): item for item in recheck_data if isinstance(item, dict)}
    rechecks = []
    for item in items:
        parsed_item = by_id.get(item.get("id"), {})
        if not parsed_item:
            parsed_item = {
                "decision": "manual_review",
                "evidence": "",
                "reason": "AI 批量复核未返回该项结果。",
                "recommendation": "请结合 PDF 原文人工复核。"
            }
        rechecks.append(normalize_cloud_recheck(parsed_item, item))
    return rechecks


def chunk_items(items, size):
    for index in range(0, len(items), size):
        yield items[index:index + size]


def call_cloud_chunked_recheck(config, asset_text, items):
    cloud = config.get("cloud", {})
    batch_size = max(1, int(cloud.get("batch_size", 4)))
    rechecks = []
    errors = []
    for batch in chunk_items(items, batch_size):
        try:
            rechecks.extend(call_cloud_batch_recheck(config, asset_text, batch))
        except Exception as exc:
            errors.append(str(exc))
            for item in batch:
                rechecks.append({
                    "category": item.get("category", "人工确认"),
                    "item": item.get("name", "未命名项"),
                    "decision": "manual_review",
                    "evidence": "",
                    "reason": f"该批次 AI 复核失败：{exc}",
                    "recommendation": "请结合 PDF 原文人工复核该项。",
                    "deep_rechecked": True
                })
    return rechecks, errors


def review_asset_with_local_llm(asset_text, topology_text, design_text, deterministic_result, force_enabled=False):
    config = load_llm_config()
    if force_enabled:
        config["enabled"] = True
    if not config.get("enabled"):
        return disabled_result()
    if config.get("provider") != "ollama":
        return disabled_result("当前仅预留 Ollama 本地模型接入。")

    try:
        missing_items = missing_items_for_recheck(deterministic_result)
        if not missing_items:
            return {
                "enabled": True,
                "status": "skipped",
                "provider": "ollama",
                "model": config.get("model", ""),
        "summary": "规则检验未发现系统范围或清单字段缺失，未触发 AI 复核。",
                "findings": [],
                "rechecks": [],
                "suggestions": ["如存在扫描表格识别问题，请结合 PDF 原文人工复核。"]
            }
        configured_limit = int(config.get("max_recheck_items", 0))
        limit = len(missing_items) if configured_limit <= 0 else min(configured_limit, len(missing_items))
        rechecks = []
        cloud_enabled = bool(config.get("cloud", {}).get("enabled"))
        if cloud_enabled:
            rechecks, errors = call_cloud_chunked_recheck(config, asset_text, missing_items[:limit])
            categories = sorted({item.get("category", "复核项") for item in rechecks})
            suggestions = ["模型复核仅作为别名/OCR 辅助判断，请结合 PDF 原文和规则检验结果人工确认。"]
            if errors:
                suggestions.append(f"部分 AI 批次复核失败 {len(errors)} 次，失败项已按人工确认处理。")
            return {
                "enabled": True,
                "status": "completed",
                "provider": "hybrid",
                "model": "AI",
                "summary": f"AI 已分批复核 {len(rechecks)} 项：{'、'.join(categories)}。",
                "findings": findings_from_rechecks(rechecks),
                "rechecks": rechecks,
                "suggestions": suggestions
            }
        for item in missing_items[:limit]:
            try:
                local_recheck = call_single_recheck(config, asset_text, item)
            except Exception as exc:
                if cloud_enabled:
                    local_recheck = {
                        "category": item.get("category", "人工确认"),
                        "item": item.get("name", "未命名项"),
                        "decision": "manual_review",
                        "evidence": "",
                        "reason": f"本机快速复核不可用：{exc}",
                        "recommendation": "已转入深度复核。"
                    }
                else:
                    raise
            if cloud_enabled and should_cloud_recheck(local_recheck):
                try:
                    rechecks.append(call_cloud_recheck(config, asset_text, item, local_recheck))
                except Exception as exc:
                    local_recheck["deep_recheck_error"] = str(exc)
                    local_recheck["reason"] = "本机快速复核不可用，AI 深度复核未完成。"
                    local_recheck["recommendation"] = "请确认 AI 复核服务凭证、网络连接或本机模型服务配置后重试；本项暂按人工确认处理。"
                    rechecks.append(local_recheck)
            else:
                rechecks.append(local_recheck)
        categories = sorted({item.get("category", "复核项") for item in rechecks})
        return {
            "enabled": True,
            "status": "completed",
            "provider": "hybrid",
            "model": "AI",
            "summary": f"AI 已复核 {len(rechecks)} 项：{'、'.join(categories)}。",
            "findings": findings_from_rechecks(rechecks),
            "rechecks": rechecks,
            "suggestions": ["模型复核仅作为别名/OCR 辅助判断，请结合 PDF 原文和规则检验结果人工确认。"]
        }
    except (urllib.error.URLError, TimeoutError, socket.timeout, ValueError, json.JSONDecodeError) as exc:
        return {
            "enabled": True,
            "status": "unavailable",
            "provider": "ai",
            "model": "AI",
            "summary": f"AI 辅助检验暂不可用：{exc}",
            "findings": [],
            "suggestions": ["请确认模型服务、模型名称或网络模型 API Key 配置正确。"]
        }
