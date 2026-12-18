# Agent 集成：可插拔的 LangGraph 适配层

本项目分成三个相互独立的层次，任一层都可以单独替换：

```text
┌──────────────────────────────────────────────────────────┐
│ 1) 可选 Agent 层（当前提供 LangGraph 适配）              │
│    src/contract_review_agent/  —— 只安装 .[agent] 才需要 │
└───────────────────┬──────────────────────────────────────┘
                    │ ReviewGateway / MCP
┌───────────────────▼──────────────────────────────────────┐
│ 2) 核心合同审查服务                                      │
│    src/contract_review_app/ + src/contract_mcp/          │
│    CLI / HTTP UI / 7 个 MCP 工具 / SQLite                │
└───────────────────┬──────────────────────────────────────┘
                    │ MCP HTTP + Bearer token
┌───────────────────▼──────────────────────────────────────┐
│ 3) 独立 Skill：skills/contract-review-local/SKILL.md     │
│    可被任何支持 SKILL.md + MCP 的 Agent 使用             │
└──────────────────────────────────────────────────────────┘
```

核心服务和 skill **不依赖 LangGraph**。只用 MCP 工具或 skill 时，不需要安装 `.[agent]`。

## 1. 直接复用 skill（不启用 LangGraph）

1. 按 [configuration.md](configuration.md) 启动本项目的 HTTP/MCP 服务。
2. 把 `skills/contract-review-local/` 导入自己的 Agent 平台，或直接作为系统技能文本使用。
3. 给该 Agent 授权 MCP 地址 `http://<host>:8765/mcp` 和 Bearer token。
4. 它应自动获得 7 个 `review_*` 工具。技能只依赖这个 MCP 契约，不依赖本项目内部代码。

换任何 Agent 框架（自研、其它支持 MCP 的 runtime 等）都只需：

- 能调用 MCP `POST /mcp` 的 7 个工具；
- 保留 `SKILL.md` 中的结论口径和禁止事项；
- 不再需要项目内的 `src/contract_review_agent/`。

## 2. 单独启用 LangGraph Agent

安装可选依赖：

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[agent]"
```

单轮审查并让 Agent 解释：

```powershell
.\.venv\Scripts\python.exe -m contract_review_agent review `
  --files .\examples\demo_sales_contract.docx `
  --spec sales_v6_28_1020 `
  --question "请解释审查结论、主要风险和下一步建议"
```

多轮对话（首次带文件和规则，后续同一线程追问）：

```powershell
.\.venv\Scripts\python.exe -m contract_review_agent chat `
  --files .\examples\demo_sales_contract.docx `
  --spec sales_v6_28_1020 `
  --thread-id demo-thread
```

也可以安装 console script：`contract-review-agent review ...`。

浏览器对话页（“契察智能体”）随 `serve` 提供：

```powershell
.\.venv\Scripts\python.exe -m contract_review_app serve --host 127.0.0.1 --port 8765
```

打开 `http://127.0.0.1:8765/`。页面调用 `POST /api/agent/chat`（上传 Base64 文件、
`thread_id`、`spec_name`），服务端用 `AgentChatService` 为每个身份维护独立的
LangGraph 线程状态；同一对话内的追问复用 summary，新对话生成新 thread id。

离线验证：加 `--mock-llm`。它不会给出真实审查结论。

### 当前 LangGraph 图

`StateGraph(AgentState)` 节点：

1. `route`：有文件 → `review`（缺规则名时 `ask`）；已有审查 summary → `answer`；
   其他情况 → `chat`（普通对话）。
2. `review`：调用 `ReviewGateway.review()`，由现有 7 工具服务和 worker 完成审查，
   保存 summary 和风险发现；随后清空一次性 `files`。
3. `ask`：说明缺少文件或规则，不编造结果。
4. `answer`：携带同一线程的历史消息和审查 `summary / risk_findings` 调模型解释；
   涉及具体合同时只依据审查上下文，不重新计算分数。
5. `chat`：没有上传文件、也没有审查结果时，直接调用同一个 LLM 进行正常对话
   （问候、介绍能力、流程咨询、常识问答等），不强制要求先上传合同。

每次对话都会把 user/assistant 消息追加到当前线程的 `history`（保留最近 20 条）。
聊天消息与审查结果保存在同一个 LangGraph checkpointer 中，新对话生成新 thread id。

基础模型调用复用 `CONTRACT_REVIEW_LLM_*` 配置；`OpenAICompatibleLLM.complete_messages`
用于多轮聊天，`complete_text` 保留为单轮快捷方法。
当前用 LangGraph `MemorySaver` 保存在**当前进程内**的线程状态；重启后不会恢复聊天线程。
要持久化多轮会话，把 `ContractReviewAgent(checkpointer=...)` 换成持久 checkpointer
（如 SQLite/Postgres saver）即可，不需要改核心审查服务。

### 换模型 / 换 agent 框架

- **只换对话模型**：实现 `contract_review_agent.model.AgentModel.chat(...)`，返回文本
  （旧版 `explain(...)` 仍兼容）。
  默认 `OpenAIAgentModel` 使用同一个 OpenAI 兼容端点。
- **换图/框架，但仍在 Python 进程内**：复用 `ReviewGateway` 协议和
  `LocalReviewGateway`（`contract_review_agent.gateway`），自己写状态机/ReAct/其它图；
  它不含 LangGraph 代码。
- **完全换 Agent 运行时**：不要用 `contract_review_agent`，直接按第 1 节用 MCP + skill。
- **复制/删除 Agent 层**：删除 `src/contract_review_agent/` 不影响核心服务、7 个工具、
  SQLite、UI 或 skill。`pyproject.toml` 中的 `[agent]` extra 仅是 LangGraph 依赖。

## 3. 边界和下一步

这是**最小有边界 Agent POC**，不是自主规划平台：

- 没有 shell、任意 HTTP、自动改价/改分或自主改写合同工具；
- 只做规则预筛解释和对话，不出法律终审意见；
- 人工修订/审批流、持久会话 checkpointer、多 Agent 协作未包含；
- 真实 LLM 的工具/回答质量尚未做真实合同评测。

建议后续按“换框架成本最低”的顺序做：

1. 持久 checkpointer（线程/人工在环）；
2. 独立的 `explain` 评估集（只根据证据解释、不越权）；
3. 人工审核节点和可恢复审批；
4. 其它框架适配器只实现 `ReviewGateway` 或直接连 MCP。
