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
LangGraph 线程状态；同一对话内的追问携带已记录的 summary 与风险发现，新对话生成新 thread id。

离线验证：加 `--mock-llm`。它不会给出真实审查结论。

### 当前 LangGraph 图：LLM 自主决定是否调用工具

这是真正的 **LLM tool-calling agent loop**，没有按关键词硬编码的路由。模型收到
OpenAI function-calling 格式的工具定义和对话上下文，自己决定直接回答还是调用工具；
工具执行结果以 `role=tool` 消息回传，模型再决定下一步，直到给出最终回答或达到
`MAX_TOOL_STEPS=8` 上限。

`StateGraph(AgentState)` 节点：

1. `begin`：把用户消息、会话中已上传文件列表（只给 `file_id`/文件名，不暴露本机路径）
   和本轮选择追加到会话 `messages`；保留上一轮的审查上下文。
2. `agent`：调用 `model.complete_chat(messages, tools=真实 MCP 工具 schema, tool_choice="auto")`。
   模型返回纯文本 → 直接结束；返回 `tool_calls` → 进入 `tools`。
3. `tools`：执行模型选中的工具。聊天模型可用的工具来自同一套 MCP 工具定义：
   - `review_capabilities`：查询规则与能力；
   - `review_contract`：对当前会话已上传的合同执行完整审查并返回 summary / 风险发现；
   - `review_result`：读取已有审查结果（`job_id` 可省略，使用当前会话任务）。
   文件引用按 `file_id` 解析到本会话的副本目录，不能访问任意主机路径。
4. 工具结果写入状态和 `role=tool` 消息后回到 `agent`，由模型继续推理。
5. `finish`：保存最终回答、审查摘要和风险发现；会话历史只保留文本消息和压缩后的审查
   上下文（最近 24 条），避免把工具大段输出无限带入下一轮。

工具调用结果和思考链不会替代服务端结论：具体审查仍由现有服务执行，模型只负责决定
是否调用、如何解释和怎么回答。`review_start/review_next_task/review_submit/review_finalize`
仍是完整可用的外部 MCP 工具，由 `LocalWorker` 或外部 Agent 驱动。

每次对话的 user/assistant 消息和审查上下文保存在同一个 LangGraph checkpointer 中，
新对话生成新 thread id。基础模型调用复用 `CONTRACT_REVIEW_LLM_*` 配置；
`OpenAICompatibleLLM.complete_chat` 是工具调用入口，`complete_messages` 是纯文本快捷入口。
当前用 LangGraph `MemorySaver` 保存在**当前进程内**的线程状态；重启后不会恢复聊天线程。
要持久化多轮会话，把 `ContractReviewAgent(checkpointer=...)` 换成持久 checkpointer
（如 SQLite/Postgres saver）即可，不需要改核心审查服务。

### 换模型 / 换 agent 框架

- **只换对话模型**：实现 `contract_review_agent.model.ChatModel.complete_chat(...)`，
  接收 OpenAI 风格 `messages` 和 `tools`，返回 `{"role":"assistant","content":...,
  "tool_calls":[...]}`。默认 `OpenAIAgentModel` 使用同一个 OpenAI 兼容端点。
  旧版纯文本 `AgentModel.chat(...)` 仍保留为兼容接口。
- **换图/框架，但仍在 Python 进程内**：复用 `ReviewGateway` 协议和
  `LocalReviewGateway`（`contract_review_agent.gateway`），自己写状态机/ReAct/其它图；
  它不含 LangGraph 代码。
- **完全换 Agent 运行时**：不要用 `contract_review_agent`，直接按第 1 节用 MCP + skill。
- **复制/删除 Agent 层**：删除 `src/contract_review_agent/` 不影响核心服务、7 个工具、
  SQLite、UI 或 skill。`pyproject.toml` 中的 `[agent]` extra 仅是 LangGraph 依赖。

## 3. 边界和下一步

这是**有边界的工具调用 Agent**，不是无限自主的通用平台：

- 工具白名单固定为 `review_capabilities` / `review_contract` / `review_result`；没有 shell、任意 HTTP、自动改价/改分或自主改写合同工具；
- 只做规则预筛解释和对话，不出法律终审意见；
- 人工修订/审批流、持久会话 checkpointer、多 Agent 协作未包含；
- 已在真实内网 OpenAI 兼容模型上验证：问候不调用工具、能力问题调用
  `review_capabilities`、上传合同后调用 `review_contract`、追问直接基于审查上下文回答；
  生产前仍建议用自有合同做质量评测。

建议后续按“换框架成本最低”的顺序做：

1. 持久 checkpointer（线程/人工在环）；
2. 独立的 `explain` 评估集（只根据证据解释、不越权）；
3. 人工审核节点和可恢复审批；
4. 其它框架适配器只实现 `ReviewGateway` 或直接连 MCP。
