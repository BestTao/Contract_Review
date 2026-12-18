# Architecture

## Components

```text
Optional LangGraph agent (src/contract_review_agent/)
        │ ReviewGateway
CLI / local UI / MCP client
        │  Bearer token (tenant, user)
        ▼
web.py ── HTTP /api/* + POST /mcp + static UI
        │  ContextVar identity
        ▼
mcp_server.py ── seven tools
        │
        ▼
ReviewJobService
  ├── ReviewStore (SQLite: jobs, tasks, leases, idempotency)
  ├── input normalization: local files / markdown documents / public URLs
  ├── recovered review core (contract_mcp)
  │     - document -> Markdown + blocks
  │     - context / manifest / extraction plan
  │     - evidence normalization, fact merge
  │     - deterministic scoring, sensitive-word scan
  ├── gate decision
  ├── Markdown + standalone HTML/Word/PDF report
  └── LocalWorker -> external OpenAI-compatible LLM
```

The external LLM only receives task payloads produced by the review core and
returns metadata/facts. It cannot set a score or decision. The worker is a
deterministic loop, not an autonomous agent.

The optional `contract_review_agent` package is a separate LangGraph-backed
conversational adapter. It is a real LLM tool-calling loop: the model receives
the MCP tool schemas, decides whether to answer or call `review_capabilities`,
`review_contract`, or `review_result`, and sees each tool result before its
next decision. It stores only the returned summary/risk findings and uses
`MemorySaver` for in-process thread state. Without `[agent]` installed this
package is not imported by the core service or the skill.

## Seven-tool state machine

1. `review_start`: validate rule and input mode; persist inputs and job in
   `PREPARING`. In the HTTP server the service uses a background prepare thread;
   CLI/worker mode keeps the simpler synchronous path.
2. `review_next_task`: returns `waiting` while background preparation runs;
   otherwise parses documents, builds context and creates manifest tasks on the
   first call. Return one task under a lease. After all manifest results are
   submitted, assemble the manifest and create extraction tasks.
3. `review_submit`: validate the result shape and task identity, then persist it.
   Same task/same result is idempotent; a different result conflicts. Extraction
   evidence is checked against the stored context: block/document ids, verbatim
   quote substring, requested fact_path, and subcheck_ids mapping. All errors are
   returned together; rejected submissions do not complete the task.
4. `review_next_task`: when no non-done task remains, return `type=done`.
5. `review_finalize`: assemble facts, score, scan sensitive words, compute gate,
   render Markdown/HTML/Word/PDF, persist DONE. In the HTTP server it can run in the
   background and return `FINALIZING`; `wait_seconds` controls how long the
   caller waits before polling `review_result`.
6. `review_result`: read summary/full/section from the persisted result, including
   risk_findings, full subcheck appendix, risk_finding_summary reconciliation,
   contract metadata, warning details, sensitive-hit detail and cleanup hints.
7. `review_contract`: deprecated one-step compatibility path using the same
   state machine and configured LLM. It accepts the old file_url/file_base64/
   file_path arguments; `wait_seconds=0` returns a job id while a background
   worker runs, otherwise it waits up to the requested limit.

`review_retry` is not an MCP tool. Operators can call
`ReviewJobService.retry_tasks(job_id, task_ids, identity)` or the CLI
`contract_review_app retry --job-id ... --task-id ...` to reset selected
extraction tasks while the job is `RUNNING`; the normal next/submit loop then
re-executes only those shards.

States: `PREPARING`, `RUNNING`, `FINALIZING`, `DONE`, `FAILED`. Task states:
`PENDING`, `IN_FLIGHT`, `DONE`.

## What was borrowed from the original design

The original project used a file-backed job directory, task leases, a fixed
tool flow, a platform-identity check, and Markdown reports. This starter keeps
those ideas but uses:

- SQLite transactions instead of per-job JSON files for the durable job/task
  queue and leases;
- token-to-tenant/user mapping instead of a platform-specific identity JWT;
- a local HTML workbench and standalone HTML reports;
- a generic JSON-RPC HTTP endpoint instead of a platform-specific SSE transport.

The original service did not contain a relational database, a standalone web
front end or HTML report generator in the review service. The small SQLite/UI/
HTML layer is therefore a new, portable addition, not a copied feature claim.

## Gate rules

- Any veto -> `rejected_by_rules`.
- `score_is_final=false`, uncertain subchecks, fact gaps, sensitive-word scan
  incomplete, or sensitive hits -> `needs_review`.
- Otherwise -> `rule_check_cleared` (rule-level pre-screen only; legal review
  remains required).

The raw score remains available as a detail field. When `score_is_final=false`,
the report wrapper explicitly marks it as a candidate score and never uses it as
a pass conclusion.

## Persistence and resume

- Database: `<workspace>/review.sqlite3` with WAL mode.
- Jobs are isolated by `(tenant_id, owner_id)`.
- `review_next_task` claims with `BEGIN IMMEDIATE`; an active lease returns the
  same task; an expired lease can be claimed again.
- `review_submit` stores a canonical result hash and is idempotent.
- Expired jobs are removed by `cleanup_expired`; the server runs a periodic
  cleanup thread and CLI exposes `contract_review_app cleanup`. It deletes the
  DB rows, job directory, and job-scoped context/manifest/facts/result/report
  directories.
- Inputs, model responses, context/manifest/facts/results and reports remain on
  disk under `<workspace>/jobs/<job_id>/`; DB state points to them.
- `python -m contract_review_app worker --job-id <id>` resumes a job using the
  configured external LLM. The caller identity must match the job owner.

## Deliberate boundaries

- No OCR engine, external-data SDK or credential is bundled. An optional generic
  HTTP OCR gateway can be configured (`CONTRACT_REVIEW_OCR_URL`), or external OCR
  can submit Markdown via `documents`; external facts use `external_facts`.
- No distributed queue or external message broker; SQLite leases are sufficient
  for a single-host starter and allow multiple worker processes.
- Optional rate limiting and TLS termination are built in; SSO/OIDC, audit
  logs, admin console, backup automation and high availability are not.
- No real LLM/OCR/provider call was made during repository verification.
- The LangGraph adapter is a bounded tool-calling loop (begin/agent/tools/finish,
  max 8 tool steps); it cannot access arbitrary files or mutate scores and its
  chat state is in-memory.
