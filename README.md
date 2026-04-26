# 船舶网络安全图纸目录检查工具

一个本地网页应用，用于船舶审图人员上传图纸目录 PDF，并按建造合同签订日期和申请的 Cyber Security 附加标志检查应提交图纸是否齐全。

## 运行

```bash
cd /Users/kongzeyu/Desktop/AI/plan_approvalor
python3 web_app.py
```

然后打开：

```text
http://127.0.0.1:8767
```

## 当前能力

- 输入建造合同签订日期。
- 可选择 `Cyber Security(M)`、`Cyber Security(B)`、`Cyber Security(P[SL0])` 或 `Cyber Security(S[SL1/SL2/SL3/SL4])`；附加标志不是必填项，`P` 与 `S` 单选。
- 建造合同签订日期为 `2024-07-01` 及之后时，即使未申请 `Cyber Security(P[SL0])`，图纸目录也会按 `Cyber Security(P[SL0])` 要求进行检查。
- 上传图纸目录 PDF。
- 自动提取 PDF 可复制文字，匹配图纸目录中的文件名称。
- 输出是否满足提交要求、缺少图纸、已识别图纸和待人工确认项。
- 在资产清单检验模块中上传资产清单 PDF，核查系统范围完整性和清单字段完整性。
- 在网络拓扑图检验模块中上传资产清单 PDF 和网络拓扑图 PDF，核查资产清单 C 列系统是否均在拓扑图中体现。
- 已接入本地 Ollama 大模型辅助检验接口，可用于语义一致性、同义名称匹配、疑似遗漏项识别和审查意见归纳。
- 规则位于 `rules.json`，后续可按合同日期增加不同生效版本。
- 资产清单检验规则位于 `asset_rules.json`，后续可增加系统范围、字段项、同义词和大模型辅助审核逻辑。

## AI 辅助检验

默认不启用 AI 辅助检验，避免模型推理拖慢常规检验。资产清单检验页面提供“启用 AI 复核缺失项”开关，需要测试时勾选即可。配置文件为 `llm_config.json`。

当前 AI 只在规则检出系统范围或清单字段缺失时触发，用于复核：

- 规则缺失项是否可能被同义词、英文缩写或别名覆盖。
- 是否可能因为 OCR 错字、断行、表格错位导致误判。
- 是否应维持为缺失项或转为人工确认项。

本机快速复核采用轻量 A/B/C 分类模式，默认复核全部规则缺失项：

- A：模型认为可能已由等效表达覆盖。
- B：模型认为未发现等效表达。
- C：模型认为 OCR 或上下文不确定。

启用方式：

```json
{
  "enabled": false,
  "provider": "ollama",
  "endpoint": "http://127.0.0.1:11434/api/chat",
  "model": "qwen2.5:3b"
}
```

当前网络模型深度复核先使用 DeepSeek。程序会自动读取项目目录下的 `.env` 文件，本地快速复核不确定或不可用时再调用网络模型：

```json
"cloud": {
  "enabled": true,
  "endpoint": "https://api.deepseek.com/chat/completions",
  "model": "deepseek-v4-flash",
  "api_key_env": "DEEPSEEK_API_KEY"
}
```

首次使用时，在项目目录创建 `.env` 文件并写入：

```text
DEEPSEEK_API_KEY=你的 DeepSeek API Key
```

注意：`.env.example` 只是示例模板，不会被程序读取；真实 Key 请放在 `.env` 中。

之后正常启动即可，不需要每次在 CLI 输入 API Key：

```bash
python3 web_app.py
```

后续如果更换网络模型供应商，只需修改 `cloud.endpoint`、`cloud.model` 和 `cloud.api_key_env`；代码调用保持 OpenAI-compatible Chat Completions 格式。

也可以通过环境变量临时启用：

```bash
PLAN_APPROVAL_LLM_ENABLED=1 PLAN_APPROVAL_LLM_MODEL=qwen2.5:3b python3 web_app.py
```

如果只想测试规则和 OCR，不等待本地模型，可临时关闭：

```bash
PLAN_APPROVAL_LLM_ENABLED=0 python3 web_app.py
```

当前预留的大模型审核内容：

- 判断中英文、缩写、别名是否可能指向同一系统或设备。
- 辅助复核资产清单中的系统范围和清单字段异常。
- 识别确定性关键词规则可能漏判的系统、设备、区域、协议、接口信息。
- 输出需人工确认的审图意见。

## 扫描版 PDF

应用会优先使用 `pdfplumber`、`PyPDF2`、`pdftotext` 多引擎提取 PDF 内可复制文字，并自动选择更适合规则匹配的结果。

如果 PDF 是扫描图片或嵌入字体导致文字乱码，可安装 Tesseract OCR。资产清单检验会把 OCR 结果纳入候选文本，并按可读性和规则关键词评分选择最终文本。

macOS 可参考：

```bash
brew install tesseract tesseract-lang
```

建议确认已安装中文和英文语言包：

```bash
tesseract --list-langs
```

其中应包含：

```text
chi_sim
eng
```

OCR 默认最多处理前 12 页，可通过环境变量调整：

```bash
PLAN_APPROVAL_OCR_MAX_PAGES=20 python3 web_app.py
```
