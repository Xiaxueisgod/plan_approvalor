# 船舶网络安全图纸目录检查工具

一个本地网页应用，用于船舶审图人员上传图纸目录 PDF，并按建造合同签订日期和申请的 Cyber Security 附加标志检查应提交图纸是否齐全。

## 运行

```bash
cd /Users/kongzeyu/Desktop/ship_cyber_review
python3 web_app.py
```

然后打开：

```text
http://127.0.0.1:8767
```

## 当前能力

- 输入建造合同签订日期。
- 选择 `Cyber Security(M)`、`Cyber Security(B)`，并在 `Cyber Security(P[SL0])` 与 `Cyber Security(S[SL1/SL2/SL3/SL4])` 中单选其一。
- 上传图纸目录 PDF。
- 自动提取 PDF 可复制文字，匹配图纸目录中的文件名称。
- 输出是否满足提交要求、缺少图纸、已识别图纸和待人工确认项。
- 在资产清单检验模块中上传资产清单 PDF，核查系统范围完整性、清单字段完整性。
- 可同时上传网络拓扑图 PDF 和网络安全设计说明书 PDF，初步核查资产清单与支撑资料是否形成闭环。
- 预留本地大模型辅助检验接口，可用于语义一致性、同义名称匹配、疑似遗漏项识别和审查意见归纳。
- 规则位于 `rules.json`，后续可按合同日期增加不同生效版本。
- 资产清单检验规则位于 `asset_rules.json`，后续可增加系统范围、字段项、同义词和大模型辅助审核逻辑。

## 本地大模型辅助检验

默认不启用本地大模型，不影响现有规则检验。配置文件为 `llm_config.json`。

启用方式：

```json
{
  "enabled": true,
  "provider": "ollama",
  "endpoint": "http://127.0.0.1:11434/api/chat",
  "model": "qwen2.5:7b"
}
```

也可以通过环境变量临时启用：

```bash
PLAN_APPROVAL_LLM_ENABLED=1 PLAN_APPROVAL_LLM_MODEL=qwen2.5:7b python3 web_app.py
```

当前预留的大模型审核内容：

- 判断中英文、缩写、别名是否可能指向同一系统或设备。
- 辅助发现资产清单、网络拓扑图、网络安全设计说明书之间的语义不一致。
- 识别确定性关键词规则可能漏判的系统、设备、区域、协议、接口信息。
- 输出需人工确认的审图意见。

## 扫描版 PDF

当前 MVP 优先识别 PDF 内可复制文字。如果 PDF 是扫描图片，需要在系统中额外安装 OCR 工具后再扩展接入，例如 Tesseract。应用会在提取文字过少时提示可能需要 OCR。
