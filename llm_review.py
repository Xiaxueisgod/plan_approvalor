import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path


CONFIG_PATH = Path(__file__).resolve().parent / "llm_config.json"


def load_llm_config():
    if not CONFIG_PATH.exists():
        return {"enabled": False}
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        config = json.load(f)

    env_enabled = os.environ.get("PLAN_APPROVAL_LLM_ENABLED")
    if env_enabled is not None:
        config["enabled"] = env_enabled.strip().lower() in ("1", "true", "yes", "on")

    config["model"] = os.environ.get("PLAN_APPROVAL_LLM_MODEL", config.get("model", "qwen2.5:7b"))
    config["endpoint"] = os.environ.get("PLAN_APPROVAL_LLM_ENDPOINT", config.get("endpoint", "http://127.0.0.1:11434/api/chat"))
    return config


def clip_text(text, limit):
    text = text or ""
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[内容已截断]"


def extract_json_object(text):
    text = (text or "").strip()
    if text.startswith("{") and text.endswith("}"):
        return json.loads(text)
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ValueError("模型未返回 JSON 对象。")
    return json.loads(match.group(0))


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


def build_asset_prompt(asset_text, topology_text, design_text, deterministic_result, max_text_chars):
    compact_result = {
        "system_scope_missing": [item["name"] for item in deterministic_result["system_scope"]["missing"]],
        "field_missing": [item["name"] for item in deterministic_result["fields"]["missing"]],
        "closure_checks": deterministic_result["closure"]["checks"]
    }
    return f"""
你是船舶网络安全审图辅助审核员。请基于资产清单、网络拓扑图、网络安全设计说明书的可提取文字，以及确定性规则检查结果，进行辅助审查。

请重点发挥大模型优势：
1. 识别中英文、缩写、别名、命名不一致但可能为同一系统或设备的情况。
2. 判断资产清单与网络拓扑图、设计说明书之间是否存在语义不一致。
3. 发现确定性关键词规则可能漏判的疑似系统、设备、区域、协议、接口信息。
4. 给出需人工确认的审图意见，不要直接替代审图人员作最终结论。

只输出 JSON，不要输出 Markdown。JSON 格式如下：
{{
  "summary": "一句话总结",
  "findings": [
    {{
      "severity": "high|medium|low",
      "category": "系统范围|清单字段|资料闭环|命名一致性|人工确认",
      "item": "具体对象",
      "detail": "具体问题或判断依据",
      "recommendation": "建议"
    }}
  ],
  "suggestions": ["后续人工审查建议"]
}}

确定性规则检查结果：
{json.dumps(compact_result, ensure_ascii=False)}

资产清单文字：
{clip_text(asset_text, max_text_chars)}

网络拓扑图文字：
{clip_text(topology_text, max_text_chars)}

网络安全设计说明书文字：
{clip_text(design_text, max_text_chars)}
""".strip()


def call_ollama_chat(config, prompt):
    payload = {
        "model": config.get("model", "qwen2.5:7b"),
        "messages": [
            {
                "role": "system",
                "content": "你是严谨的船舶网络安全审图辅助审核员。只输出合法 JSON。"
            },
            {"role": "user", "content": prompt}
        ],
        "stream": False,
        "format": "json"
    }
    request = urllib.request.Request(
        config.get("endpoint", "http://127.0.0.1:11434/api/chat"),
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    timeout = int(config.get("timeout_seconds", 60))
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read().decode("utf-8"))
    return data.get("message", {}).get("content", "")


def review_asset_with_local_llm(asset_text, topology_text, design_text, deterministic_result):
    config = load_llm_config()
    if not config.get("enabled"):
        return disabled_result()
    if config.get("provider") != "ollama":
        return disabled_result("当前仅预留 Ollama 本地模型接入。")

    try:
        prompt = build_asset_prompt(
            asset_text,
            topology_text,
            design_text,
            deterministic_result,
            int(config.get("max_text_chars", 6000))
        )
        content = call_ollama_chat(config, prompt)
        parsed = extract_json_object(content)
        return {
            "enabled": True,
            "status": "completed",
            "provider": "ollama",
            "model": config.get("model", ""),
            "summary": parsed.get("summary", "本地大模型已完成辅助检验。"),
            "findings": parsed.get("findings", []),
            "suggestions": parsed.get("suggestions", [])
        }
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
        return {
            "enabled": True,
            "status": "unavailable",
            "provider": "ollama",
            "model": config.get("model", ""),
            "summary": f"本地大模型暂不可用：{exc}",
            "findings": [],
            "suggestions": ["请确认本地模型服务已启动、模型名称正确，并能访问 Ollama API。"]
        }
