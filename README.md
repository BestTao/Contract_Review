# Contract Review Service

一个可独立运行的合同审查服务：中文合同经解析后，由外部 LLM 只负责抽取事实，
本地规则引擎负责归并、确定性打分和生成结论；服务暴露与原项目一致的 **7 个 MCP 工具**，
并用 SQLite 保存任务、任务租约、提交结果和恢复状态。

> **别人接手使用前，先看 [docs/configuration.md](docs/configuration.md)**：其中逐项说明
> 必填的 LLM 配置、服务 token、敏感词文件、外部事实输入、OCR 边界、运行命令和技能复用方式。

> **这是规则预筛工具，不是法务意见。** 当前两份规则仍是 `draft`，规则政策允许
> “未判定不扣分、不否决”，所以应用层另加门禁：存在未判定、事实缺口、否决或敏感词扫描
> 不完整时，结论只能是“待补审/人工复核”，不会显示“通过”。

## 当前能力

| 功能 | 状态 |
|---|---|
| 原 7 个 MCP 工具 | 已实现：`review_capabilities`、`review_start`、`review_next_task`、`review_submit`、`review_finalize`、`review_result`、`review_contract` |
| 本地文件 | `.docx`、有文字层的 `.pdf`；一次可多文件 |
| 调用方已解析文本 | `documents=[{file_name, markdown, pages?}]` |
| 远程文件 | `file_url` / `file_urls`，有协议、域名、私网和大小校验 |
| 规则 | 销售 `sales_v6_28_1020`（53 子项）、采购 `purchase_v6_26`（36 子项） |
| 任务持久化 | SQLite `jobs` / `tasks` 表；默认数据在 `runtime/workspace/review.sqlite3` |
| 任务队列/租约 | 任务先领取后提交；同任务租约内重复领取返回同一任务，过期可重新领取 |
| 断点续跑 | 任务/结果/阶段都在 SQLite；重开服务后 `review_next_task` 可继续 |
| 幂等提交 | 同 `task_id` 相同结果幂等，不同结果拒绝 |
| 提交硬校验 | 引文逐字匹配 block、block/document/fact_path/subcheck_ids 校验；一次返回全部错误，任务保持可重交 |
| 结果整形 | `risk_findings`、全量 `subcheck_appendix`、分项级扣分、`risk_finding_summary` 扣分对账 |
| TTL 清理 | `cleanup` CLI 和服务内定时清理；删除 DB 记录与任务工作目录/上游产物 |
| 异步准备/收尾 | `serve` 中 `review_start` 后台准备，`review_next_task` 可返回 `waiting`；`review_finalize` 可返回 `FINALIZING`，按 `wait_seconds` 等待 |
| 租户隔离 | Bearer token 映射 `tenant/user`；任务按 tenant+user 隔离 |
| 基础安全 | 可选按 tenant 限流；`serve` 可通过证书配置直接启用 TLS |
| 失败分片重跑 | `retry` CLI / `retry_tasks` 重置指定 extraction task；重新领取并提交 |
| 契察智能体页面 | `serve` 提供对话式前端“契察智能体”：浏览器上传、审查进度、结论卡片、风险发现、追问和 HTML/PDF/Word 报告；调用 `/api/agent/chat` |
| 报告 | Markdown + 独立 HTML + Word (.docx) + PDF |
| 敏感词、外部事实、LLM | 都通过接口/配置注入，不在代码中固化真实数据源 |
| 可选 Agent | `contract_review_agent` 用 LangGraph 做“审查 → 解释 → 追问”的最小有边界 Agent；不安装 `[agent]` 时核心服务和 skill 完全不受影响 |

OCR 引擎和外部事实查询服务**不在本仓库内**，但提供可选 HTTP OCR 网关适配器：
设置 `CONTRACT_REVIEW_OCR_URL` 后，扫描 PDF/图片会发送到该网关并接收 Markdown；
未设置时，外部 OCR 结果可以通过 `documents` 提交。外部工商/司法/回款数据通过
`review_start.external_facts`（或 CLI `--external-facts`）提交；也可配置可选 HTTP
外部事实网关 `CONTRACT_REVIEW_EXTERNAL_FACTS_URL`，服务会在 manifest 组装后调用。
详见 [docs/data-sources.md](docs/data-sources.md)。

## 快速开始

```powershell
cd D:\contract-review-starter

# 依赖只装进项目内虚拟环境；不要装到 C 盘全局 Python
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev,agent]"

.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m contract_review_app rules

# 离线验证流程；Mock 故意不返回事实，所以结果必须是 needs_review
.\.venv\Scripts\python.exe -m contract_review_app review `
  .\examples\demo_sales_contract.docx `
  --spec sales_v6_28_1020 --mock-llm --quiet
```

`.[dev,agent]` 同时安装 LangGraph 对话页依赖；只用核心 MCP/CLI 或 `SKILL.md` 时，改为
`pip install -e ".[dev]"` 即可。`--mock-llm` 只用于验证流程，不是真实审查结果。真实调用：

```powershell
Copy-Item .env.example .env
# 编辑 .env，至少填 CONTRACT_REVIEW_LLM_BASE_URL / MODEL / API_KEY
.\.venv\Scripts\python.exe -m contract_review_app review `
  .\examples\demo_sales_contract.docx --spec sales_v6_28_1020
```

LLM 端点使用 OpenAI 兼容的 `POST {BASE_URL}/chat/completions`，返回 JSON object。
可选 `CONTRACT_REVIEW_LLM_MODEL_SIMPLE` / `_COMPLEX` 将同一端点的简单/复杂任务分给不同模型；
留空时全部使用 `CONTRACT_REVIEW_LLM_MODEL`。模型不返回分数，分数由本地规则计算。

## 7 个 MCP 工具

启动：

```powershell
# 只监听本机时，未配置 token 默认允许匿名（仅限 loopback）
.\.venv\Scripts\python.exe -m contract_review_app serve --host 127.0.0.1 --port 8765
```

浏览器打开 `http://127.0.0.1:8765/` 可看到“契察智能体”对话页（需装 `.[agent]`）。
MCP 客户端调用
`POST http://127.0.0.1:8765/mcp`，请求体是 JSON-RPC 2.0（支持 `initialize`、
`tools/list`、`tools/call`）。已用官方 MCP Python 客户端验证 `initialize`、
`list_tools`（7 个工具）和 `call_tool(review_capabilities)`。

### 推荐调用顺序

```text
review_capabilities
  → review_start
  → review_next_task（manifest / extraction / waiting / done）
  → 把 payload.task 交给外部模型
  → review_submit（重复直到 type=done）
  → review_finalize
  → review_result（summary / full / section）
```

参数要点：

- `review_start` 必填 `spec_name`。输入三选一：
  - `file_paths`: 服务端可读的本机文件；
  - `documents`: 每项 `{file_name, markdown, pages?}`；
  - `file_url` / `file_urls`: 公开 HTTP(S) 地址；`file_names` 只用于 URL 模式。
  可选 `external_facts`、`contract_id`、`review_id`、`customer_type`。
- `review_next_task` 必填 `job_id`，可选 `task_type=manifest|extraction`。返回的
  `payload.task` 是原样给模型的 JSON；manifest 的 `payload.submit_shape` 是
  `metadata_results`。
- `review_submit` 必填 `job_id/task_id/result`。manifest 结果是
  `{"metadata_results":[{...}]}`；extraction 结果包含 `task_id/domain/facts` 等字段。
  模型越权提交 `score/status/risk_level/conclusion` 会被拒绝；引文必须是所引用 block
  的逐字片段，`subcheck_ids` 必须属于该 `fact_path`。校验失败返回
  `details.errors[]`（最多 50 条、`error_count`/`truncated`/`resubmittable`），任务不落库，
  修正后可用同一 task_id 重交。
- `review_finalize` 在所有任务提交后执行；重复调用是幂等的。`serve` 中默认后台收尾，
  `wait_seconds` 为 0 时可能返回 `FINALIZING`，之后轮询 `review_result`；传正数会等待到
  指定秒数。CLI/worker 使用同步收尾。
- `review_result` 支持 `summary`（默认）、`full` 或 `section`。section 包含：
  `modules`、`vetoes`、`uncertain_subchecks`、`fact_gaps`、`risk_findings`、
  `risk_finding_summary`、`subcheck_appendix`、`report`、`diagnostics`、
  `degraded_documents`、`sensitive_hit`、`contract_metadata`、`cleanup_hint`，支持 `offset/limit`。
  summary/full 含 `risk_finding_summary`、`score_voided_by_veto`、`external_facts_injected`、
  `contract_metadata`、`warning_details` 等派生字段。
- `review_contract` 是兼容用的一步式入口：保留旧参数 `file_url` / `file_base64` /
  `file_path` / `file_name` / `review_id` / `customer_type` / `cust_contract_data` /
  `external_facts` / `wait_seconds`。默认 `wait_seconds=0` 时后台启动内置 LLM worker
  并立即返回 job_id；传 1–500 秒会等待到该时限。生产集成优先使用分步工具。

任务的 `status` 可为 `PREPARING/RUNNING/FINALIZING/DONE/FAILED`；最终 `decision` 为：

- `rejected_by_rules`: 命中否决项，不建议签署；
- `needs_review`: 待补审/人工复核；
- `rule_check_cleared`: 规则层面未发现阻断项，仍需法务终审。

**`decision` 才是应用结论；上游 `score/risk_level/status` 是原始规则明细。**
当 `score_is_final=false` 时，上游候选分可能仍为 100，不能引用为通过。

## 持久化、续跑和队列

- SQLite 数据库位置：`<workspace>/review.sqlite3`。
- `jobs` 存租户、规则、合同、状态、阶段、过期时间和状态 JSON；`tasks` 存任务类型、
  序号、payload、结果哈希、租约和提交时间。
- `review_next_task` 用事务领取任务；同任务在租约内再次领取返回同一任务；租约过期后可重领。
- `review_submit` 校验失败不把任务标为完成，可重试；同内容重复提交幂等。
- TTL：任务默认保留 24 小时；`serve` 启动后台定时清理，CLI 可执行
  `python -m contract_review_app cleanup`。清理删除数据库记录、任务目录以及
  context/manifest/facts/result/report 等任务专属上游目录。
- 任务/中间产物保存在 `<workspace>/jobs/<job_id>/`，重启后仍可按 `job_id` 恢复。
- 断点续跑命令（使用同一租户/用户）：

```powershell
$env:CONTRACT_REVIEW_CLI_TENANT="demo"
$env:CONTRACT_REVIEW_CLI_USER="alice"
.\.venv\Scripts\python.exe -m contract_review_app worker --job-id <job_id>
```

CLI 直接创建的任务使用 `local/cli` 身份；通过 HTTP token 创建的任务要使用 token
对应的 tenant/user。数据库有任务租约、TTL 和状态持久化；任务恢复不依赖进程内存。

## 租户鉴权

设置 token 映射后，`/api/*` 和 `/mcp` 都要求
`Authorization: Bearer <token>`：

```powershell
$env:CONTRACT_REVIEW_API_TOKENS='{"local-token":{"tenant":"demo","user":"alice"}}'
.\.venv\Scripts\python.exe -m contract_review_app serve --host 127.0.0.1 --port 8765
```

同一 token 只能看到自己的 job；别的 tenant/user 查询同一 job 返回“不可访问”，不泄露存在性。
若没有配置 token 且绑定 loopback，`serve` 会以匿名本地模式启动（仅供本机验证）。
非 loopback 绑定必须配置 token；不要公网暴露当前无 TLS 的开发服务器。

## 数据源接口

- **LLM**：`.env` 中的 `CONTRACT_REVIEW_LLM_*`。
- **敏感词**：`CONTRACT_REVIEW_SENSITIVE_WORDS_FILE` 指向简单 JSON 词表；不配置时扫描状态
  为 `UNKNOWN`，门禁保持 `needs_review`。
- **外部事实**：`review_start.external_facts` / `review_contract.external_facts` /
  CLI `--external-facts`，或可选 HTTP 网关 `CONTRACT_REVIEW_EXTERNAL_FACTS_URL`。
  接口字段和示例见 [docs/data-sources.md](docs/data-sources.md)。
- **OCR**：仓库不绑定 OCR 引擎；可配置通用 HTTP OCR 网关（见 data-sources），或由外部
  OCR 输出 Markdown 后以 `documents` 提交。

这些接口只定义输入格式和校验，不包含任何公司数据、真实密钥或外部供应商 SDK。

## 报告

每次成功 `review_finalize` 会生成：

- `<workspace>/jobs/<job_id>/合同审查报告.md`
- `<workspace>/jobs/<job_id>/合同审查报告.html`
- `<workspace>/jobs/<job_id>/合同审查报告.docx`
- `<workspace>/jobs/<job_id>/合同审查报告.pdf`

HTML 是自包含页面，含结论、计数、阻断原因、否决项、事实缺口和全部模块明细。
两者都把门禁结论放在前面；上游明细中的候选分/风险等级不能脱离 `score_is_final` 解读。

## 可选 LangGraph Agent

核心服务和 skill 不依赖 LangGraph。需要本仓库自带对话 Agent 时：

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[agent]"
.\.venv\Scripts\python.exe -m contract_review_agent review `
  --files .\examples\demo_sales_contract.docx `
  --spec sales_v6_28_1020 --question "请解释审查结论和风险"
```

它是独立的 `src/contract_review_agent/` 薄适配层：`route → review → answer`，追问复用
同一线程的 summary（进程内 `MemorySaver`）。`ReviewGateway` 是框架无关接口；只装核心或
换其它 Agent 时，直接连 MCP + skill，或复用 gateway 自己写图。详见
[docs/agent-integration.md](docs/agent-integration.md)。

### 对话式前端“契察智能体”

安装 `.[agent]` 后启动 `serve`，浏览器打开 `http://127.0.0.1:8765/`：

- 上传 `.docx` / 文字层 PDF / 图片（图片需要 OCR 配置）；
- 首页引导与建议问题、深色侧栏、对话气泡、结果概览卡片、风险发现、报告按钮；
- 多轮追问保持同一线程（服务进程内 `MemorySaver`），支持新建对话；
- 配置 token 时可在“连接设置”里输入（只存当前标签页），本机匿名模式可留空；
- `GET /api/capabilities` 返回 `agent_available`；`POST /api/agent/chat` 支持
  `files:[{file_name,content_base64}]` 上传和 `thread_id`；
- 报告：`GET /api/jobs/<job_id>/report`（HTML）、`/report.pdf`、`/report.docx`。

仅用核心 MCP/CLI 或把 `SKILL.md` 交给别的 Agent 时，不需要这个页面或 `[agent]`。

## 测试与清理

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

测试覆盖：两份规则校验、LLM JSON 解析与 HTTP 客户端、敏感词文件接口、7 个 MCP 工具
注册与调用、SQLite 持久化/重启续跑/租约重发/幂等提交/租户隔离、提交证据硬校验、
结果派生与扣分对账、TTL 清理、文档 Markdown 输入、本地 UI/API/MCP HTTP 入口。
验证记录见 [docs/verification.md](docs/verification.md)。

清理本机临时环境（只动项目内可重建文件）：

```powershell
.\scripts\clean_local.ps1 -DryRun
.\scripts\clean_local.ps1
# 连同本地 .env 一起清掉（可选）
.\scripts\clean_local.ps1 -IncludeEnv
```

`.venv`、`.tmp`、`.pip-cache`、`.smoke`、`runtime`、缓存和 egg-info 都在 `.gitignore` 中。
可上传源码通常只有 1–2MB，不要提交 `.env`、运行输出或日志。

## 目录

```text
src/contract_review_app/    应用层：7 工具服务、SQLite store、LLM、worker、web/UI
src/contract_review_agent/  可选 LangGraph Agent 适配层（不装 [agent] 不导入）
src/contract_mcp/           上游审查核心：规则、上下文、事实、评分、报告、扫描
rules/                      两份当前规则（draft）
tests/                      离线测试
examples/                   虚构演示合同
docs/                       配置、架构、数据源接口、Agent 集成、验证记录
skills/                     七工具调用约束
scripts/                   清理和公开前安全检查
NOTICE.md                   代码/规则权属提示
```

## 发布前检查

1. 先确认 `NOTICE.md` 中代码与规则的权利和发布许可；不确定时使用私有仓库。
2. 运行公开安全检查，确认没有密钥、内部地址、个人路径或未授权标识：
   `.\.venv\Scripts\python.exe scripts\check_public_safety.py`。组织特定禁用词可通过
   环境变量 `CONTRACT_REVIEW_PUBLIC_DENYLIST`（逗号分隔）临时传入，不写进仓库。
3. 只提交 Git 跟踪的源码/规则/文档；`.env`、数据库、合同原文、报告和日志都已忽略。
4. 不自动添加 MIT 等许可，直到权利确认。

本仓库当前没有真实 API key、真实合同、内部网络地址或外部数据源凭据。
