#!/usr/bin/env python3
import cgi
import html
import io
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import traceback
import unicodedata
import urllib.error
import urllib.request
import webbrowser
from datetime import date, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from asset_review import review_asset_inventory, review_topology_consistency
from llm_review import load_llm_config, review_asset_with_local_llm

try:
    import pdfplumber
except Exception:
    pdfplumber = None

try:
    import PyPDF2
except Exception:
    PyPDF2 = None

try:
    import pypdfium2 as pdfium
except Exception:
    pdfium = None


APP_DIR = Path(__file__).resolve().parent
RULES_PATH = APP_DIR / "rules.json"
HOST = "127.0.0.1"
PORT = 8767


def load_rules():
    with RULES_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def parse_date(value):
    if not value:
        raise ValueError("请输入建造合同签订日期。")
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("建造合同签订日期格式应为 YYYY-MM-DD。")


def in_effect(rule, contract_date):
    start = datetime.strptime(rule["effective_from"], "%Y-%m-%d").date()
    end_value = rule.get("effective_to")
    end = datetime.strptime(end_value, "%Y-%m-%d").date() if end_value else date.max
    return start <= contract_date <= end


def normalize_text(text):
    text = text or ""
    text = unicodedata.normalize("NFKC", text)
    text = text.lower()
    text = re.sub(r"[\s\-_·•:：；;,.，。/\\()[\]【】{}]+", "", text)
    return text


def readable_size(num_bytes):
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / 1024 / 1024:.1f} MB"


def ensure_pdf_file(filename, pdf_bytes):
    if not pdf_bytes:
        raise ValueError("请上传 PDF 文件。")
    if not filename.lower().endswith(".pdf") or not pdf_bytes.startswith(b"%PDF"):
        raise ValueError("上传文件必须是 PDF 格式。")


def extract_text_with_pdfplumber(pdf_bytes):
    if pdfplumber is None:
        return "", []

    page_texts = []
    warnings = []
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp.write(pdf_bytes)
        tmp_path = tmp.name
    try:
        with pdfplumber.open(tmp_path) as pdf:
            for index, page in enumerate(pdf.pages, start=1):
                try:
                    text = page.extract_text(x_tolerance=1, y_tolerance=3) or ""
                except Exception as exc:
                    warnings.append(f"第 {index} 页文字提取失败：{exc}")
                    text = ""
                if text.strip():
                    page_texts.append(f"\n--- Page {index} ---\n{text}")
                try:
                    tables = page.extract_tables() or []
                except Exception as exc:
                    warnings.append(f"第 {index} 页表格提取失败：{exc}")
                    tables = []
                for table_index, table in enumerate(tables, start=1):
                    table_text = format_extracted_table(table)
                    if table_text:
                        page_texts.append(f"\n--- Page {index} Table {table_index} ---\n{table_text}")
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    return "\n".join(page_texts), warnings


def clean_table_cell(value):
    value = "" if value is None else str(value)
    value = unicodedata.normalize("NFKC", value)
    return re.sub(r"\s+", " ", value).strip()


def spreadsheet_column_name(index):
    name = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        name = chr(65 + remainder) + name
    return name


def format_extracted_table(table):
    rows = []
    for row in table or []:
        cells = [clean_table_cell(cell) for cell in (row or [])]
        if any(cells):
            rows.append(cells)
    if not rows:
        return ""

    width = max(len(row) for row in rows)
    output = []
    headers = [spreadsheet_column_name(index) for index in range(width)]
    output.append("列号\t" + "\t".join(headers))
    for row_index, row in enumerate(rows, start=1):
        padded = row + [""] * (width - len(row))
        output.append(f"第{row_index}行\t" + "\t".join(padded))
    return "\n".join(output)


def extract_text_with_pypdf2(pdf_bytes):
    if PyPDF2 is None:
        return "", []

    warnings = []
    page_texts = []
    reader = PyPDF2.PdfReader(io.BytesIO(pdf_bytes))
    for index, page in enumerate(reader.pages, start=1):
        try:
            text = page.extract_text() or ""
        except Exception as exc:
            warnings.append(f"第 {index} 页备用文字提取失败：{exc}")
            text = ""
        if text.strip():
            page_texts.append(f"\n--- Page {index} ---\n{text}")
    return "\n".join(page_texts), warnings


def extract_text_with_pdftotext(pdf_bytes):
    if shutil.which("pdftotext") is None:
        return "", ["系统未安装 pdftotext，已跳过该提取引擎。"]

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as pdf_tmp:
        pdf_tmp.write(pdf_bytes)
        pdf_path = pdf_tmp.name
    txt_fd, txt_path = tempfile.mkstemp(suffix=".txt")
    os.close(txt_fd)

    warnings = []
    try:
        completed = subprocess.run(
            ["pdftotext", "-layout", "-enc", "UTF-8", pdf_path, txt_path],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30
        )
        if completed.returncode != 0:
            warnings.append(f"pdftotext 提取失败：{completed.stderr.strip() or completed.returncode}")
            return "", warnings
        with open(txt_path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(), warnings
    except subprocess.TimeoutExpired:
        return "", ["pdftotext 提取超时。"]
    finally:
        for path in (pdf_path, txt_path):
            try:
                os.unlink(path)
            except OSError:
                pass


def quality_terms():
    terms = set()
    try:
        rules_data = load_rules()
        for doc in rules_data.get("documents", {}).values():
            terms.add(doc.get("name", ""))
            terms.update(doc.get("aliases", []))
    except Exception:
        pass
    try:
        asset_rules_path = APP_DIR / "asset_rules.json"
        with asset_rules_path.open("r", encoding="utf-8") as f:
            asset_rules = json.load(f)
        for group in ("system_scope", "inventory_fields"):
            for item in asset_rules.get(group, []):
                terms.add(item.get("name", ""))
                terms.update(item.get("aliases", []))
    except Exception:
        pass
    return [term for term in terms if term]


def business_keyword_hits(text):
    normalized = normalize_text(text or "")
    return sum(1 for term in quality_terms() if normalize_text(term) in normalized)


def text_quality_score(text):
    text = unicodedata.normalize("NFKC", text or "")
    stripped = text.strip()
    if not stripped:
        return 0

    readable = 0
    suspicious = 0
    for char in stripped:
        category = unicodedata.category(char)
        codepoint = ord(char)
        if char in "\n\r\t ":
            readable += 1
        elif "\u4e00" <= char <= "\u9fff" or char.isalnum():
            readable += 2
        elif category.startswith("P") or category.startswith("S"):
            readable += 1
        if char == "\ufffd" or category == "Co" or (category.startswith("C") and char not in "\n\r\t"):
            suspicious += 4
        if 0xE000 <= codepoint <= 0xF8FF:
            suspicious += 4

    unique_ratio = len(set(stripped)) / max(len(stripped), 1)
    length_score = min(len(stripped), 8000) / 80
    keyword_hits = business_keyword_hits(stripped)
    table_structure_bonus = 800 if "列号\tA\tB\tC" in stripped else 0
    return readable + length_score + unique_ratio * 20 + keyword_hits * 120 + table_structure_bonus - suspicious


def build_combined_text_candidate(candidates):
    parts = []
    seen = set()
    for preferred_engine in ("pdfplumber", "pdftotext", "PyPDF2", "OCR(tesseract)"):
        for candidate in candidates:
            if candidate["engine"] != preferred_engine:
                continue
            text = (candidate.get("text") or "").strip()
            if not text:
                continue
            signature = normalize_text(text[:1000])
            if signature in seen:
                continue
            seen.add(signature)
            parts.append(f"\n=== {preferred_engine} 提取结果 ===\n{text}")
    combined = "\n".join(parts).strip()
    if not combined:
        return None
    return {
        "engine": "综合文本",
        "text": combined,
        "warnings": [],
        "score": text_quality_score(combined)
    }


def split_extraction_sections(text):
    text = (text or "").strip()
    if not text:
        return []
    pattern = re.compile(r"^===\s*(.+?)\s*提取结果\s*===\s*$", re.M)
    matches = list(pattern.finditer(text))
    if not matches:
        return [("当前文本", text)]

    sections = []
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        section_text = text[start:end].strip()
        if section_text:
            sections.append((match.group(1).strip(), section_text))
    return sections


def spaced_character_noise(text):
    text = unicodedata.normalize("NFKC", text or "")
    noisy_sequences = re.findall(r"(?:[A-Za-z\u4e00-\u9fff]\s+){8,}[A-Za-z\u4e00-\u9fff]", text)
    return sum(len(item) for item in noisy_sequences)


def clean_preview_lines(text):
    lines = []
    for line in (text or "").splitlines():
        stripped = line.rstrip()
        if not stripped:
            lines.append("")
            continue
        noise = spaced_character_noise(stripped)
        if len(stripped) > 40 and noise / max(len(stripped), 1) > 0.45:
            continue
        lines.append(stripped)
    cleaned = "\n".join(lines).strip()
    return cleaned or (text or "").strip()


def preview_quality_score(text):
    cleaned = clean_preview_lines(text)
    if not cleaned:
        return -10**9
    structure_bonus = 1000 if "|" in cleaned or "\t" in cleaned else 0
    keyword_bonus = business_keyword_hits(cleaned) * 120
    noise_penalty = spaced_character_noise(cleaned) * 8
    length_bonus = min(len(cleaned), 12000) / 20
    return text_quality_score(cleaned) + structure_bonus + keyword_bonus + length_bonus - noise_penalty


def build_readable_preview(text, limit=12000):
    sections = split_extraction_sections(text)
    if not sections:
        return ""
    ranked = sorted(
        ((preview_quality_score(section_text), engine, clean_preview_lines(section_text)) for engine, section_text in sections),
        key=lambda item: item[0],
        reverse=True
    )
    _, engine, preview = ranked[0]
    if len(sections) > 1:
        preview = f"=== 最清晰预览：{engine} 提取结果 ===\n{preview}"
    if len(preview) > limit:
        return preview[:limit] + "\n[预览内容较长，已截取前部内容]"
    return preview


def tesseract_languages():
    if shutil.which("tesseract") is None:
        return []
    completed = subprocess.run(
        ["tesseract", "--list-langs"],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=10
    )
    output = f"{completed.stdout}\n{completed.stderr}"
    return [
        line.strip()
        for line in output.splitlines()
        if line.strip() and not line.lower().startswith("list of available")
    ]


def preferred_tesseract_language(languages):
    if "chi_sim" in languages and "eng" in languages:
        return "chi_sim+eng"
    if "chi_sim" in languages:
        return "chi_sim"
    if "eng" in languages:
        return "eng"
    return ""


def extract_text_with_ocr(pdf_bytes):
    if pdfium is None:
        return "", ["OCR 需要 pypdfium2 渲染 PDF 页面，但当前环境不可用。"]
    if shutil.which("tesseract") is None:
        return "", ["OCR 未执行：未检测到 tesseract。可安装 Tesseract OCR 后自动启用。"]

    languages = tesseract_languages()
    lang = preferred_tesseract_language(languages)
    if not lang:
        return "", ["OCR 未执行：tesseract 未安装可用语言包，建议安装 chi_sim 和 eng。"]

    warnings = []
    if "chi_sim" not in languages:
        warnings.append("OCR 仅检测到英文语言包，中文识别效果会明显受限；建议安装 chi_sim。")

    max_pages = int(os.environ.get("PLAN_APPROVAL_OCR_MAX_PAGES", "12"))
    scale = float(os.environ.get("PLAN_APPROVAL_OCR_SCALE", "2.5"))

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp.write(pdf_bytes)
        pdf_path = tmp.name

    page_texts = []
    try:
        pdf = pdfium.PdfDocument(pdf_path)
        page_count = len(pdf)
        if page_count > max_pages:
            warnings.append(f"OCR 仅处理前 {max_pages} 页；PDF 共 {page_count} 页。")
        for index in range(min(page_count, max_pages)):
            image_path = ""
            try:
                page = pdf[index]
                bitmap = page.render(scale=scale)
                image = bitmap.to_pil()
                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as image_tmp:
                    image_path = image_tmp.name
                image.save(image_path)
                completed = subprocess.run(
                    ["tesseract", image_path, "stdout", "-l", lang, "--psm", "6"],
                    check=False,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=90
                )
                if completed.returncode != 0:
                    warnings.append(f"第 {index + 1} 页 OCR 失败：{completed.stderr.strip() or completed.returncode}")
                    continue
                text = completed.stdout.strip()
                if text:
                    page_texts.append(f"\n--- OCR Page {index + 1} ---\n{text}")
            except subprocess.TimeoutExpired:
                warnings.append(f"第 {index + 1} 页 OCR 超时。")
            except Exception as exc:
                warnings.append(f"第 {index + 1} 页 OCR 处理失败：{exc}")
            finally:
                if image_path:
                    try:
                        os.unlink(image_path)
                    except OSError:
                        pass
    finally:
        try:
            os.unlink(pdf_path)
        except OSError:
            pass

    return "\n".join(page_texts), warnings


def should_try_ocr(candidate):
    text = candidate["text"] or ""
    stripped = text.strip()
    if len(stripped) < 100:
        return True
    if candidate["score"] < 500:
        return True
    if business_keyword_hits(stripped) < 2 and len(stripped) < 8000:
        return True
    return False


def extract_pdf_text(pdf_bytes, force_ocr=False):
    candidates = []

    for engine_name, extractor in [
        ("pdfplumber", extract_text_with_pdfplumber),
        ("PyPDF2", extract_text_with_pypdf2),
        ("pdftotext", extract_text_with_pdftotext)
    ]:
        text, extractor_warnings = extractor(pdf_bytes)
        candidates.append({
            "engine": engine_name,
            "text": text,
            "warnings": extractor_warnings,
            "score": text_quality_score(text)
        })

    best = max(candidates, key=lambda item: item["score"])
    warnings = []
    for candidate in candidates:
        warnings.extend(candidate["warnings"])

    if force_ocr or should_try_ocr(best):
        ocr_text, ocr_warnings = extract_text_with_ocr(pdf_bytes)
        ocr_candidate = {
            "engine": "OCR(tesseract)",
            "text": ocr_text,
            "warnings": ocr_warnings,
            "score": text_quality_score(ocr_text)
        }
        candidates.append(ocr_candidate)
        warnings.extend(ocr_warnings)
        best = max(candidates, key=lambda item: item["score"])
        if force_ocr and ocr_text.strip():
            warnings.append("已将 OCR 结果纳入候选文本，并按规则关键词和可读性评分选择最终文本。")

    combined_candidate = build_combined_text_candidate(candidates)
    if combined_candidate:
        candidates.append(combined_candidate)

    best = max(candidates, key=lambda item: item["score"])

    scores = ", ".join(f"{item['engine']}={item['score']:.1f}" for item in candidates)
    if len(best["text"].strip()) < 30:
        warnings.append("PDF 中可复制文字较少，可能是扫描版或图纸文字未嵌入；需要 OCR 才能完整识别图片文字。")
    if best["score"] < 60 and len(best["text"].strip()) >= 30:
        warnings.append("PDF 文字提取质量偏低，可能存在乱码或嵌入字体映射问题；请结合文字预览人工确认。")
    warnings.append(f"文字提取引擎评分：{scores}；已选用 {best['engine']}。")
    return best["text"], best["engine"], warnings


def get_required_documents(rules_data, selected_marks, contract_date):
    required = []
    conditional = []
    applied_rules = []
    unsupported = []
    applied_rule_ids = set()

    by_id = {rule["id"]: rule for rule in rules_data["rules"]}

    def apply_rule(rule):
        applied_rules.append(rule)
        applied_rule_ids.add(rule["id"])
        for doc_id in rule.get("required_documents", []):
            if doc_id not in required:
                required.append(doc_id)
        for item in rule.get("conditional_documents", []):
            if item["id"] not in [doc["id"] for doc in conditional]:
                conditional.append(item)

    for mark in selected_marks:
        if mark.startswith("S_SL"):
            unsupported.append({
                "id": mark,
                "label": f"Cyber Security(S[SL{mark[-1]}])",
                "message": "当前未配置 S[SLx] 标志的提交要求；请在规则文件中补充后启用自动判断。"
            })
            continue

        rule = by_id.get(mark)
        if not rule:
            unsupported.append({
                "id": mark,
                "label": mark,
                "message": "未找到该标志的规则配置。"
            })
            continue
        if not in_effect(rule, contract_date):
            unsupported.append({
                "id": mark,
                "label": rule["label"],
                "message": "该标志没有适用于当前合同日期的规则。"
            })
            continue

        apply_rule(rule)

    mandatory_p_date = date(2024, 7, 1)
    if contract_date >= mandatory_p_date and "P_SL0" not in applied_rule_ids:
        p_rule = by_id.get("P_SL0")
        if p_rule and in_effect(p_rule, contract_date):
            forced_rule = dict(p_rule)
            forced_rule["label"] = f'{p_rule["label"]}（2024-07-01及之后强制适用）'
            forced_rule["forced"] = True
            apply_rule(forced_rule)

    return required, conditional, applied_rules, unsupported


def find_documents(rules_data, text, doc_ids):
    normalized_pdf_text = normalize_text(text)
    documents = rules_data["documents"]
    results = []

    for doc_id in doc_ids:
        doc = documents[doc_id]
        aliases = doc.get("aliases", [])
        matched_alias = None
        for alias in aliases:
            if normalize_text(alias) in normalized_pdf_text:
                matched_alias = alias
                break
        results.append({
            "id": doc_id,
            "name": doc["name"],
            "matched": bool(matched_alias),
            "matched_alias": matched_alias
        })
    return results


def analyze(contract_date_value, selected_marks, pdf_bytes, filename):
    rules_data = load_rules()
    contract_date = parse_date(contract_date_value)
    selected_marks = [mark for mark in selected_marks if mark]
    s_marks = [mark for mark in selected_marks if mark.startswith("S_SL")]
    if len(s_marks) > 1:
        raise ValueError("Cyber Security(S[SL1/SL2/SL3/SL4]) 中 SL 等级只能选择一个。")
    if "P_SL0" in selected_marks and s_marks:
        raise ValueError("Cyber Security(P[SL0]) 与 Cyber Security(S[SLx]) 不能同时申请，请二选一。")
    if not pdf_bytes:
        raise ValueError("请上传图纸目录 PDF 文件。")
    ensure_pdf_file(filename, pdf_bytes)

    text, engine, warnings = extract_pdf_text(pdf_bytes)
    required, conditional, applied_rules, unsupported = get_required_documents(rules_data, selected_marks, contract_date)
    document_results = find_documents(rules_data, text, required)
    missing = [item for item in document_results if not item["matched"]]
    found = [item for item in document_results if item["matched"]]
    conditional_results = find_documents(rules_data, text, [item["id"] for item in conditional])

    return {
        "ok": len(missing) == 0,
        "filename": filename,
        "file_size": readable_size(len(pdf_bytes)),
        "contract_date": contract_date.isoformat(),
        "selected_marks": selected_marks,
        "applied_rules": [
            {"id": rule["id"], "label": rule["label"], "forced": bool(rule.get("forced"))}
            for rule in applied_rules
        ],
        "unsupported_marks": unsupported,
        "found": found,
        "missing": missing,
        "conditional": [
            {
                "id": item["id"],
                "name": rules_data["documents"][item["id"]]["name"],
                "condition": item["condition"],
                "matched": next((r["matched"] for r in conditional_results if r["id"] == item["id"]), False)
            }
            for item in conditional
        ],
        "text_length": len(text.strip()),
        "extract_engine": engine,
        "warnings": warnings,
        "preview": build_readable_preview(text, 4000)
    }


def review_asset_inventory_files(asset_file, enable_llm=False):
    asset_filename, asset_bytes = asset_file
    ensure_pdf_file(asset_filename, asset_bytes)
    asset_text, asset_engine, warnings = extract_pdf_text(asset_bytes, force_ocr=True)

    result = review_asset_inventory(asset_text)
    if enable_llm:
        result["llm_review"] = review_asset_with_local_llm(asset_text, "", "", result, force_enabled=True)
    else:
        result["llm_review"] = {
            "enabled": False,
            "status": "disabled",
            "provider": "ai",
            "model": "AI",
            "summary": "AI 辅助检验未开启。本次仅执行 OCR 与规则检验。",
            "findings": [],
            "suggestions": ["如需测试 AI 复核，请在资产清单检验条件中开启 AI 复核缺失项。"]
        }
    result["warnings"] = warnings + result["warnings"]
    result["asset_file"] = {
        "filename": asset_filename,
        "file_size": readable_size(len(asset_bytes)),
        "extract_engine": asset_engine,
        "text_length": len(asset_text.strip())
    }
    result["preview"] = build_readable_preview(asset_text, 12000)
    return result


def review_topology_files(asset_file, topology_file):
    asset_filename, asset_bytes = asset_file
    topology_filename, topology_bytes = topology_file
    ensure_pdf_file(asset_filename, asset_bytes)
    ensure_pdf_file(topology_filename, topology_bytes)

    asset_text, asset_engine, asset_warnings = extract_pdf_text(asset_bytes, force_ocr=True)
    topology_text, topology_engine, topology_warnings = extract_pdf_text(topology_bytes, force_ocr=True)
    result = review_topology_consistency(asset_text, topology_text)
    result["warnings"] = [f"资产清单：{item}" for item in asset_warnings] + [f"网络拓扑图：{item}" for item in topology_warnings] + result["warnings"]
    result["asset_file"] = {
        "filename": asset_filename,
        "file_size": readable_size(len(asset_bytes)),
        "extract_engine": asset_engine,
        "text_length": len(asset_text.strip())
    }
    result["topology_file"] = {
        "filename": topology_filename,
        "file_size": readable_size(len(topology_bytes)),
        "extract_engine": topology_engine,
        "text_length": len(topology_text.strip())
    }
    result["asset_preview"] = build_readable_preview(asset_text, 6000)
    result["topology_preview"] = build_readable_preview(topology_text, 6000)
    return result


def test_local_llm(request_data):
    config = load_llm_config()
    endpoint = (request_data.get("endpoint") or config.get("endpoint") or "http://127.0.0.1:11434/api/chat").strip()
    model = (request_data.get("model") or config.get("model") or "qwen2.5:3b").strip()
    prompt = (request_data.get("prompt") or "").strip()
    system_prompt = (request_data.get("system_prompt") or "你是一个本地可用性测试助手，请用中文简洁回答。").strip()
    temperature = float(request_data.get("temperature", 0.2))
    num_predict = int(request_data.get("num_predict", config.get("num_predict", 256)))
    num_ctx = int(request_data.get("num_ctx", config.get("num_ctx", 2048)))

    if not prompt:
        raise ValueError("请输入测试提示词。")
    if not model:
        raise ValueError("请输入 Ollama 模型名称。")

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt}
        ],
        "stream": False,
        "options": {
            "temperature": temperature,
            "num_ctx": num_ctx,
            "num_predict": num_predict
        }
    }
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    started = datetime.now()
    try:
        with urllib.request.urlopen(request, timeout=int(request_data.get("timeout_seconds", 180))) as response:
            response_data = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
        return {
            "ok": False,
            "status": "unavailable",
            "model": model,
            "endpoint": endpoint,
            "elapsed_ms": int((datetime.now() - started).total_seconds() * 1000),
            "error": f"本地模型暂不可用：{exc}"
        }

    content = response_data.get("message", {}).get("content", "")
    return {
        "ok": True,
        "status": "completed",
        "model": model,
        "endpoint": endpoint,
        "elapsed_ms": int((datetime.now() - started).total_seconds() * 1000),
        "content": content,
        "raw": response_data
    }


def json_response(handler, payload, status=HTTPStatus.OK):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def page():
    return r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>船舶网络安全图纸审查</title>
  <style>
    :root {
      --bg: #f6f7f9;
      --panel: #ffffff;
      --text: #18202a;
      --muted: #657080;
      --line: #dfe4ea;
      --accent: #176b87;
      --accent-dark: #10536a;
      --good: #0f7b45;
      --bad: #b42318;
      --warn: #a15c00;
      --soft-good: #e8f6ee;
      --soft-bad: #fff0ee;
      --soft-warn: #fff6e5;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      color: var(--text);
      background: var(--bg);
    }
    .app-shell {
      min-height: 100vh;
      display: grid;
      grid-template-columns: 260px minmax(0, 1fr);
    }
    .sidebar {
      background: #0f2f3c;
      color: #fff;
      padding: 22px 16px;
      position: sticky;
      top: 0;
      height: 100vh;
    }
    .brand {
      padding: 4px 8px 18px;
      border-bottom: 1px solid rgba(255,255,255,.16);
      margin-bottom: 18px;
    }
    .brand strong {
      display: block;
      font-size: 18px;
      line-height: 1.35;
    }
    .brand span {
      display: block;
      color: #c8d7dd;
      margin-top: 6px;
      font-size: 13px;
    }
    .nav {
      display: grid;
      gap: 8px;
    }
    .nav-button {
      width: 100%;
      text-align: left;
      border: 1px solid transparent;
      border-radius: 8px;
      padding: 12px;
      background: transparent;
      color: #dce8ed;
      font: inherit;
      font-weight: 750;
      cursor: pointer;
    }
    .nav-button:hover {
      background: rgba(255,255,255,.08);
    }
    .nav-button.active {
      background: #ffffff;
      color: #0f2f3c;
    }
    .content {
      min-width: 0;
    }
    .page-header {
      background: #ffffff;
      border-bottom: 1px solid var(--line);
      padding: 24px 32px;
    }
    .page-header h1 {
      margin: 0;
      font-size: 26px;
      letter-spacing: 0;
    }
    .page-header p {
      margin: 8px 0 0;
      color: var(--muted);
      max-width: 900px;
      line-height: 1.6;
    }
    .stage-monitor {
      max-width: 1280px;
      margin: 0 auto;
      padding: 18px 24px 0;
    }
    .stage-panel {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 16px;
    }
    .stage-panel h2 {
      margin-bottom: 12px;
    }
    .stage-list {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 12px;
    }
    .asset-step-monitor {
      margin-bottom: 16px;
    }
    .asset-step-monitor .stage-list {
      grid-template-columns: 1fr;
    }
    .stage-item {
      display: grid;
      grid-template-columns: 30px minmax(0, 1fr) auto;
      gap: 10px;
      align-items: center;
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 12px;
      background: #fbfcfd;
    }
    .stage-icon {
      width: 28px;
      height: 28px;
      border-radius: 50%;
      border: 2px solid #b8c2cc;
      display: grid;
      place-items: center;
      color: transparent;
      font-size: 16px;
      font-weight: 850;
      line-height: 1;
    }
    .stage-item.running .stage-icon {
      border-color: var(--accent);
      border-top-color: transparent;
      animation: spin .85s linear infinite;
    }
    .stage-item.done .stage-icon {
      border-color: var(--good);
      background: var(--good);
      color: #fff;
    }
    .stage-name {
      display: block;
      font-weight: 750;
      overflow-wrap: anywhere;
    }
    .stage-state {
      display: block;
      color: var(--muted);
      font-size: 13px;
      margin-top: 3px;
    }
    .stage-result {
      justify-self: end;
      border-radius: 999px;
      padding: 6px 12px;
      font-size: 13px;
      font-weight: 800;
      background: #eef2f5;
      color: var(--muted);
      white-space: nowrap;
    }
    .stage-result.good { background: var(--soft-good); color: var(--good); }
    .stage-result.bad { background: var(--soft-bad); color: var(--bad); }
    .stage-result.warn { background: var(--soft-warn); color: var(--warn); }
    .stage-item.running .stage-state { color: var(--accent); }
    .stage-item.done .stage-state { color: var(--good); }
    @keyframes spin {
      to { transform: rotate(360deg); }
    }
    .view {
      display: none;
      padding: 24px;
      max-width: 1280px;
      margin: 0 auto;
    }
    .view.active {
      display: block;
    }
    .catalog-grid {
      display: grid;
      grid-template-columns: minmax(320px, 420px) minmax(0, 1fr);
      gap: 20px;
    }
    .panel, form {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
    }
    form {
      padding: 20px;
      position: sticky;
      top: 16px;
      align-self: start;
      box-shadow: 0 12px 32px rgba(24, 32, 42, .06);
    }
    h2 {
      font-size: 18px;
      margin: 0 0 16px;
    }
    form h2 {
      margin-bottom: 18px;
      padding-bottom: 12px;
      border-bottom: 1px solid var(--line);
    }
    .field {
      display: grid;
      gap: 8px;
      color: var(--text);
      font-weight: 650;
      margin-bottom: 20px;
    }
    .field-title {
      display: block;
      font-size: 14px;
      color: #2f3947;
      font-weight: 800;
    }
    input[type="date"], input[type="file"], input[type="text"], input[type="number"], select, textarea {
      width: 100%;
      border: 1px solid var(--line);
      border-radius: 6px;
      padding: 11px 12px;
      font: inherit;
      background: #fff;
    }
    input[type="date"]:focus, input[type="file"]:focus, input[type="text"]:focus, input[type="number"]:focus, select:focus, textarea:focus {
      outline: 3px solid rgba(23, 107, 135, .14);
      border-color: var(--accent);
    }
    input[type="file"] {
      background: #f8fafc;
      border-style: dashed;
      padding: 14px;
    }
    textarea {
      min-height: 130px;
      resize: vertical;
      line-height: 1.55;
    }
    .date-picker {
      display: grid;
      grid-template-columns: 1.15fr .9fr .9fr;
      gap: 10px;
      padding: 12px;
      border: 1px solid #edf1f4;
      border-radius: 8px;
      background: #f8fafc;
    }
    .date-picker select {
      min-height: 44px;
      font-weight: 700;
      color: var(--text);
    }
    .inline-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 12px;
    }
    .llm-output {
      min-height: 220px;
      white-space: pre-wrap;
      word-break: break-word;
      line-height: 1.65;
      font-size: 15px;
    }
    .llm-output.empty {
      display: grid;
      place-items: center;
    }
    .choice-block {
      display: grid;
      gap: 10px;
      padding: 12px;
      border: 1px solid #edf1f4;
      border-radius: 8px;
      background: #f8fafc;
    }
    .choice-block + .choice-block {
      margin-top: 12px;
    }
    .choice-title {
      color: var(--muted);
      font-size: 13px;
      font-weight: 850;
    }
    .marks {
      display: grid;
      gap: 10px;
    }
    .marks.two {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
    .marks.ps-grid {
      grid-template-columns: 1fr;
    }
    .mark {
      display: grid;
      grid-template-columns: 22px 1fr;
      gap: 10px;
      align-items: center;
      padding: 12px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      cursor: pointer;
      min-height: 48px;
      transition: border-color .15s ease, background .15s ease, box-shadow .15s ease;
    }
    .mark:hover {
      border-color: #a9bdc8;
      box-shadow: 0 6px 18px rgba(24, 32, 42, .05);
    }
    .mark:has(input:checked) {
      border-color: var(--accent);
      background: #eef7fa;
      box-shadow: inset 0 0 0 1px rgba(23, 107, 135, .2);
    }
    .mark input {
      width: 17px;
      height: 17px;
      accent-color: var(--accent);
    }
    .mark span {
      font-weight: 650;
      line-height: 1.35;
      min-width: 0;
      overflow-wrap: anywhere;
      word-break: break-word;
    }
    .switch-field {
      display: grid;
      grid-template-columns: 22px 1fr;
      gap: 10px;
      align-items: start;
      padding: 12px;
      margin: 0 0 18px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fbfcfd;
      cursor: pointer;
    }
    .switch-field input {
      margin-top: 3px;
    }
    .switch-field strong {
      display: block;
      font-size: 14px;
      color: var(--text);
    }
    .switch-field small {
      display: block;
      margin-top: 4px;
      color: var(--muted);
      line-height: 1.45;
    }
    form button {
      width: 100%;
      border: 0;
      border-radius: 6px;
      padding: 13px 16px;
      background: var(--accent);
      color: #fff;
      font: inherit;
      font-weight: 750;
      cursor: pointer;
      box-shadow: 0 10px 22px rgba(23, 107, 135, .18);
    }
    form button:hover { background: var(--accent-dark); }
    form button:disabled { opacity: .65; cursor: not-allowed; }
    .result {
      min-height: 520px;
      padding: 20px;
    }
    .module-grid {
      display: grid;
      grid-template-columns: minmax(320px, 420px) minmax(0, 1fr);
      gap: 20px;
    }
    .placeholder {
      padding: 20px;
      min-height: 260px;
    }
    .placeholder h2 {
      margin-bottom: 10px;
    }
    .placeholder p {
      color: var(--muted);
      line-height: 1.7;
      margin: 0 0 14px;
    }
    .module-list {
      margin-top: 12px;
    }
    .empty {
      height: 460px;
      display: grid;
      place-items: center;
      color: var(--muted);
      text-align: center;
      line-height: 1.7;
    }
    .status {
      border-radius: 8px;
      padding: 16px;
      margin-bottom: 16px;
      border: 1px solid var(--line);
    }
    .status.good { background: var(--soft-good); border-color: #b8dfc8; color: var(--good); }
    .status.bad { background: var(--soft-bad); border-color: #ffc8c0; color: var(--bad); }
    .status.warn { background: var(--soft-warn); border-color: #ffd894; color: var(--warn); }
    .status strong {
      display: block;
      font-size: 18px;
      margin-bottom: 6px;
    }
    .meta {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 10px;
      margin-bottom: 16px;
    }
    .meta div {
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 11px;
      background: #fbfcfd;
      min-width: 0;
    }
    .meta small {
      display: block;
      color: var(--muted);
      margin-bottom: 4px;
    }
    .meta span {
      overflow-wrap: anywhere;
      font-weight: 650;
    }
    .columns {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 16px;
    }
    .box {
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 14px;
      background: #fff;
      margin-bottom: 16px;
    }
    .box h3 {
      margin: 0 0 10px;
      font-size: 16px;
    }
    .process-grid {
      display: grid;
      gap: 14px;
      margin-bottom: 16px;
    }
    .process-card {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      padding: 14px;
    }
    .process-head {
      display: flex;
      justify-content: space-between;
      gap: 12px;
      align-items: start;
      margin-bottom: 10px;
    }
    .process-head h3 {
      margin: 0 0 4px;
      font-size: 16px;
    }
    .process-head p {
      margin: 0;
      color: var(--muted);
      line-height: 1.45;
    }
    .process-badge {
      border-radius: 999px;
      padding: 4px 10px;
      font-size: 13px;
      font-weight: 750;
      white-space: nowrap;
    }
    .process-badge.good { background: var(--soft-good); color: var(--good); }
    .process-badge.bad { background: var(--soft-bad); color: var(--bad); }
    .process-badge.warn { background: var(--soft-warn); color: var(--warn); }
    .issue-block {
      border-top: 1px solid var(--line);
      padding-top: 10px;
      margin-top: 10px;
    }
    .issue-block h4 {
      margin: 0 0 8px;
      font-size: 14px;
    }
    ul {
      margin: 0;
      padding: 0;
      list-style: none;
      display: grid;
      gap: 8px;
    }
    li {
      display: grid;
      gap: 4px;
      padding: 10px;
      border-radius: 6px;
      background: #f7f9fb;
      border: 1px solid #edf1f4;
    }
    li.ok { border-color: #b8dfc8; background: #f2fbf5; }
    li.missing { border-color: #ffc8c0; background: #fff7f5; }
    li.conditional { border-color: #ffd894; background: #fffaf0; }
    li small { color: var(--muted); line-height: 1.45; }
    pre {
      white-space: pre-wrap;
      word-break: break-word;
      max-height: 280px;
      overflow: auto;
      background: #111820;
      color: #dce6ed;
      padding: 14px;
      border-radius: 8px;
      font-size: 13px;
      line-height: 1.5;
    }
    .error {
      color: var(--bad);
      background: var(--soft-bad);
      border: 1px solid #ffc8c0;
      padding: 12px;
      border-radius: 8px;
      margin-top: 14px;
      display: none;
    }
    @media (max-width: 860px) {
      .app-shell, .catalog-grid, .module-grid, .columns, .meta, .stage-list {
        grid-template-columns: 1fr;
      }
      .sidebar {
        position: static;
        height: auto;
      }
      .nav {
        grid-template-columns: 1fr;
      }
      .marks.two, .marks.ps-grid {
        grid-template-columns: 1fr;
      }
      .date-picker {
        grid-template-columns: 1fr;
      }
      form { position: static; }
      .page-header, .view, .stage-monitor { padding-left: 16px; padding-right: 16px; }
    }
  </style>
</head>
<body>
  <div class="app-shell">
    <aside class="sidebar" aria-label="模块导航">
      <div class="brand">
        <strong>船舶网络安全图纸审查</strong>
        <span>Cyber Security Plan Approval</span>
      </div>
      <nav class="nav">
        <button class="nav-button active" type="button" data-view="catalog">图纸目录检查</button>
        <button class="nav-button" type="button" data-view="asset">资产清单检验</button>
        <button class="nav-button" type="button" data-view="llm">本地模型测试</button>
        <button class="nav-button" type="button" data-view="topology">网络拓扑图检验</button>
      </nav>
    </aside>
    <main class="content">
      <header class="page-header">
        <h1 id="pageTitle">图纸目录检查</h1>
        <p id="pageSubtitle">上传图纸目录 PDF，系统按合同日期和申请的 Cyber Security 附加标志检查应提交文件是否齐全。</p>
      </header>
      <section class="stage-monitor" aria-label="检验阶段监测">
        <div class="stage-panel">
          <h2>检验阶段监测</h2>
          <div class="stage-list">
            <div class="stage-item" data-stage="catalog">
              <span class="stage-icon" aria-hidden="true"></span>
              <span>
                <span class="stage-name">图纸目录检查</span>
                <span class="stage-state">尚未检验</span>
              </span>
            </div>
            <div class="stage-item" data-stage="asset">
              <span class="stage-icon" aria-hidden="true"></span>
              <span>
                <span class="stage-name">资产清单检验</span>
                <span class="stage-state">尚未检验</span>
              </span>
            </div>
            <div class="stage-item" data-stage="topology">
              <span class="stage-icon" aria-hidden="true"></span>
              <span>
                <span class="stage-name">网络拓扑图检验</span>
                <span class="stage-state">尚未检验</span>
              </span>
            </div>
            <div class="stage-item" data-stage="llm">
              <span class="stage-icon" aria-hidden="true"></span>
              <span>
                <span class="stage-name">本地模型测试</span>
                <span class="stage-state">尚未测试</span>
              </span>
            </div>
          </div>
        </div>
      </section>

      <div class="view active" id="catalogView">
        <div class="catalog-grid">
          <form id="reviewForm">
      <h2>检查条件</h2>
      <label class="field">
        <span class="field-title">建造合同签订日期</span>
        <input id="contractDateValue" name="contract_date" type="hidden" />
        <div class="date-picker" aria-label="建造合同签订日期">
          <select id="contractYear" aria-label="年份"></select>
          <select id="contractMonth" aria-label="月份"></select>
          <select id="contractDay" aria-label="日期"></select>
        </div>
      </label>
      <div class="field">
        <span class="field-title">申请的附加标志</span>
        <div class="choice-block">
          <span class="choice-title">M / B 标志</span>
          <div class="marks two" aria-label="M 与 B 附加标志">
            <label class="mark">
              <input type="checkbox" name="marks" value="M" />
              <span>Cyber Security(M)</span>
            </label>
            <label class="mark">
              <input type="checkbox" name="marks" value="B" />
              <span>Cyber Security(B)</span>
            </label>
          </div>
        </div>
        <div class="choice-block">
          <span class="choice-title">Cyber Security(P/S)</span>
          <div class="marks ps-grid" aria-label="P 与 S 附加标志">
            <label class="mark">
              <input type="radio" name="p_or_s_mark" value="" checked />
              <span>不申请 P/S</span>
            </label>
            <label class="mark">
              <input type="radio" name="p_or_s_mark" value="P_SL0" />
              <span>Cyber Security(P[SL0])</span>
            </label>
            <label class="mark">
              <input type="radio" name="p_or_s_mark" value="S_SL1" />
              <span>Cyber Security(S[SL1])</span>
            </label>
            <label class="mark">
              <input type="radio" name="p_or_s_mark" value="S_SL2" />
              <span>Cyber Security(S[SL2])</span>
            </label>
            <label class="mark">
              <input type="radio" name="p_or_s_mark" value="S_SL3" />
              <span>Cyber Security(S[SL3])</span>
            </label>
            <label class="mark">
              <input type="radio" name="p_or_s_mark" value="S_SL4" />
              <span>Cyber Security(S[SL4])</span>
            </label>
          </div>
        </div>
      </div>
      <label class="field">
        <span class="field-title">图纸目录 PDF</span>
        <input name="pdf" type="file" accept="application/pdf,.pdf" required />
      </label>
      <button id="submitButton" type="submit">开始检查</button>
      <div id="error" class="error"></div>
          </form>

          <section class="panel result" id="result">
            <div class="empty">等待上传图纸目录。<br />检查结果会显示缺少的图纸、已识别的图纸和需人工确认的条件项。</div>
          </section>
        </div>
      </div>

      <div class="view" id="assetView">
        <div class="module-grid">
          <form id="assetForm">
            <h2>资产清单检验条件</h2>
            <label class="field">
              资产清单 PDF
              <input name="asset_pdf" type="file" accept="application/pdf,.pdf" required />
            </label>
            <label class="switch-field">
              <input name="enable_llm" type="checkbox" value="1" />
              <span>
                <strong>启用 AI 复核缺失项</strong>
                <small>当规则检出系统范围或清单字段问题时触发；可能需要几十秒。</small>
              </span>
            </label>
            <button id="assetSubmitButton" type="submit">开始检验</button>
            <div id="assetError" class="error"></div>
          </form>
          <section class="panel result" id="assetResult">
            <div class="asset-step-monitor" aria-label="资产清单检验流程监测">
              <h2>资产清单检验流程</h2>
              <div class="stage-list">
                <div class="stage-item asset-step-item" data-asset-step="system_scope">
                  <span class="stage-icon" aria-hidden="true"></span>
                  <span>
                    <span class="stage-name">1. 核查船舶系统范围是否包括完整</span>
                    <span class="stage-state">尚未检验</span>
                  </span>
                </div>
                <div class="stage-item asset-step-item" data-asset-step="fields">
                  <span class="stage-icon" aria-hidden="true"></span>
                  <span>
                    <span class="stage-name">2. 清单项目应完整无遗漏</span>
                    <span class="stage-state">尚未检验</span>
                  </span>
                </div>
              </div>
            </div>
            <div class="empty">等待上传资产清单。<br />检验结果会显示系统范围和清单项目完整性。</div>
          </section>
        </div>
      </div>

      <div class="view" id="llmView">
        <div class="module-grid">
          <form id="llmForm">
            <h2>Ollama 调用测试</h2>
            <label class="field">
              模型名称
              <input name="model" type="text" value="qwen2.5:3b" autocomplete="off" />
            </label>
            <label class="field">
              API 地址
              <input name="endpoint" type="text" value="http://127.0.0.1:11434/api/chat" autocomplete="off" />
            </label>
            <label class="field">
              系统提示词
              <textarea name="system_prompt">你是一个本地可用性测试助手，请用中文简洁回答。</textarea>
            </label>
            <label class="field">
              测试提示词
              <textarea name="prompt" required>请用三句话说明你当前是否可用，并给出一个简短的中文测试回复。</textarea>
            </label>
            <div class="inline-grid">
              <label class="field">
                温度
                <input name="temperature" type="number" min="0" max="2" step="0.1" value="0.2" />
              </label>
              <label class="field">
                最大输出
                <input name="num_predict" type="number" min="16" max="4096" step="16" value="256" />
              </label>
            </div>
            <button id="llmSubmitButton" type="submit">发送测试</button>
            <div id="llmError" class="error"></div>
          </form>
          <section class="panel result" id="llmResult">
            <div class="empty">等待发送测试提示词。<br />这里会显示模型回复、调用耗时和原始返回。</div>
          </section>
        </div>
      </div>

      <div class="view" id="topologyView">
        <div class="module-grid">
          <form id="topologyForm">
            <h2>网络拓扑图文件</h2>
            <label class="field">
              资产清单 PDF
              <input name="asset_pdf" type="file" accept="application/pdf,.pdf" required />
            </label>
            <label class="field">
              网络拓扑图 PDF
              <input name="topology_pdf" type="file" accept="application/pdf,.pdf" required />
            </label>
            <button id="topologySubmitButton" type="submit">开始检验</button>
            <div id="topologyError" class="error"></div>
          </form>
          <section class="panel result" id="topologyResult">
            <div class="empty">等待上传资产清单和网络拓扑图。<br />系统会核查资产清单 C 列系统是否均在拓扑图中体现。</div>
          </section>
        </div>
      </div>
    </main>
  </div>
  <script>
    const form = document.querySelector("#reviewForm");
    const button = document.querySelector("#submitButton");
    const result = document.querySelector("#result");
    const errorBox = document.querySelector("#error");
    const pdfInput = document.querySelector('input[name="pdf"]');
    const contractDateValue = document.querySelector("#contractDateValue");
    const contractYear = document.querySelector("#contractYear");
    const contractMonth = document.querySelector("#contractMonth");
    const contractDay = document.querySelector("#contractDay");
    const assetForm = document.querySelector("#assetForm");
    const assetButton = document.querySelector("#assetSubmitButton");
    const assetResult = document.querySelector("#assetResult");
    const assetErrorBox = document.querySelector("#assetError");
    const assetPdfInput = document.querySelector('input[name="asset_pdf"]');
    const topologyForm = document.querySelector("#topologyForm");
    const topologyButton = document.querySelector("#topologySubmitButton");
    const topologyResult = document.querySelector("#topologyResult");
    const topologyErrorBox = document.querySelector("#topologyError");
    const topologyAssetPdfInput = topologyForm.querySelector('input[name="asset_pdf"]');
    const topologyPdfInput = topologyForm.querySelector('input[name="topology_pdf"]');
    const llmForm = document.querySelector("#llmForm");
    const llmButton = document.querySelector("#llmSubmitButton");
    const llmResult = document.querySelector("#llmResult");
    const llmErrorBox = document.querySelector("#llmError");
    const stageItems = document.querySelectorAll(".stage-item");
    const pageTitle = document.querySelector("#pageTitle");
    const pageSubtitle = document.querySelector("#pageSubtitle");
    const navButtons = document.querySelectorAll(".nav-button");
    const views = {
      catalog: document.querySelector("#catalogView"),
      asset: document.querySelector("#assetView"),
      llm: document.querySelector("#llmView"),
      topology: document.querySelector("#topologyView")
    };
    const viewMeta = {
      catalog: {
        title: "图纸目录检查",
        subtitle: "上传图纸目录 PDF，系统按合同日期和申请的 Cyber Security 附加标志检查应提交文件是否齐全。"
      },
      asset: {
        title: "资产清单检验",
        subtitle: "检验船舶资产清单内容，并输出缺失项、异常项和需人工确认项。"
      },
      llm: {
        title: "本地模型测试",
        subtitle: "直接调用本机 Ollama API，测试 qwen 3B 模型是否可用、响应速度和输出质量。"
      },
      topology: {
        title: "网络拓扑图检验",
        subtitle: "检验网络拓扑图中的分区、边界、连接关系和设备标识。"
      }
    };

    function showView(viewName) {
      for (const [name, view] of Object.entries(views)) {
        view.classList.toggle("active", name === viewName);
      }
      for (const navButton of navButtons) {
        navButton.classList.toggle("active", navButton.dataset.view === viewName);
      }
      pageTitle.textContent = viewMeta[viewName].title;
      pageSubtitle.textContent = viewMeta[viewName].subtitle;
    }

    for (const navButton of navButtons) {
      navButton.addEventListener("click", () => showView(navButton.dataset.view));
    }

    function pad2(value) {
      return String(value).padStart(2, "0");
    }

    function appendOption(select, value, label) {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = label;
      select.appendChild(option);
    }

    function daysInMonth(year, month) {
      if (!year || !month) return 31;
      return new Date(Number(year), Number(month), 0).getDate();
    }

    function syncContractDate() {
      const year = contractYear.value;
      const month = contractMonth.value;
      const day = contractDay.value;
      contractDateValue.value = year && month && day ? `${year}-${pad2(month)}-${pad2(day)}` : "";
      return contractDateValue.value;
    }

    function refreshContractDays() {
      const previousDay = contractDay.value;
      const maxDay = daysInMonth(contractYear.value, contractMonth.value);
      contractDay.innerHTML = "";
      appendOption(contractDay, "", "日");
      for (let day = 1; day <= maxDay; day += 1) appendOption(contractDay, String(day), `${day}日`);
      if (previousDay && Number(previousDay) <= maxDay) contractDay.value = previousDay;
      syncContractDate();
    }

    function initContractDatePicker() {
      const currentYear = new Date().getFullYear();
      appendOption(contractYear, "", "年");
      for (let year = currentYear + 8; year >= 1990; year -= 1) appendOption(contractYear, String(year), `${year}年`);
      appendOption(contractMonth, "", "月");
      for (let month = 1; month <= 12; month += 1) appendOption(contractMonth, String(month), `${month}月`);
      refreshContractDays();
      contractYear.addEventListener("change", refreshContractDays);
      contractMonth.addEventListener("change", refreshContractDays);
      contractDay.addEventListener("change", syncContractDate);
    }

    function setStageStatus(stageName, status) {
      const stageItem = [...stageItems].find(item => item.dataset.stage === stageName);
      if (!stageItem) return;
      const stateLabel = stageItem.querySelector(".stage-state");
      const icon = stageItem.querySelector(".stage-icon");
      stageItem.classList.remove("running", "done");
      icon.textContent = "";

      if (status === "running") {
        stageItem.classList.add("running");
        stateLabel.textContent = "检验中";
        return;
      }
      if (status === "done") {
        stageItem.classList.add("done");
        icon.textContent = "✓";
        stateLabel.textContent = "检验完成";
        return;
      }
      stateLabel.textContent = "尚未检验";
    }

    function setStatusOnElement(item, status) {
      if (!item) return;
      const stateLabel = item.querySelector(".stage-state");
      const icon = item.querySelector(".stage-icon");
      const resultLabel = item.querySelector(".stage-result");
      item.classList.remove("running", "done");
      icon.textContent = "";
      if (resultLabel) {
        resultLabel.className = "stage-result";
        resultLabel.textContent = "待检验";
      }

      if (status === "running") {
        item.classList.add("running");
        stateLabel.textContent = "检验中";
        if (resultLabel) resultLabel.textContent = "检验中";
        return;
      }
      if (status === "done") {
        item.classList.add("done");
        icon.textContent = "✓";
        stateLabel.textContent = "检验完成";
        return;
      }
      stateLabel.textContent = "尚未检验";
    }

    function setAssetStepFinalResult(stepName, issueCount) {
      const item = [...document.querySelectorAll(".asset-step-item")].find(step => step.dataset.assetStep === stepName);
      if (!item) return;
      const resultLabel = item.querySelector(".stage-result");
      if (!resultLabel) return;
      resultLabel.className = `stage-result ${issueCount === 0 ? "good" : "bad"}`;
      resultLabel.textContent = issueCount === 0 ? "最终通过" : `最终 ${issueCount} 项问题`;
    }

    function setAssetStepStatus(stepName, status) {
      const item = [...document.querySelectorAll(".asset-step-item")].find(step => step.dataset.assetStep === stepName);
      setStatusOnElement(item, status);
    }

    function resetAssetSteps() {
      for (const item of document.querySelectorAll(".asset-step-item")) setStatusOnElement(item, "pending");
    }

    function setAllAssetSteps(status) {
      for (const item of document.querySelectorAll(".asset-step-item")) setStatusOnElement(item, status);
    }

    function assetStepMonitorHtml() {
      return `
        <div class="asset-step-monitor" aria-label="资产清单检验流程监测">
          <h2>资产清单检验流程</h2>
          <div class="stage-list">
            <div class="stage-item asset-step-item" data-asset-step="system_scope">
              <span class="stage-icon" aria-hidden="true"></span>
              <span>
                <span class="stage-name">1. 核查船舶系统范围是否包括完整</span>
                <span class="stage-state">尚未检验</span>
              </span>
              <span class="stage-result">待检验</span>
            </div>
            <div class="stage-item asset-step-item" data-asset-step="fields">
              <span class="stage-icon" aria-hidden="true"></span>
              <span>
                <span class="stage-name">2. 清单项目应完整无遗漏</span>
                <span class="stage-state">尚未检验</span>
              </span>
              <span class="stage-result">待检验</span>
            </div>
          </div>
        </div>
      `;
    }

    function renderAssetPlaceholder(message) {
      assetResult.innerHTML = `${assetStepMonitorHtml()}<div class="empty">${message}</div>`;
    }

    function showError(message) {
      errorBox.textContent = message;
      errorBox.style.display = "block";
    }

    function clearError() {
      errorBox.textContent = "";
      errorBox.style.display = "none";
    }

    function showAssetError(message) {
      assetErrorBox.textContent = message;
      assetErrorBox.style.display = "block";
    }

    function clearAssetError() {
      assetErrorBox.textContent = "";
      assetErrorBox.style.display = "none";
    }

    function showTopologyError(message) {
      topologyErrorBox.textContent = message;
      topologyErrorBox.style.display = "block";
    }

    function clearTopologyError() {
      topologyErrorBox.textContent = "";
      topologyErrorBox.style.display = "none";
    }

    function showLlmError(message) {
      llmErrorBox.textContent = message;
      llmErrorBox.style.display = "block";
    }

    function clearLlmError() {
      llmErrorBox.textContent = "";
      llmErrorBox.style.display = "none";
    }

    function isPdfFile(file) {
      if (!file) return false;
      const hasPdfName = file.name.toLowerCase().endsWith(".pdf");
      const hasPdfType = !file.type || file.type === "application/pdf";
      return hasPdfName && hasPdfType;
    }

    function escapeHtml(value) {
      return String(value ?? "")
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#039;");
    }

    function list(items, className, emptyText, detail) {
      if (!items.length) return `<p>${emptyText}</p>`;
      return `<ul>${items.map(item => `
        <li class="${className}">
          <strong>${escapeHtml(item.name || item.label)}</strong>
          ${detail ? `<small>${escapeHtml(detail(item))}</small>` : ""}
        </li>
      `).join("")}</ul>`;
    }

    function reviewList(summary, className) {
      const items = [...summary.missing, ...summary.matched];
      if (!items.length) return `<p>暂无检验项。</p>`;
      return `<ul>${items.map(item => `
        <li class="${item.matched ? "ok" : className}">
          <strong>${escapeHtml(item.name)}</strong>
          <small>${item.matched ? `已识别：${escapeHtml(item.matched_alias)}` : "未识别"}</small>
        </li>
      `).join("")}</ul>`;
    }

    function aiFindingsByCategory(llmReview, category) {
      if (!llmReview || llmReview.status !== "completed") return [];
      return (llmReview.findings || []).filter(item => item.category === category);
    }

    function aiFindingForName(findings, name) {
      return findings.find(item => item.item === name);
    }

    function aiResolvedFinding(finding) {
      return finding && finding.decision === "alias_matched";
    }

    function aiStillIssue(finding) {
      return finding && ["confirmed_missing", "manual_review", "ocr_uncertain"].includes(finding.decision);
    }

    function finalIssueItems(ruleItems, aiFindings, nameFn, detailFn) {
      const finalItems = [];
      const usedAi = new Set();
      for (const item of ruleItems) {
        const name = nameFn(item);
        const ai = aiFindingForName(aiFindings, name);
        if (ai) usedAi.add(ai);
        if (aiResolvedFinding(ai)) continue;
        finalItems.push({
          name,
          detail: aiStillIssue(ai) ? (ai.detail || ai.recommendation || detailFn(item)) : detailFn(item),
          source: ai ? "AI复核后仍需处理" : "系统检验发现"
        });
      }
      for (const ai of aiFindings) {
        if (usedAi.has(ai) || aiResolvedFinding(ai)) continue;
        finalItems.push({
          name: ai.item || "AI 需确认项",
          detail: ai.detail || ai.recommendation || "请人工复核。",
          source: "AI复核发现"
        });
      }
      return finalItems;
    }

    function finalIssueList(items) {
      if (!items.length) return `<p>系统检验和 AI 复核未发现需处理问题。</p>`;
      return `
        <ul>${items.map(item => `
          <li class="${item.source === "系统检验发现" ? "missing" : "conditional"}">
            <strong>${escapeHtml(item.name)}</strong>
            <small>${escapeHtml(item.source)}：${escapeHtml(item.detail)}</small>
          </li>
        `).join("")}</ul>
      `;
    }

    function aiIssueList(findings) {
      if (!findings.length) return "";
      return `
        <div class="issue-block">
          <h4>AI 复核明细</h4>
          <ul>${findings.map(item => `
            <li class="${item.severity === "high" || item.severity === "medium" ? "conditional" : "ok"}">
              <strong>${escapeHtml(item.item || "需确认项")}</strong>
              <small>${escapeHtml(item.detail || item.recommendation || "请人工复核。")}</small>
            </li>
          `).join("")}</ul>
        </div>
      `;
    }

    function processBadge(ok, issueCount) {
      if (ok) return `<span class="process-badge good">通过</span>`;
      return `<span class="process-badge bad">${escapeHtml(issueCount)} 项问题</span>`;
    }

    function processMissingList(items, emptyText, detailFn) {
      if (!items.length) return `<p>${escapeHtml(emptyText)}</p>`;
      return `
        <ul>${items.map(item => `
          <li class="missing">
            <strong>${escapeHtml(item.name || item.row || "问题项")}</strong>
            <small>${escapeHtml(detailFn ? detailFn(item) : "未识别")}</small>
          </li>
        `).join("")}</ul>
      `;
    }

    function assetProcessCards(data) {
      const systemAi = aiFindingsByCategory(data.llm_review, "系统范围");
      const fieldAi = aiFindingsByCategory(data.llm_review, "清单字段");
      const systemIssues = data.system_scope.missing || [];
      const fieldIssues = data.fields.missing || [];
      const {finalSystemIssues, finalFieldIssues} = assetFinalIssues(data);

      return `
        <div class="process-grid">
          <section class="process-card">
            <div class="process-head">
              <div>
                <h3>1. 系统范围完整性</h3>
                <p>核查资产清单是否覆盖要求的船舶系统范围。</p>
              </div>
              ${processBadge(finalSystemIssues.length === 0, finalSystemIssues.length)}
            </div>
            <p>${data.system_scope.matched_count}/${data.system_scope.total} 项已识别。</p>
            <div class="issue-block">
              <h4>最终需处理问题（系统检验 + AI复核）</h4>
              ${finalIssueList(finalSystemIssues)}
            </div>
            <div class="issue-block">
              <h4>系统检验明细</h4>
              ${processMissingList(systemIssues, "系统检验未发现系统范围缺失。", item => "资产清单中未识别到该船舶功能/系统范围。")}
            </div>
            ${aiIssueList(systemAi)}
          </section>

          <section class="process-card">
            <div class="process-head">
              <div>
                <h3>2. 清单项目完整性</h3>
                <p>核查必备字段是否完整，包括项目编号、系统、设备、版本、区域、接口、协议等。</p>
              </div>
              ${processBadge(finalFieldIssues.length === 0, finalFieldIssues.length)}
            </div>
            <p>${data.fields.matched_count}/${data.fields.total} 项已识别。</p>
            <div class="issue-block">
              <h4>最终需处理问题（系统检验 + AI复核）</h4>
              ${finalIssueList(finalFieldIssues)}
            </div>
            <div class="issue-block">
              <h4>系统检验明细</h4>
              ${processMissingList(fieldIssues, "系统检验未发现清单项目缺失。", item => item.hint || "资产清单表头中未识别到该必备字段或等效字段。")}
            </div>
            ${aiIssueList(fieldAi)}
          </section>
        </div>
      `;
    }

    function nonconformityPanel(items) {
      if (!items.length) {
        return `
          <div class="box">
            <h3>具体不符合项</h3>
            <p>未发现不符合项。</p>
          </div>
        `;
      }
      return `
        <div class="box">
          <h3>具体不符合项</h3>
          <ul>${items.map(item => `
            <li class="missing">
              <strong>${escapeHtml(item.title)}</strong>
              <small>${escapeHtml(item.detail)}</small>
            </li>
          `).join("")}</ul>
        </div>
      `;
    }

    function isTechnicalWarning(item) {
      return String(item || "").includes("文字提取引擎评分");
    }

    function reviewWarnings(warnings) {
      return (warnings || []).filter(item => !isTechnicalWarning(item));
    }

    function technicalInfoPanel(warnings) {
      const items = (warnings || []).filter(isTechnicalWarning);
      if (!items.length) return "";
      return `
        <div class="box">
          <h3>识别信息</h3>
          <ul>${items.map(item => `
            <li class="conditional">
              <strong>文字提取信息</strong>
              <small>${escapeHtml(item)}</small>
            </li>
          `).join("")}</ul>
        </div>
      `;
    }

    function catalogNonconformities(data, warnings) {
      const items = [];
      for (const item of data.missing || []) {
        items.push({
          title: `缺少图纸：${item.name}`,
          detail: "图纸目录中未识别到该必需提交文件。"
        });
      }
      for (const item of data.conditional || []) {
        if (!item.matched) {
          items.push({
            title: `条件项未识别：${item.name}`,
            detail: item.condition
          });
        }
      }
      for (const item of reviewWarnings(warnings)) {
        items.push({
          title: "需人工确认",
          detail: item
        });
      }
      return items;
    }

    function assetNonconformities(data) {
      const items = [];
      for (const item of data.system_scope.missing || []) {
        items.push({
          title: `船舶系统范围缺失：${item.name}`,
          detail: "资产清单中未识别到该船舶功能/系统范围。"
        });
      }
      for (const item of data.fields.missing || []) {
        items.push({
          title: `清单项目缺失：${item.name}`,
          detail: "资产清单中未识别到该必备字段或等效字段。"
        });
      }
      for (const item of reviewWarnings(data.warnings || [])) {
        items.push({
          title: "需人工确认",
          detail: item
        });
      }
      const llmReview = data.llm_review;
      if (llmReview && llmReview.status === "completed") {
        for (const finding of llmReview.findings || []) {
          if (finding.severity === "high" || finding.severity === "medium") {
            items.push({
              title: `AI 辅助发现：${finding.item || finding.category || "需确认项"}`,
              detail: finding.detail || finding.recommendation || "请人工复核该项。"
            });
          }
        }
      }
      return items;
    }

    function llmReviewPanel(llmReview) {
      if (!llmReview) return "";
      const statusText = llmReview.status === "completed"
        ? "已完成 AI 辅助检验"
        : llmReview.status === "unavailable"
          ? "AI 辅助检验暂不可用"
          : llmReview.status === "skipped"
            ? "AI 辅助检验未触发"
            : "AI 辅助检验未启用";
      const findings = llmReview.findings || [];
      const suggestions = llmReview.suggestions || [];

      return `
        <div class="box">
          <h3>AI 辅助复核汇总</h3>
          <p>${escapeHtml(statusText)}</p>
          <p>${escapeHtml(llmReview.summary || "")}</p>
          ${findings.length ? `
            <ul>${findings.map(item => `
              <li class="${item.severity === "high" || item.severity === "medium" ? "conditional" : "ok"}">
                <strong>${escapeHtml(item.category || "辅助发现")}：${escapeHtml(item.item || "未命名项")}</strong>
                <small>${escapeHtml(item.detail || "")}${item.recommendation ? ` 建议：${escapeHtml(item.recommendation)}` : ""}</small>
              </li>
            `).join("")}</ul>
          ` : ""}
          ${suggestions.length ? `
            <ul>${suggestions.map(item => `
              <li class="conditional">
                <strong>建议</strong>
                <small>${escapeHtml(item)}</small>
              </li>
            `).join("")}</ul>
          ` : ""}
        </div>
      `;
    }

    function seriousLlmFindings(llmReview) {
      if (!llmReview || llmReview.status !== "completed") return [];
      return (llmReview.findings || []).filter(item => item.severity === "high" || item.severity === "medium");
    }

    function finalAssetIssueCount(data) {
      const {finalSystemIssues, finalFieldIssues} = assetFinalIssues(data);
      return finalSystemIssues.length + finalFieldIssues.length;
    }

    function assetFinalIssues(data) {
      const systemAi = aiFindingsByCategory(data.llm_review, "系统范围");
      const fieldAi = aiFindingsByCategory(data.llm_review, "清单字段");
      const finalSystemIssues = finalIssueItems(
        data.system_scope.missing || [],
        systemAi,
        item => item.name,
        item => ""
      );
      const finalFieldIssues = finalIssueItems(
        data.fields.missing || [],
        fieldAi,
        item => item.name,
        item => ""
      );
      return {finalSystemIssues, finalFieldIssues};
    }

    function renderLlmTest(data) {
      if (!data.ok) {
        llmResult.innerHTML = `
          <div class="status bad">
            <strong>本地模型暂不可用</strong>
            <span>${escapeHtml(data.error || "调用失败")}</span>
          </div>
          <div class="meta">
            <div><small>模型</small><span>${escapeHtml(data.model || "")}</span></div>
            <div><small>API 地址</small><span>${escapeHtml(data.endpoint || "")}</span></div>
            <div><small>耗时</small><span>${escapeHtml(data.elapsed_ms || 0)} ms</span></div>
          </div>
        `;
        return;
      }
      llmResult.innerHTML = `
        <div class="status good">
          <strong>本地模型调用成功</strong>
          <span>${escapeHtml(data.model)} 返回完成，用时 ${escapeHtml(data.elapsed_ms)} ms。</span>
        </div>
        <div class="meta">
          <div><small>模型</small><span>${escapeHtml(data.model)}</span></div>
          <div><small>API 地址</small><span>${escapeHtml(data.endpoint)}</span></div>
          <div><small>耗时</small><span>${escapeHtml(data.elapsed_ms)} ms</span></div>
        </div>
        <div class="box">
          <h3>模型回复</h3>
          <div class="llm-output">${escapeHtml(data.content || "模型没有返回文本内容。")}</div>
        </div>
        <div class="box">
          <h3>原始返回</h3>
          <pre>${escapeHtml(JSON.stringify(data.raw || {}, null, 2))}</pre>
        </div>
      `;
    }

    function render(data) {
      const statusClass = data.ok ? "good" : "bad";
      const statusText = data.ok ? "目录文件满足当前规则要求" : "目录文件缺少必需图纸";
      const statusSub = data.ok ? "可以进入下一步图纸检验。" : "请补充缺少文件后再进入下一步。";
      const unsupported = data.unsupported_marks || [];
      const warnings = [...(data.warnings || [])];
      for (const item of unsupported) warnings.push(`${item.label}：${item.message}`);
      const topWarnings = reviewWarnings(warnings);

      result.innerHTML = `
        <div class="status ${statusClass}">
          <strong>${statusText}</strong>
          <span>${statusSub}</span>
        </div>
        ${nonconformityPanel(catalogNonconformities(data, warnings))}
        ${topWarnings.length ? `<div class="status warn"><strong>提示</strong>${topWarnings.map(escapeHtml).join("<br />")}</div>` : ""}
        <div class="meta">
          <div><small>合同日期</small><span>${escapeHtml(data.contract_date)}</span></div>
          <div><small>PDF 文件</small><span>${escapeHtml(data.filename)} (${escapeHtml(data.file_size)})</span></div>
          <div><small>提取引擎</small><span>${escapeHtml(data.extract_engine)} / ${data.text_length} 字符</span></div>
        </div>
        <div class="box">
          <h3>适用规则</h3>
          ${list(data.applied_rules, "", "未应用任何已配置规则。", item => item.forced ? "合同日期触发的强制适用规则" : item.id)}
        </div>
        <div class="columns">
          <div class="box">
            <h3>缺少图纸</h3>
            ${list(data.missing, "missing", "没有缺少的必需图纸。")}
          </div>
          <div class="box">
            <h3>已识别图纸</h3>
            ${list(data.found, "ok", "尚未识别到必需图纸。", item => `匹配词：${item.matched_alias}`)}
          </div>
        </div>
        <div class="box">
          <h3>条件项</h3>
          ${list(data.conditional, "conditional", "无条件提交项。", item => `${item.condition}；当前目录${item.matched ? "已识别" : "未识别"}`)}
        </div>
        <div class="box">
          <h3>PDF 文字预览</h3>
          <pre>${escapeHtml(data.preview || "无可预览文字")}</pre>
        </div>
        ${technicalInfoPanel(warnings)}
      `;
    }

    function renderAssetReview(data) {
      const finalIssueCount = finalAssetIssueCount(data);
      const hasIssue = finalIssueCount > 0;
      const statusClass = hasIssue ? "bad" : "good";
      const statusText = hasIssue ? "资产清单联合检验存在需处理项" : "资产清单联合检验未发现需处理项";
      const statusSub = hasIssue
        ? `系统检验与 AI 复核后仍有 ${finalIssueCount} 项需处理，请查看各流程最终问题。`
        : "系统检验与 AI 复核后，系统范围和清单字段均满足当前规则。";
      const warnings = data.warnings || [];
      const topWarnings = reviewWarnings(warnings);

      assetResult.innerHTML = `
        ${assetStepMonitorHtml()}
        <div class="status ${statusClass}">
          <strong>${statusText}</strong>
          <span>${statusSub}</span>
        </div>
        ${topWarnings.length ? `<div class="status warn"><strong>提示</strong>${topWarnings.map(escapeHtml).join("<br />")}</div>` : ""}
        <div class="meta">
          <div><small>资产清单</small><span>${escapeHtml(data.asset_file.filename)} (${escapeHtml(data.asset_file.file_size)})</span></div>
          <div><small>文本识别</small><span>${escapeHtml(data.asset_file.extract_engine)} / ${data.asset_file.text_length} 字符</span></div>
        </div>
        ${assetProcessCards(data)}
        ${llmReviewPanel(data.llm_review)}
        <div class="box">
          <h3>资产清单文字预览</h3>
          <pre>${escapeHtml(data.preview || "无可预览文字")}</pre>
        </div>
        ${technicalInfoPanel(warnings)}
      `;
      setAssetStepStatus("system_scope", "done");
      setAssetStepStatus("fields", "done");
      const {finalSystemIssues, finalFieldIssues} = assetFinalIssues(data);
      setAssetStepFinalResult("system_scope", finalSystemIssues.length);
      setAssetStepFinalResult("fields", finalFieldIssues.length);
    }

    function renderTopologyReview(data) {
      const statusClass = data.ok ? "good" : "bad";
      const statusText = data.ok ? "网络拓扑图已覆盖资产清单 C 列系统" : "网络拓扑图存在未覆盖的资产清单 C 列系统";
      const warnings = data.warnings || [];
      topologyResult.innerHTML = `
        <div class="status ${statusClass}">
          <strong>${statusText}</strong>
          <span>已核查资产清单 C 列 ${escapeHtml(data.asset_c_systems.length)} 个系统。</span>
        </div>
        ${data.missing.length ? `
          <div class="box">
            <h3>拓扑图未体现的 C 列系统</h3>
            <ul>${data.missing.map(item => `
              <li class="missing">
                <strong>${escapeHtml(item.system)}</strong>
                <small>${escapeHtml(item.row ? `资产清单行：${item.row}` : "资产清单 C 列系统")}</small>
              </li>
            `).join("")}</ul>
          </div>
        ` : ""}
        <div class="box">
          <h3>已在拓扑图中识别</h3>
          ${data.matched.length ? `
            <ul>${data.matched.map(item => `
              <li class="ok">
                <strong>${escapeHtml(item.system)}</strong>
                <small>${escapeHtml(item.row ? `资产清单行：${item.row}` : "资产清单 C 列系统")}</small>
              </li>
            `).join("")}</ul>
          ` : `<div class="empty">尚未识别到匹配系统。</div>`}
        </div>
        ${warnings.length ? `<div class="status warn"><strong>提示</strong>${warnings.map(escapeHtml).join("<br />")}</div>` : ""}
        <div class="meta">
          <div><small>资产清单</small><span>${escapeHtml(data.asset_file.filename)} (${escapeHtml(data.asset_file.file_size)})</span></div>
          <div><small>网络拓扑图</small><span>${escapeHtml(data.topology_file.filename)} (${escapeHtml(data.topology_file.file_size)})</span></div>
          <div><small>资产清单识别</small><span>${escapeHtml(data.asset_file.extract_engine)} / ${data.asset_file.text_length} 字符</span></div>
          <div><small>拓扑图识别</small><span>${escapeHtml(data.topology_file.extract_engine)} / ${data.topology_file.text_length} 字符</span></div>
        </div>
        <div class="columns">
          <div class="box">
            <h3>资产清单预览</h3>
            <pre>${escapeHtml(data.asset_preview || "无可预览文字")}</pre>
          </div>
          <div class="box">
            <h3>拓扑图文字预览</h3>
            <pre>${escapeHtml(data.topology_preview || "无可预览文字")}</pre>
          </div>
        </div>
      `;
    }

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      clearError();
      if (!syncContractDate()) {
        showError("请选择完整的建造合同签订日期。");
        result.innerHTML = `<div class="empty">请先选择合同签订日期。</div>`;
        setStageStatus("catalog", "pending");
        return;
      }
      const selectedFile = pdfInput.files[0];
      if (!isPdfFile(selectedFile)) {
        showError("只能上传 PDF 格式的图纸目录文件。");
        result.innerHTML = `<div class="empty">请重新选择 PDF 文件。</div>`;
        setStageStatus("catalog", "pending");
        return;
      }
      button.disabled = true;
      button.textContent = "检查中...";
      result.innerHTML = `<div class="empty">正在读取 PDF 并匹配规则...</div>`;
      setStageStatus("catalog", "running");

      try {
        const response = await fetch("/api/analyze", {
          method: "POST",
          body: new FormData(form)
        });
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.error || "检查失败");
        render(payload);
        setStageStatus("catalog", "done");
      } catch (error) {
        showError(error.message);
        result.innerHTML = `<div class="empty">检查未完成。</div>`;
        setStageStatus("catalog", "pending");
      } finally {
        button.disabled = false;
        button.textContent = "开始检查";
      }
    });

    pdfInput.addEventListener("change", () => {
      clearError();
      const selectedFile = pdfInput.files[0];
      if (selectedFile && !isPdfFile(selectedFile)) {
        pdfInput.value = "";
        showError("只能上传 PDF 格式的图纸目录文件。");
      }
    });

    for (const input of [assetPdfInput, topologyAssetPdfInput, topologyPdfInput]) {
      input.addEventListener("change", () => {
        clearAssetError();
        clearTopologyError();
        const selectedFile = input.files[0];
        if (selectedFile && !isPdfFile(selectedFile)) {
          input.value = "";
          if (input === assetPdfInput) showAssetError("只能上传 PDF 格式的文件。");
          else showTopologyError("只能上传 PDF 格式的文件。");
        }
      });
    }

    assetForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      clearAssetError();
      if (!isPdfFile(assetPdfInput.files[0])) {
        showAssetError("请上传 PDF 格式的资产清单文件。");
        resetAssetSteps();
        renderAssetPlaceholder("请重新选择资产清单 PDF 文件。");
        setStageStatus("asset", "pending");
        return;
      }
      assetButton.disabled = true;
      assetButton.textContent = "检验中...";
      renderAssetPlaceholder("正在读取资产清单并执行检验...");
      setAllAssetSteps("running");
      setStageStatus("asset", "running");

      try {
        const response = await fetch("/api/review_asset_inventory", {
          method: "POST",
          body: new FormData(assetForm)
        });
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.error || "资产清单检验失败");
        renderAssetReview(payload);
        setStageStatus("asset", "done");
      } catch (error) {
        showAssetError(error.message);
        resetAssetSteps();
        renderAssetPlaceholder("检验未完成。");
        setStageStatus("asset", "pending");
      } finally {
        assetButton.disabled = false;
        assetButton.textContent = "开始检验";
      }
    });

    topologyForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      clearTopologyError();
      if (!isPdfFile(topologyAssetPdfInput.files[0])) {
        showTopologyError("请上传 PDF 格式的资产清单文件。");
        topologyResult.innerHTML = `<div class="empty">请重新选择资产清单 PDF 文件。</div>`;
        setStageStatus("topology", "pending");
        return;
      }
      if (!isPdfFile(topologyPdfInput.files[0])) {
        showTopologyError("请上传 PDF 格式的网络拓扑图文件。");
        topologyResult.innerHTML = `<div class="empty">请重新选择网络拓扑图 PDF 文件。</div>`;
        setStageStatus("topology", "pending");
        return;
      }

      topologyButton.disabled = true;
      topologyButton.textContent = "检验中...";
      topologyResult.innerHTML = `<div class="empty">正在核查资产清单 C 列系统与网络拓扑图...</div>`;
      setStageStatus("topology", "running");

      try {
        const response = await fetch("/api/review_topology", {
          method: "POST",
          body: new FormData(topologyForm)
        });
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.error || "网络拓扑图检验失败");
        renderTopologyReview(payload);
        setStageStatus("topology", "done");
      } catch (error) {
        showTopologyError(error.message);
        topologyResult.innerHTML = `<div class="empty">检验未完成。</div>`;
        setStageStatus("topology", "pending");
      } finally {
        topologyButton.disabled = false;
        topologyButton.textContent = "开始检验";
      }
    });

    async function loadLlmConfig() {
      try {
        const response = await fetch("/api/llm_config");
        if (!response.ok) return;
        const config = await response.json();
        if (config.model) llmForm.elements.model.value = config.model;
        if (config.endpoint) llmForm.elements.endpoint.value = config.endpoint;
        if (config.num_predict) llmForm.elements.num_predict.value = config.num_predict;
      } catch (error) {
      }
    }

    llmForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      clearLlmError();
      llmButton.disabled = true;
      llmButton.textContent = "测试中...";
      llmResult.innerHTML = `<div class="empty">正在调用本地 Ollama 模型...</div>`;
      setStageStatus("llm", "running");

      try {
        const formData = new FormData(llmForm);
        const requestData = Object.fromEntries(formData.entries());
        const response = await fetch("/api/test_llm", {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify(requestData)
        });
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.error || "模型测试失败");
        renderLlmTest(payload);
        setStageStatus("llm", payload.ok ? "done" : "pending");
      } catch (error) {
        showLlmError(error.message);
        llmResult.innerHTML = `<div class="empty">模型测试未完成。</div>`;
        setStageStatus("llm", "pending");
      } finally {
        llmButton.disabled = false;
        llmButton.textContent = "发送测试";
      }
    });

    initContractDatePicker();
    loadLlmConfig();
  </script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "ShipCyberReview/0.1"

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            body = page().encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/llm_config":
            config = load_llm_config()
            json_response(self, {
                "endpoint": config.get("endpoint", "http://127.0.0.1:11434/api/chat"),
                "model": config.get("model", "qwen2.5:3b"),
                "num_ctx": config.get("num_ctx", 2048),
                "num_predict": config.get("num_predict", 256)
            })
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self):
        if self.path not in ("/api/analyze", "/api/review_asset_inventory", "/api/review_topology", "/api/test_llm"):
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        try:
            if self.path == "/api/test_llm":
                content_length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(content_length).decode("utf-8")
                request_data = json.loads(raw_body or "{}")
                payload = test_local_llm(request_data)
                json_response(self, payload)
                return

            content_type = self.headers.get("Content-Type", "")
            if "multipart/form-data" not in content_type:
                raise ValueError("请求格式错误，请使用表单上传 PDF。")

            form = cgi.FieldStorage(
                fp=self.rfile,
                headers=self.headers,
                environ={
                    "REQUEST_METHOD": "POST",
                    "CONTENT_TYPE": content_type,
                }
            )
            if self.path == "/api/analyze":
                contract_date = form.getfirst("contract_date", "")
                marks = form.getlist("marks")
                p_or_s_mark = form.getfirst("p_or_s_mark", "")
                if p_or_s_mark:
                    marks.append(p_or_s_mark)
                pdf_item = form["pdf"] if "pdf" in form else None
                if pdf_item is None or not getattr(pdf_item, "file", None):
                    raise ValueError("请上传图纸目录 PDF 文件。")
                filename = os.path.basename(pdf_item.filename or "uploaded.pdf")
                pdf_bytes = pdf_item.file.read()
                payload = analyze(contract_date, marks, pdf_bytes, filename)
            elif self.path == "/api/review_asset_inventory":
                asset_item = form["asset_pdf"] if "asset_pdf" in form else None
                if asset_item is None or not getattr(asset_item, "file", None):
                    raise ValueError("请上传资产清单 PDF 文件。")

                payload = review_asset_inventory_files(
                    (os.path.basename(asset_item.filename or "asset_inventory.pdf"), asset_item.file.read()),
                    form.getfirst("enable_llm", "") == "1"
                )
            else:
                asset_item = form["asset_pdf"] if "asset_pdf" in form else None
                topology_item = form["topology_pdf"] if "topology_pdf" in form else None
                if asset_item is None or not getattr(asset_item, "file", None):
                    raise ValueError("请上传资产清单 PDF 文件。")
                if topology_item is None or not getattr(topology_item, "file", None):
                    raise ValueError("请上传网络拓扑图 PDF 文件。")
                payload = review_topology_files(
                    (os.path.basename(asset_item.filename or "asset_inventory.pdf"), asset_item.file.read()),
                    (os.path.basename(topology_item.filename or "topology.pdf"), topology_item.file.read())
                )
            json_response(self, payload)
        except ValueError as exc:
            json_response(self, {"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            traceback.print_exc()
            json_response(self, {"error": f"服务器处理失败：{exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def log_message(self, fmt, *args):
        print(f"[{self.log_date_time_string()}] {fmt % args}")


def main():
    url = f"http://{HOST}:{PORT}"
    try:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as exc:
        if exc.errno in (48, 98):
            print(f"服务已经在运行，直接打开：{url}")
            webbrowser.open(url)
            print("如需重新启动，请先关闭已有终端窗口，或执行：lsof -ti :8767 | xargs kill")
            return
        raise
    print(f"Ship Cyber Review is running at {url}")
    webbrowser.open(url)
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭服务...")
    finally:
        server.server_close()
        print("服务已关闭。")


if __name__ == "__main__":
    main()
