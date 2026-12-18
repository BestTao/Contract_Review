<div align="center">

# 契察智能体

**中文合同审查 · 规则预筛 · 对话解释**

![Version](https://img.shields.io/badge/version-0.6.0-0d625b?style=flat-square)
![Python](https://img.shields.io/badge/python-%E2%89%A53.11-17262d?style=flat-square)
![Tests](https://img.shields.io/badge/tests-33%20passed-0d625b?style=flat-square)
![Review points](https://img.shields.io/badge/review%20points-89-bd8547?style=flat-square)

<a href="docs/images/homepage.png">
  <img src="docs/images/homepage.png" alt="契察智能体主页截图" width="900">
</a>

<sub>对话工作台 · 上传合同，得到结论、证据和可继续追问的解释</sub>

</div>

---

**契察智能体**把合同审查拆成两件可靠的事：外部 LLM 只负责从合同里抽取事实，
本地规则引擎负责归并、确定性打分和门禁判断。它既能作为带对话界面的工作台直接使用，
也能通过 7 个 MCP 工具接入你自己的 Agent 或业务系统。

> **规则预筛，不是法务终审。** 当前两份规则仍是 `draft`。存在未判定、事实缺口、否决项或
> 敏感词扫描不完整时，结论只能是 `needs_review` / `rejected_by_rules`；即使上游候选分是
> 100 分，只要 `score_is_final=false`，也不能当作审查通过。

## 能审查什么

当前有 **2 份规则、89 个审查细项**，每份满分 100：

| 规则 | 适用合同 | 模块 | 归并检查项 | 审查细项 |
|---|---|---:|---:|---:|
| `sales_v6_28_1020` | 销售合同（我方为供货方） | 7 | 33 | **53** |
| `purchase_v6_26` | 采购合同（我方为采购方） | 7 | 23 | **36** |
| **合计** | | | **56** | **89** |

模块分布：

| 模块 | 销售 53 | 采购 36 | 审查重点 |
|---|---:|---:|---|
| 合同基础与格式 | 12 | 12 | 合同名称、主体、标的、签订时间、编号、有效期、交期、验收、付款条款；分条章节与签章栏、附件引用 |
| 主体与资信核查 | 4 | 2 | 合同内部主体一致性、工商登记状态、实缴资本与参保人数红线 |
| 履约与回款 / 经营匹配 | 2 | 1 | 财务风险与征信、老客户履约与回款（销售）、履约与经营匹配（采购） |
| 司法与外部负面信息 | 3 | 3 | 被执行人、失信被执行人、涉诉信息 |
| 核心条款风险 | 23 | 10 | 付款节点、背靠背支付、视为验收、质保期与质保金、交期、违约金、赔偿倍数、解除权、费用承担、争议解决；采购专项覆盖卖方违约、维权费用、保全担保等 |
| 辅助与展示 | 9 | 8 | 签署授权链、生效条件、语言与版本、合同变更补充、敏感词、主体不一致与负面信息明细 |
| **合计** | **53** | **36** | |

重点看这些条款：

- **基础与格式**：基础要素是否齐全、是否分条标识、甲乙方签章栏是否完整、附件是否被正确引用。
- **主体与资信**：合同内部主体是否一致、工商登记状态是否正常、实缴资本或参保人数是否为零。
- **外部风险**：被执行、失信、涉诉分档；财务风险与征信、老客户回款、经营匹配。
- **条款风险（销售）**：付款节点明确性、小额合同全款提货红线、背靠背支付红线、视为验收、
  质保期与质保金跨条款一致性、交货期合理性、乙方逾期交货违约金、倍数处罚与过高金额、
  质量违约与保修责任边界、甲方逾期付款对等责任、违约责任叠加上限、卸货/安装/培训费用、
  单方解除权与逾期解除条件、争议解决。
- **条款风险（采购）**：甲方违约责任单一性、争议解决与管辖、卖方逾期交货违约责任、
  质量违约与赔偿、卖方单方终止、卖方违约承担维权费用、争议前置协调、诉讼财产保全
  非现金担保。
- **辅助与展示**：签署主体与授权链、生效条件与附件效力、合同语言与版本、变更与补充协议、
  敏感词扫描、主体不一致与司法负面信息展示。

完整到每一项的清单：[docs/review-points.md](docs/review-points.md)。

> 外部工商、司法、回款等因素需要 `external_facts` 或外部事实网关提供；未提供时保持未判定，
> 不会用模型猜测补上。

## 核心设计

| 设计 | 做了什么 |
|---|---|
| **模型不碰分数** | LLM 只抽取元数据、事实和证据；分数与结论由本地规则计算，模型越权提交 `score/status/risk_level/conclusion` 会被拒绝 |
| **证据硬校验** | 引文逐字匹配合同 block，`fact_path`、`subcheck_ids`、文档范围逐项校验；失败返回全部错误，可修正后重交 |
| **结论不静默** | 未判定、事实缺口、敏感词扫描不完整或命中否决项时，应用层门禁会把结果挡在“通过”之外 |
| **可恢复任务** | SQLite 保存 job / task、租约、幂等提交、阶段和结果；支持断点续跑、失败分片重跑与 TTL 清理 |
| **一处审查，多种交付** | “契察智能体”对话页、MCP、CLI、Markdown / HTML / Word / PDF 报告 |

## 快速开始

环境：Python **≥ 3.11**。以下为 Windows PowerShell 示例；macOS/Linux 把
`.\.venv\Scripts\python.exe` 换成 `.venv/bin/python` 即可。

```powershell
cd contract-review-starter
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev,agent]"
Copy-Item .env.example .env
# 编辑 .env，至少填写 LLM 的三项配置（见下一节）
.\.venv\Scripts\python.exe -m contract_review_app serve --host 127.0.0.1 --port 8765
```

浏览器打开 **<http://127.0.0.1:8765/>**，上传 `.docx` / 文字层 `.pdf`（或已配置 OCR 的图片），
选择规则后直接提问。不传文件时也可以正常问候、询问系统能力或审查流程；上传合同后，
页面会展示结论卡片、风险发现，并可继续追问或打开报告。同一对话保留最近多轮上下文。

不装 `[agent]` 也能用：只用核心 MCP / CLI，或把 `SKILL.md` 交给别的 Agent 时，安装
`pip install -e ".[dev]"` 即可，不需要 LangGraph。

离线验证链路（不会调用真实模型）：

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m contract_review_app review `
  .\examples\demo_sales_contract.docx --spec sales_v6_28_1020 --mock-llm --quiet
```

`--mock-llm` 故意不返回事实，预期结论是 `needs_review`，只用于验证流程。

## 配置接入

最小真实配置（写在 `.env` 或部署环境变量中，**不要提交 `.env`**）：

```dotenv
CONTRACT_REVIEW_LLM_BASE_URL=https://your-model-endpoint/v1
CONTRACT_REVIEW_LLM_MODEL=your-model
CONTRACT_REVIEW_LLM_API_KEY=your-key
```

常用配置项：

| 配置 | 何时需要 | 作用 |
|---|---|---|
| `CONTRACT_REVIEW_LLM_BASE_URL` / `MODEL` / `API_KEY` | 真实审查必填（API key 视端点要求） | OpenAI 兼容 `POST {BASE_URL}/chat/completions`；只做事实抽取 |
| `CONTRACT_REVIEW_OCR_URL` / `OCR_API_KEY` | 要审扫描 PDF / 图片时 | 通用 HTTP OCR 网关；未配置时可由调用方用 `documents` 提交 Markdown |
| `CONTRACT_REVIEW_SENSITIVE_WORDS_FILE` | 需要敏感词扫描完整时 | 指向 JSON 词表；不配置时扫描为 `UNKNOWN`，门禁保持 `needs_review` |
| `CONTRACT_REVIEW_EXTERNAL_FACTS_URL` / `API_KEY` | 需要自动查工商/司法/回款时 | manifest 后调用的事实网关；也可直接传 `external_facts` |
| `CONTRACT_REVIEW_API_TOKENS` | 共享服务 / `/mcp` 对外时 | JSON：`token → {tenant,user}`，任务按身份隔离 |
| `CONTRACT_REVIEW_RATE_LIMIT_PER_MINUTE`、`TLS_CERT` / `TLS_KEY` | 可选 | 按 tenant 限流、`serve` 直接启用 TLS |

所有环境变量、默认值、配置示例和 OCR / 外部事实网关契约见：

- [docs/configuration.md](docs/configuration.md)：从安装到运行的逐步配置说明
- [docs/data-sources.md](docs/data-sources.md)：LLM、OCR、敏感词、外部事实、Token

## MCP 与 Skill

`serve` 启动后，MCP 端点为 `POST http://<host>:8765/mcp`（JSON-RPC 2.0，支持
`initialize` / `tools/list` / `tools/call`）；共享部署使用 `Authorization: Bearer <token>`。
7 个工具：

```text
review_capabilities → review_start → review_next_task → review_submit → review_finalize → review_result
review_contract  （弃用的一步式兼容入口）
```

- **主流程**：`review_start` → 依次领取 manifest / extraction 任务、交给模型、`review_submit`
  → `review_finalize` → `review_result`。在 HTTP 服务中，`review_next_task` 可返回 `waiting`，
  `review_finalize` 可返回 `FINALIZING`，轮询 `review_result` 直到 `DONE` / `FAILED`。
- **输入**：服务端本机文件 `file_paths`、调用方文本 `documents`（外部 OCR 走这里）、
  或受校验的 `file_url` / `file_urls`。
- **复用 Skill**：把 [skills/contract-review-local/SKILL.md](skills/contract-review-local/SKILL.md)
  导入任何支持 `SKILL.md + MCP` 的 Agent，并给它以上 7 个工具即可；不依赖本项目的 LangGraph 层。
- **自带 Agent**：`contract_review_agent` 是可选 LangGraph 工具调用 Agent：由模型自行
  决定直接回答还是调用 `review_capabilities` / `review_contract` / `review_result`，
  再把工具结果交回模型继续推理；支持普通多轮对话与审查追问；
  核心服务、MCP 和 skill 都不依赖它。换其它框架、换模型或删除适配层的说明见
  [docs/agent-integration.md](docs/agent-integration.md)。

CLI 快速审查：

```powershell
.\.venv\Scripts\python.exe -m contract_review_app review `
  .\examples\demo_sales_contract.docx --spec sales_v6_28_1020
```

报告与任务状态：

- 每次 finalize 生成 `<workspace>/jobs/<job_id>/合同审查报告.{md,html,docx,pdf}`；
- 结论字段 `decision`：`rejected_by_rules`（命中否决项）、`needs_review`（待补审/人工复核）、
  `rule_check_cleared`（规则层面未发现阻断项，仍需法务终审）；
- 任务、租约、幂等提交与重启续跑在 SQLite；`cleanup` / 定时清理按 TTL 删除记录和产物。

## 边界与验证

- 这是**规则预筛工具**，不提供法律终审意见；规则状态与阈值在 `rules/` 中可审计。
- 当前仓库不包含真实模型/OCR 凭据、真实合同或公司数据；上线前请用自有合同验证模型质量。
- 尚未实现 OIDC/JWT、正式审计日志、高可用多机部署、人工修订/审批界面。
- 共享部署请配置 Bearer token、限流与 TLS；本机 loopback 匿名模式只用于本地演示。
- **33 项自动测试通过**（含 MCP、SQLite 恢复、本地回环 OpenAI 兼容端点、OCR 适配、报告、
  LangGraph 对话页与安全校验）；详情见 [docs/verification.md](docs/verification.md)。
- 发布前请确认代码与规则的权利与发布许可，见 [NOTICE.md](NOTICE.md)；仓库暂未自动附加
  开源许可证。可用 `python scripts/check_public_safety.py` 做公开安全扫描。

## 文档导航

| 文档 | 内容 |
|---|---|
| [docs/configuration.md](docs/configuration.md) | 必填/可选配置、安装、CLI、UI、MCP、Skill 复用 |
| [docs/review-points.md](docs/review-points.md) | 销售 53 + 采购 36 个审查细项完整清单 |
| [docs/data-sources.md](docs/data-sources.md) | LLM、OCR、敏感词、外部事实、HTTP 文件 URL |
| [docs/agent-integration.md](docs/agent-integration.md) | LangGraph 适配层、换框架、换模型、可替换边界 |
| [docs/architecture.md](docs/architecture.md) | 组件、7 工具状态机、持久化、服务边界 |
| [docs/verification.md](docs/verification.md) | 测试覆盖与验证记录 |

<div align="center">
<sub>契察智能体 · 规则预筛，不替代法务终审</sub>
</div>
