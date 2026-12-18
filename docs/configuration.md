# 使用前配置与运行说明

本文说明：别人拿到这个项目后，**需要填什么、怎么运行、怎么接 MCP、怎么复用技能**。
所有真实密钥只放在本机 `.env` 或部署环境变量中，`.env` 不进 Git。

## 1. 开始前必须填写的内容

### 1.1 真实审查所需：外部 LLM

在项目根目录复制模板：

```powershell
Copy-Item .env.example .env
```

至少填：

| 变量 | 是否必填 | 说明 |
|---|---|---|
| `CONTRACT_REVIEW_LLM_BASE_URL` | 必填 | OpenAI 兼容端点，例如 `https://api.example.com/v1`；**不要**带 `/chat/completions` |
| `CONTRACT_REVIEW_LLM_MODEL` | 必填 | 主模型名 |
| `CONTRACT_REVIEW_LLM_API_KEY` | 取决于端点 | 服务端需要鉴权就填；本地无鉴权端点可留空 |

可选：

- `CONTRACT_REVIEW_LLM_MODEL_SIMPLE` / `CONTRACT_REVIEW_LLM_MODEL_COMPLEX`：同一端点上给简单/复杂任务分配不同模型；留空使用主模型。
- `CONTRACT_REVIEW_LLM_TIMEOUT_SECONDS`：默认 300。
- `CONTRACT_REVIEW_LLM_MAX_RETRIES`：默认 1。
- `CONTRACT_REVIEW_LLM_JSON_MODE`：默认 true；如果服务端不支持 `response_format`，客户端会在 400/422 时自动去掉再试。

如果只跑 `--mock-llm`，不需要填 LLM。Mock 只验证流程，不产生真实事实，结果会是 `needs_review`。

### 1.2 使用 HTTP/UI/MCP 服务时：API 鉴权

本地只绑定 `127.0.0.1` 且没有配置 token 时，默认允许匿名，仅用于本机验证。

共享部署（或绑定 `0.0.0.0`）必须配置：

```powershell
$env:CONTRACT_REVIEW_API_TOKENS='{"random-token":{"tenant":"demo","user":"alice"}}'
```

也可以把这一行写入 `.env`。格式：

- JSON object：`{"token":{"tenant":"...","user":"..."}}`
- 或简化字符串：`{"token":"tenant:user"}`

如果显式设置 `CONTRACT_REVIEW_ALLOW_ANONYMOUS=false`，即使是 loopback 也会要求 token。
非 loopback 且没有 token 时，服务会拒绝启动。

### 1.3 想让结果从“待补审”变成“规则层面未发现阻断项”

还需要：

1. **敏感词词库文件**：`CONTRACT_REVIEW_SENSITIVE_WORDS_FILE` 指向 JSON；格式见
   [data-sources.md](data-sources.md)。不配置时扫描状态为 `UNKNOWN`，门禁保持 `needs_review`。
2. **外部事实**：按接口传入 `external_facts`，或配置可选 HTTP 网关
   `CONTRACT_REVIEW_EXTERNAL_FACTS_URL` / `CONTRACT_REVIEW_EXTERNAL_FACTS_API_KEY`。
   不提供时相关工商/司法/回款项保持未判定，门禁仍为 `needs_review`。
3. **可选 OCR**：配置 `CONTRACT_REVIEW_OCR_URL` 后，扫描 PDF/图片可发送到通用 HTTP
   OCR 网关并接收 Markdown；不配置时，外部 OCR 结果通过 `documents` 提交。

因此“没有敏感词、外部事实、OCR”的情况下，程序能跑，但不会给出最终通过结论。

### 1.4 可选配置

| 变量 | 默认 | 说明 |
|---|---|---|
| `CONTRACT_REVIEW_WORKSPACE` | `runtime/workspace` | SQLite、输入、结果、报告的位置 |
| `CONTRACT_REVIEW_DEFAULT_SPEC` | `sales_v6_28_1020` | 默认规则；建议每次显式传 `--spec` |
| `CONTRACT_REVIEW_MAX_INPUT_MB` | `10` | 单文件大小限制 |
| `CONTRACT_REVIEW_LEASE_SECONDS` | `600` | 任务租约 |
| `CONTRACT_REVIEW_JOB_TTL_HOURS` | `24` | 任务保留时间 |
| `CONTRACT_REVIEW_CLI_TENANT` / `CONTRACT_REVIEW_CLI_USER` | `local` / `cli` | CLI 任务身份；用 `worker --job-id` 时必须与创建者一致 |
| `CONTRACT_MCP_DOWNLOAD_ALLOWED_HOSTS` | 空 | URL 模式主机白名单 |
| `CONTRACT_MCP_DOWNLOAD_ALLOW_PRIVATE_NETWORK` | `false` | URL 模式是否允许私网；默认拒绝 |
| `CONTRACT_REVIEW_OCR_URL` / `_API_KEY` / `_TIMEOUT_SECONDS` | 未配置 | 可选通用 HTTP OCR 网关 |
| `CONTRACT_REVIEW_EXTERNAL_FACTS_URL` / `_API_KEY` / `_TIMEOUT_SECONDS` | 未配置 | 可选外部事实查询网关 |
| `CONTRACT_REVIEW_RATE_LIMIT_PER_MINUTE` | `0` | 按 tenant 的每分钟请求上限；0 关闭 |
| `CONTRACT_REVIEW_TLS_CERT` / `CONTRACT_REVIEW_TLS_KEY` | 未配置 | 同时配置时 `serve` 直接启用 TLS |

## 2. 安装后运行

```powershell
cd D:\contract-review-starter
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev,agent]"
```

完整对话页与 LangGraph Agent 使用 `.[dev,agent]`。只用核心 MCP/CLI 或把 `SKILL.md`
交给其它 Agent 运行时，可改为 `pip install -e ".[dev]"`。

### 2.1 检查配置

```powershell
.\.venv\Scripts\python.exe -m contract_review_app rules
.\.venv\Scripts\python.exe -m pytest -q
```

### 2.2 CLI 审查

```powershell
# 真实 LLM（先按第 1 节填好 .env）
.\.venv\Scripts\python.exe -m contract_review_app review `
  .\examples\demo_sales_contract.docx `
  --spec sales_v6_28_1020

# 可选：提供外部事实
.\.venv\Scripts\python.exe -m contract_review_app review `
  .\examples\demo_sales_contract.docx `
  --spec sales_v6_28_1020 --external-facts .\my_external_facts.json

# 离线验证链路，不是真实审查
.\.venv\Scripts\python.exe -m contract_review_app review `
  .\examples\demo_sales_contract.docx --spec sales_v6_28_1020 --mock-llm
```

输出包括：门禁结论、候选/最终分数、未判定数、事实缺口数、否决数、Markdown/HTML 报告路径、
任务 ID。`decision` 才是结论字段。

恢复一个已持久化任务：

```powershell
$env:CONTRACT_REVIEW_CLI_TENANT="demo"
$env:CONTRACT_REVIEW_CLI_USER="alice"
.\.venv\Scripts\python.exe -m contract_review_app worker --job-id <job_id>
```

清理过期任务：

```powershell
.\.venv\Scripts\python.exe -m contract_review_app cleanup
```

### 2.3 启动本地 UI + MCP 服务

```powershell
# 本机匿名开发
.\.venv\Scripts\python.exe -m contract_review_app serve --host 127.0.0.1 --port 8765

# 有 token 的共享模式
$env:CONTRACT_REVIEW_API_TOKENS='{"random-token":{"tenant":"demo","user":"alice"}}'
.\.venv\Scripts\python.exe -m contract_review_app serve --host 0.0.0.0 --port 8765
```

浏览器打开 `http://127.0.0.1:8765/`。这是“契察智能体”对话页：左侧规则与最近审查，
中间对话与结果卡片，底部上传合同和提问。上传与追问调用 `POST /api/agent/chat`；
文件会以 Base64 发送到本机服务，表单同时支持 `.docx`、文字层 `.pdf` 及常见图片格式。
图片能否审查取决于服务端是否配置了 OCR 网关。点击报告按钮可打开 HTML/PDF 或下载 Word。
页面支持“新建对话”和同线程多轮对话：可以正常问候、询问能力或流程，也可以上传合同后追问；
对话历史与审查结果在当前服务进程内保存，重启后清空。
若服务配置了 token，在“连接设置”输入；本机匿名模式可留空。
原有同步/异步 `/api/review`、`/api/review/start` 和 `/api/jobs` 接口仍然保留。

HTTP API：

- `GET /health`
- `GET /api/capabilities`
- `GET /api/jobs`
- `GET /api/jobs/<job_id>`
- `GET /api/jobs/<job_id>/report`（HTML）
- `GET /api/jobs/<job_id>/report.md`
- `POST /api/review`（同步便利入口，body 包含 `spec_name`、`file_paths` 或 `documents` 等）
- `POST /api/review/start`（异步入口，支持 `files:[{file_name,content_base64}]`，返回 `job_id` 供轮询）
- `POST /mcp`（MCP JSON-RPC）

`/api/*` 和 `/mcp` 使用 `Authorization: Bearer <token>`。

## 3. 接 MCP 客户端

1. 启动服务（上一节）。
2. 在 MCP 客户端添加 **Streamable HTTP** 端点：
   - URL：`http://<host>:8765/mcp`
   - Header：`Authorization: Bearer <token>`
3. 拉取工具列表，应看到 7 个：
   `review_capabilities`、`review_start`、`review_next_task`、`review_submit`、
   `review_finalize`、`review_result`、`review_contract`。
4. 推荐流程：
   `review_capabilities → review_start → review_next_task（等待/提交循环）→ review_finalize → review_result`。
   `review_finalize` 可能返回 `FINALIZING`；此时轮询 `review_result` 直到 `DONE` 或 `FAILED`。
5. 已用官方 MCP Python 客户端验证 `initialize`、`list_tools` 和
   `call_tool(review_capabilities)`。如果目标客户端的 MCP 版本/传输要求不同，需在部署前做一次兼容性测试。

## 4. 直接复用技能

技能目录：[skills/contract-review-local/SKILL.md](../skills/contract-review-local/SKILL.md)

在支持 `SKILL.md` 的 agent 平台中：

1. 导入/复制整个 `skills/contract-review-local/` 目录。
2. 为该技能配置本项目的 MCP 连接器：
   - URL：`http://<host>:8765/mcp`
   - 认证：与 `CONTRACT_REVIEW_API_TOKENS` 对应的 Bearer token
   - 需要授权上述 7 个工具。
3. 确保 agent 能看到 `review_*` 工具；不需要给技能额外的文件系统工具。
4. 技能会先查 `review_capabilities`，显式选规则，然后执行任务循环并读取结果。
5. 如果平台只能通过文件链接提供附件，先由平台把附件转成可下载 URL，再用 `file_url(s)`；
   如果平台能读取文档并给出 Markdown，直接用 `documents`。
6. 外部 OCR 结果可以走 `documents`；配置 OCR 网关后，服务端处理扫描件。技能不应自己猜测 OCR 文本。

技能不直接连接 OCR 或外部事实服务；它只调用本项目的 MCP 工具。OCR 网关和外部事实
适配器由服务部署方配置/提供。

### 4.1 可选 LangGraph Agent

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[agent]"
.\.venv\Scripts\python.exe -m contract_review_agent review `
  --files .\examples\demo_sales_contract.docx --spec sales_v6_28_1020 `
  --question "请解释审查结论和主要风险"
```

`[agent]` 只增加 `langgraph`，核心服务、MCP、UI 和 skill 都不依赖它。多轮对话：
`python -m contract_review_agent chat --files ... --spec ... --thread-id demo`。
换其它 Agent 时可直接用 MCP + `SKILL.md`，或复用 `ReviewGateway` 自己写图。详见
[agent-integration.md](agent-integration.md)。

## 5. 运行前自检清单

- [ ] 已复制 `.env.example` 为 `.env` 并填写 LLM 配置（或明确使用 `--mock-llm` 验证链路）
- [ ] 如果对外开放/共享服务，已配置强随机 Bearer token
- [ ] 如果需要，已配置 `CONTRACT_REVIEW_RATE_LIMIT_PER_MINUTE` 和 TLS 证书
- [ ] 已配置敏感词词库文件（否则默认只能 `needs_review`）
- [ ] 已决定外部事实的提供方式（接口/CLI 文件/HTTP 网关；不提供则保持未判定）
- [ ] 如果要审扫描件，已配置 OCR 网关或准备外部 OCR → Markdown 的调用代码
- [ ] 没有把 `.env`、真实合同、运行数据库、报告或日志提交到 Git
- [ ] 已运行 `python scripts/check_public_safety.py`，并在需要时通过
  `CONTRACT_REVIEW_PUBLIC_DENYLIST` 传入组织特定禁用词
- [ ] 已确认代码和规则的上游权利/发布许可

## 6. 常见问题

**只配置 LLM 就能出最终结论吗？**  
不能。敏感词词库和外部事实缺失时，门禁会是 `needs_review`，这是预期行为。

**OCR API 填在哪里？**  
配置 `CONTRACT_REVIEW_OCR_URL` / `CONTRACT_REVIEW_OCR_API_KEY` /
`CONTRACT_REVIEW_OCR_TIMEOUT_SECONDS`。接口契约见
[data-sources.md](data-sources.md#4-ocr)。

**外部事实 API 填在哪里？**  
配置 `CONTRACT_REVIEW_EXTERNAL_FACTS_URL` / `_API_KEY` /
`_TIMEOUT_SECONDS`；网关请求/响应契约见 [data-sources.md](data-sources.md)。
也可以由调用方把结果按同一格式通过 `external_facts` 传入。

**可以直接用 `review_contract` 吗？**  
可以，但它是弃用的一步式兼容入口，默认 `wait_seconds=0` 时异步启动 worker；
新集成优先使用分步工具，以便持久化、恢复和人工处理中间结果。

**失败分片怎么重跑？**  
任务处于 `RUNNING` 且已经生成 extraction 任务后：
`python -m contract_review_app retry --job-id <job_id> --task-id <task_id>`，
然后继续 `review_next_task` / `review_submit`。该命令重置指定任务，不删除整个 job。

**报告有 Word/PDF 吗？**  
每次 finalize 生成 `.md`、`.html`、`.docx`、`.pdf` 四份，路径在 summary/full 的
`report_path`、`html_report_path`、`docx_report_path`、`pdf_report_path` 中。
