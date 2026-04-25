#!/usr/bin/env python3
import cgi
import html
import io
import json
import os
import re
import socket
import tempfile
import traceback
import unicodedata
import webbrowser
from datetime import date, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from asset_review import review_asset_inventory
from llm_review import review_asset_with_local_llm

try:
    import pdfplumber
except Exception:
    pdfplumber = None

try:
    import PyPDF2
except Exception:
    PyPDF2 = None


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
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    return "\n".join(page_texts), warnings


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


def extract_pdf_text(pdf_bytes):
    text, warnings = extract_text_with_pdfplumber(pdf_bytes)
    engine = "pdfplumber"
    if len(text.strip()) < 30:
        fallback_text, fallback_warnings = extract_text_with_pypdf2(pdf_bytes)
        warnings.extend(fallback_warnings)
        if len(fallback_text.strip()) > len(text.strip()):
            text = fallback_text
            engine = "PyPDF2"

    if len(text.strip()) < 30:
        warnings.append("PDF 中可复制文字较少，可能是扫描版图纸目录；当前版本需要 OCR 才能完整识别扫描图片。")
    return text, engine, warnings


def get_required_documents(rules_data, selected_marks, contract_date):
    required = []
    conditional = []
    applied_rules = []
    unsupported = []

    by_id = {rule["id"]: rule for rule in rules_data["rules"]}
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

        applied_rules.append(rule)
        for doc_id in rule.get("required_documents", []):
            if doc_id not in required:
                required.append(doc_id)
        for item in rule.get("conditional_documents", []):
            if item["id"] not in [doc["id"] for doc in conditional]:
                conditional.append(item)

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
    if not selected_marks:
        raise ValueError("请至少选择一个申请的附加标志。")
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
        "ok": len(missing) == 0 and len(required) > 0,
        "filename": filename,
        "file_size": readable_size(len(pdf_bytes)),
        "contract_date": contract_date.isoformat(),
        "selected_marks": selected_marks,
        "applied_rules": [{"id": rule["id"], "label": rule["label"]} for rule in applied_rules],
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
        "preview": text.strip()[:4000]
    }


def review_asset_inventory_files(asset_file, topology_file=None, design_file=None):
    asset_filename, asset_bytes = asset_file
    ensure_pdf_file(asset_filename, asset_bytes)
    asset_text, asset_engine, warnings = extract_pdf_text(asset_bytes)

    topology_text = ""
    topology_meta = None
    if topology_file and topology_file[1]:
        topology_filename, topology_bytes = topology_file
        ensure_pdf_file(topology_filename, topology_bytes)
        topology_text, topology_engine, topology_warnings = extract_pdf_text(topology_bytes)
        warnings.extend([f"网络拓扑图：{item}" for item in topology_warnings])
        topology_meta = {
            "filename": topology_filename,
            "file_size": readable_size(len(topology_bytes)),
            "extract_engine": topology_engine,
            "text_length": len(topology_text.strip())
        }

    design_text = ""
    design_meta = None
    if design_file and design_file[1]:
        design_filename, design_bytes = design_file
        ensure_pdf_file(design_filename, design_bytes)
        design_text, design_engine, design_warnings = extract_pdf_text(design_bytes)
        warnings.extend([f"网络安全设计说明书：{item}" for item in design_warnings])
        design_meta = {
            "filename": design_filename,
            "file_size": readable_size(len(design_bytes)),
            "extract_engine": design_engine,
            "text_length": len(design_text.strip())
        }

    result = review_asset_inventory(asset_text, topology_text, design_text)
    result["llm_review"] = review_asset_with_local_llm(asset_text, topology_text, design_text, result)
    result["warnings"] = warnings + result["warnings"]
    result["asset_file"] = {
        "filename": asset_filename,
        "file_size": readable_size(len(asset_bytes)),
        "extract_engine": asset_engine,
        "text_length": len(asset_text.strip())
    }
    result["supporting_files"] = {
        "topology": topology_meta,
        "design": design_meta
    }
    result["preview"] = asset_text.strip()[:4000]
    return result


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
      grid-template-columns: repeat(3, minmax(0, 1fr));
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
      grid-template-columns: 30px minmax(0, 1fr);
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
    }
    h2 {
      font-size: 18px;
      margin: 0 0 16px;
    }
    label.field {
      display: grid;
      gap: 8px;
      color: var(--text);
      font-weight: 650;
      margin-bottom: 18px;
    }
    input[type="date"], input[type="file"] {
      width: 100%;
      border: 1px solid var(--line);
      border-radius: 6px;
      padding: 11px 12px;
      font: inherit;
      background: #fff;
    }
    .marks {
      display: grid;
      gap: 10px;
      margin-bottom: 18px;
    }
    .mark {
      display: grid;
      grid-template-columns: 22px 1fr;
      gap: 10px;
      padding: 12px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fbfcfd;
      cursor: pointer;
    }
    .mark span {
      font-weight: 650;
    }
    .subgroup {
      margin-top: 14px;
      padding-left: 14px;
      border-left: 3px solid var(--line);
    }
    .subgroup-title {
      display: block;
      color: var(--muted);
      font-size: 14px;
      font-weight: 750;
      margin-bottom: 10px;
    }
    .subgroup .marks {
      margin-bottom: 0;
    }
    .subgroup .mark {
      border: 1px solid var(--line);
      background: #fff;
    }
    form button {
      width: 100%;
      border: 0;
      border-radius: 6px;
      padding: 12px 16px;
      background: var(--accent);
      color: #fff;
      font: inherit;
      font-weight: 750;
      cursor: pointer;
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
          </div>
        </div>
      </section>

      <div class="view active" id="catalogView">
        <div class="catalog-grid">
          <form id="reviewForm">
      <h2>检查条件</h2>
      <label class="field">
        建造合同签订日期
        <input name="contract_date" type="date" required />
      </label>
      <div class="field">
        <strong>申请的附加标志</strong>
        <div class="marks">
          <label class="mark">
            <input type="checkbox" name="marks" value="M" />
            <span>Cyber Security(M)</span>
          </label>
          <label class="mark">
            <input type="checkbox" name="marks" value="B" />
            <span>Cyber Security(B)</span>
          </label>
        </div>
        <div class="subgroup">
          <span class="subgroup-title">P/S 单选项</span>
          <div class="marks" aria-label="P 与 S 附加标志">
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
        图纸目录 PDF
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
            <label class="field">
              网络拓扑图 PDF
              <input name="topology_pdf" type="file" accept="application/pdf,.pdf" />
            </label>
            <label class="field">
              网络安全设计说明书 PDF
              <input name="design_pdf" type="file" accept="application/pdf,.pdf" />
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
                <div class="stage-item asset-step-item" data-asset-step="closure">
                  <span class="stage-icon" aria-hidden="true"></span>
                  <span>
                    <span class="stage-name">3. 审查资产清单与其他资料是否能形成闭环</span>
                    <span class="stage-state">尚未检验</span>
                  </span>
                </div>
              </div>
            </div>
            <div class="empty">等待上传资产清单。<br />检验结果会显示系统范围、字段完整性和资料闭环核查情况。</div>
          </section>
        </div>
      </div>

      <div class="view" id="topologyView">
        <div class="module-grid">
          <form>
            <h2>网络拓扑图文件</h2>
            <label class="field">
              网络拓扑图 PDF
              <input type="file" accept="application/pdf,.pdf" disabled />
            </label>
            <button type="button" disabled>开始检验</button>
          </form>
          <section class="panel placeholder">
            <h2>网络拓扑图检验</h2>
            <p>该模块将用于检验网络拓扑图内容。后续可独立接入网络分区、边界防护、连接关系、设备标识等规则。</p>
            <ul class="module-list">
              <li>检验规则：待配置</li>
              <li>图纸识别：待接入</li>
              <li>结果输出：待接入</li>
            </ul>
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
    const assetForm = document.querySelector("#assetForm");
    const assetButton = document.querySelector("#assetSubmitButton");
    const assetResult = document.querySelector("#assetResult");
    const assetErrorBox = document.querySelector("#assetError");
    const assetPdfInput = document.querySelector('input[name="asset_pdf"]');
    const topologyPdfInput = document.querySelector('input[name="topology_pdf"]');
    const designPdfInput = document.querySelector('input[name="design_pdf"]');
    const stageItems = document.querySelectorAll(".stage-item");
    const pageTitle = document.querySelector("#pageTitle");
    const pageSubtitle = document.querySelector("#pageSubtitle");
    const navButtons = document.querySelectorAll(".nav-button");
    const views = {
      catalog: document.querySelector("#catalogView"),
      asset: document.querySelector("#assetView"),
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
      item.classList.remove("running", "done");
      icon.textContent = "";

      if (status === "running") {
        item.classList.add("running");
        stateLabel.textContent = "检验中";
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
            </div>
            <div class="stage-item asset-step-item" data-asset-step="fields">
              <span class="stage-icon" aria-hidden="true"></span>
              <span>
                <span class="stage-name">2. 清单项目应完整无遗漏</span>
                <span class="stage-state">尚未检验</span>
              </span>
            </div>
            <div class="stage-item asset-step-item" data-asset-step="closure">
              <span class="stage-icon" aria-hidden="true"></span>
              <span>
                <span class="stage-name">3. 审查资产清单与其他资料是否能形成闭环</span>
                <span class="stage-state">尚未检验</span>
              </span>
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

    function closureList(checks) {
      if (!checks.length) return `<p>未上传支撑资料，暂无法进行闭环核查。</p>`;
      return `<ul>${checks.map(check => `
        <li class="${check.ok ? "ok" : "conditional"}">
          <strong>${escapeHtml(check.document_name)}</strong>
          <small>
            ${check.ok ? "与资产清单识别到的系统范围一致。" : ""}
            ${check.missing_in_document.length ? `支撑资料中未识别：${check.missing_in_document.map(item => item.name).join("、")}。` : ""}
            ${check.extra_in_document.length ? `支撑资料额外识别：${check.extra_in_document.map(item => item.name).join("、")}。` : ""}
          </small>
        </li>
      `).join("")}</ul>`;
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
      for (const item of warnings) {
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
      for (const check of data.closure.checks || []) {
        for (const item of check.missing_in_document || []) {
          items.push({
            title: `${check.document_name}未形成闭环：${item.name}`,
            detail: "资产清单中识别到该系统，但支撑资料中未识别到对应内容。"
          });
        }
        for (const item of check.extra_in_document || []) {
          items.push({
            title: `${check.document_name}存在资产清单外项目：${item.name}`,
            detail: "支撑资料中识别到该系统，但资产清单中未识别到对应内容。"
          });
        }
      }
      for (const item of data.warnings || []) {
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
              title: `大模型辅助发现：${finding.item || finding.category || "需确认项"}`,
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
        ? `已完成辅助检验：${llmReview.model || llmReview.provider}`
        : llmReview.status === "unavailable"
          ? "本地大模型暂不可用"
          : "本地大模型未启用";
      const findings = llmReview.findings || [];
      const suggestions = llmReview.suggestions || [];

      return `
        <div class="box">
          <h3>本地大模型辅助检验</h3>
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

    function render(data) {
      const statusClass = data.ok ? "good" : "bad";
      const statusText = data.ok ? "目录文件满足当前规则要求" : "目录文件缺少必需图纸";
      const statusSub = data.ok ? "可以进入下一步图纸检验。" : "请补充缺少文件后再进入下一步。";
      const unsupported = data.unsupported_marks || [];
      const warnings = [...(data.warnings || [])];
      for (const item of unsupported) warnings.push(`${item.label}：${item.message}`);

      result.innerHTML = `
        <div class="status ${statusClass}">
          <strong>${statusText}</strong>
          <span>${statusSub}</span>
        </div>
        ${nonconformityPanel(catalogNonconformities(data, warnings))}
        ${warnings.length ? `<div class="status warn"><strong>提示</strong>${warnings.map(escapeHtml).join("<br />")}</div>` : ""}
        <div class="meta">
          <div><small>合同日期</small><span>${escapeHtml(data.contract_date)}</span></div>
          <div><small>PDF 文件</small><span>${escapeHtml(data.filename)} (${escapeHtml(data.file_size)})</span></div>
          <div><small>提取引擎</small><span>${escapeHtml(data.extract_engine)} / ${data.text_length} 字符</span></div>
        </div>
        <div class="box">
          <h3>适用规则</h3>
          ${list(data.applied_rules, "", "未应用任何已配置规则。", item => item.id)}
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
      `;
    }

    function renderAssetReview(data) {
      const statusClass = data.ok ? "good" : "bad";
      const statusText = data.ok ? "资产清单检验未发现缺失项" : "资产清单检验存在缺失或需确认项";
      const statusSub = data.ok ? "系统范围、清单字段和闭环核查均满足当前规则。" : "请查看缺失系统、缺失字段或资料闭环提示。";
      const warnings = data.warnings || [];
      const topologyMeta = data.supporting_files.topology;
      const designMeta = data.supporting_files.design;

      assetResult.innerHTML = `
        ${assetStepMonitorHtml()}
        <div class="status ${statusClass}">
          <strong>${statusText}</strong>
          <span>${statusSub}</span>
        </div>
        ${nonconformityPanel(assetNonconformities(data))}
        ${warnings.length ? `<div class="status warn"><strong>提示</strong>${warnings.map(escapeHtml).join("<br />")}</div>` : ""}
        <div class="meta">
          <div><small>资产清单</small><span>${escapeHtml(data.asset_file.filename)} (${escapeHtml(data.asset_file.file_size)})</span></div>
          <div><small>网络拓扑图</small><span>${topologyMeta ? `${escapeHtml(topologyMeta.filename)} (${escapeHtml(topologyMeta.file_size)})` : "未上传"}</span></div>
          <div><small>设计说明书</small><span>${designMeta ? `${escapeHtml(designMeta.filename)} (${escapeHtml(designMeta.file_size)})` : "未上传"}</span></div>
        </div>
        <div class="columns">
          <div class="box">
            <h3>系统范围完整性</h3>
            <p>${data.system_scope.matched_count}/${data.system_scope.total} 项已识别</p>
            ${reviewList(data.system_scope, "missing")}
          </div>
          <div class="box">
            <h3>清单项目完整性</h3>
            <p>${data.fields.matched_count}/${data.fields.total} 项已识别</p>
            ${reviewList(data.fields, "missing")}
          </div>
        </div>
        <div class="box">
          <h3>资料闭环核查</h3>
          ${closureList(data.closure.checks)}
        </div>
        ${llmReviewPanel(data.llm_review)}
        <div class="box">
          <h3>资产清单文字预览</h3>
          <pre>${escapeHtml(data.preview || "无可预览文字")}</pre>
        </div>
      `;
      setAssetStepStatus("system_scope", "done");
      setAssetStepStatus("fields", "done");
      setAssetStepStatus("closure", "done");
    }

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      clearError();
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

    for (const input of [assetPdfInput, topologyPdfInput, designPdfInput]) {
      input.addEventListener("change", () => {
        clearAssetError();
        const selectedFile = input.files[0];
        if (selectedFile && !isPdfFile(selectedFile)) {
          input.value = "";
          showAssetError("只能上传 PDF 格式的文件。");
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
      for (const optionalInput of [topologyPdfInput, designPdfInput]) {
        if (optionalInput.files[0] && !isPdfFile(optionalInput.files[0])) {
          showAssetError("支撑资料只能上传 PDF 格式的文件。");
          resetAssetSteps();
          setStageStatus("asset", "pending");
          return;
        }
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
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self):
        if self.path not in ("/api/analyze", "/api/review_asset_inventory"):
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        try:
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
            else:
                asset_item = form["asset_pdf"] if "asset_pdf" in form else None
                if asset_item is None or not getattr(asset_item, "file", None):
                    raise ValueError("请上传资产清单 PDF 文件。")

                def optional_pdf(field_name):
                    item = form[field_name] if field_name in form else None
                    if item is None or not getattr(item, "file", None) or not item.filename:
                        return None
                    return (os.path.basename(item.filename), item.file.read())

                payload = review_asset_inventory_files(
                    (os.path.basename(asset_item.filename or "asset_inventory.pdf"), asset_item.file.read()),
                    optional_pdf("topology_pdf"),
                    optional_pdf("design_pdf")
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
