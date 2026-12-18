---
name: contract-review-local
description: 调用本地合同审查服务的七工具流程，对中文合同做规则预筛。读取待补审、否决项、事实缺口和报告；不用于起草、翻译、扫描件 OCR 或法律终审。
---

# 调用流程

1. 调用 `review_capabilities`，读取规则名、工具流程和限制。
2. 向用户确认合同方向，显式选择规则：
   - 销售合同：`sales_v6_28_1020`
   - 采购合同：`purchase_v6_26`
3. 调用 `review_start`。三选一传输入：
   - `file_paths`：服务端本地 `.docx` / 文字层 `.pdf`；
   - `documents`：`[{file_name, markdown, pages?}]`（外部 OCR 的结果走这里）；
   - `file_url` 或 `file_urls`（可带 `file_names`）。
   没有真实外部事实时不要传 `external_facts`，也不要编造。
4. 循环调用 `review_next_task`：
   - `type=waiting`：稍后重试，不重开任务；
   - `type=manifest` 或 `type=extraction`：把 `payload.task` 交给模型，返回 JSON；
     manifest 提交为 `{"metadata_results":[<模型返回对象>]}`，extraction 原样提交；
   - 调用 `review_submit(job_id, task_id, result)`，然后继续领取；
   - `type=done`：停止循环。
5. 调用 `review_finalize`。如果返回 `status=FINALIZING`，轮询 `review_result`，
   直到状态为 `DONE` 或 `FAILED`；不要重复调用 `review_finalize`，除非服务重启后仍停在
   `FINALIZING` 且 `review_result` 一直 `ready=false`。
6. 用 `review_result` 读取 `summary`；需要证据或全量明细时读 `full` 或
   `section=modules/vetoes/uncertain_subchecks/fact_gaps/risk_findings/risk_finding_summary/subcheck_appendix/report/contract_metadata/cleanup_hint`。
   如果 `ok=false` 或 `status=FAILED`，按返回的 `code` / `message` 报告失败，不要继续轮询。

# 结论口径

- `decision=rejected_by_rules`：命中否决项，不建议签署；
- `decision=needs_review`：待补审/人工复核，不出通过结论；
- `decision=rule_check_cleared`：规则层面未发现阻断项，仍需法务终审。

禁止把 `score`、`risk_level` 或 `status=SUCCESS` 单独说成“审查通过”；禁止把
`score_is_final=false` 的候选分当最终分；禁止自算、改分或编造事实/外部核查结果。

如果任务已持久化但模型调用中断，可用同一 `job_id` 继续 `review_next_task`；只有
需要由服务端代跑模型时才使用已弃用的 `review_contract` 一步式入口。该入口默认
`wait_seconds=0` 时异步启动 worker，传入正数时会等待到指定秒数，不等于旧版“总是同步返回”。
