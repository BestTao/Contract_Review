# Verification record

Date: 2026-12-18  
Environment: Windows, Python 3.13.5, project-local virtualenv on D:.

## Commands run

1. `python -m pip install -e ".[dev,agent]"` — succeeded in `.venv` on D:.
2. `python -m pytest -q` — **35 passed** (one non-failing `fitz` deprecation warning).
3. `python -m contract_review_app rules` — listed:
   - `sales_v6_28_1020`
   - `purchase_v6_26`
4. `python -m contract_review_app review examples\demo_sales_contract.docx --spec sales_v6_28_1020 --mock-llm --quiet`
   — exit 0, generated SQLite-backed job, Markdown report and HTML report.
   The deliberate empty-fact Mock produced:
   - `decision=needs_review`
   - `score_is_final=false`
   - `status=PARTIAL_SUCCESS`
   - `uncertain_count=44`, `fact_gap_count=49`, `veto_count=0`
   - reasons: `SCORE_NOT_FINAL`, `UNCERTAIN_SUBCHECKS`, `FACT_GAPS`,
     `SENSITIVE_WORD_SCAN_INCOMPLETE`
5. The test suite covers:
   - two rule JSON files;
   - LLM JSON parsing, settings, fake HTTP session model routing/auth header/
     `response_format` fallback;
   - configurable sensitive-word file catalog;
   - seven MCP tools, start/next and deprecated synchronous `review_contract`;
   - SQLite persistence across a fresh service instance;
   - lease reissue, idempotent submit, conflicting submit rejection;
   - tenant isolation;
   - strict submit validation returning multiple errors without closing the task;
   - derived risk findings, full appendix and item-level reconciliation fields;
   - TTL cleanup removing the DB row and job directory;
   - async background prepare/finalize;
   - failed jobs return an explicit error rather than a polling `ready:false`;
   - retry reset of an extraction task;
   - Word/PDF report export;
   - browser Base64 upload + asynchronous review polling;
   - optional OCR provider integration on an image input (fake provider);
   - multipart OCR adapter request and `results[file].md_content` parsing;
   - optional external-facts provider after manifest assembly (fake provider);
   - LLM-driven tool-calling graph: direct answer without tools, model-chosen
     `review_capabilities`, model-chosen `review_contract` with uploaded file,
     tool result fed back to the model, and bounded max tool steps;
   - optional LangGraph CLI smoke with mock LLM;
   - agent dialogue text call keeps the system prompt and does not use JSON mode;
   - live chat endpoint upload -> LangGraph agent -> report endpoint (mock LLM);
   - “契察智能体” page brand, avatar image route and JS syntax check (separate Node `--check`).
   - general chat without files, multi-turn history retention, and the boundary that contract
     conclusions are still based on review results;
   - live tool-calling smoke on the internal OpenAI-compatible model: greeting answered
     without tools, capability question selected `review_capabilities`, uploaded contract
     selected `review_contract` (decision `needs_review`), follow-up questions answered from
     the recorded review context without re-running the review.
   - real loopback OpenAI-compatible HTTP endpoint through the full worker path;
   - async HTTP `/api/review` with Mock LLM;
   - Markdown-document input mode;
   - loopback HTTP UI/API auth and MCP initialize.

## Not tested

- Automated tests use fake providers only. A separate live connectivity check
  was performed manually; no endpoint, model name, credential or test output
  from that check is stored in this repository.
- No production-scale concurrency/performance or TLS deployment was tested.
- Passing tests proves plumbing, persistence and gate behavior, not semantic
  recall of a particular model.
- A manual check with the official MCP Python client also succeeded for
  `initialize`, `list_tools` (7 tools), and `call_tool(review_capabilities)`.
