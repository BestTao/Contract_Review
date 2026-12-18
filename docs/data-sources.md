# Data-source interfaces

All source-specific values are supplied by the deployment. No credential or
company dataset is checked into this repository.

## 1. LLM endpoint

Environment variables (see `.env.example`):

| Variable | Required | Meaning |
|---|---|---|
| `CONTRACT_REVIEW_LLM_BASE_URL` | yes | e.g. `https://model.example/v1` |
| `CONTRACT_REVIEW_LLM_MODEL` | yes | model for default tasks |
| `CONTRACT_REVIEW_LLM_API_KEY` | depends | sent as `Authorization: Bearer ...`; may be empty for an internal endpoint |
| `CONTRACT_REVIEW_LLM_MODEL_SIMPLE` | no | simple tier override |
| `CONTRACT_REVIEW_LLM_MODEL_COMPLEX` | no | complex tier override |
| `CONTRACT_REVIEW_LLM_TIMEOUT_SECONDS` | no | default 300 |
| `CONTRACT_REVIEW_LLM_MAX_RETRIES` | no | default 1 |
| `CONTRACT_REVIEW_LLM_JSON_MODE` | no | default true; a 400/422 response automatically retries without `response_format` |

The client calls `POST {BASE_URL}/chat/completions` and expects an OpenAI chat
completion whose `choices[0].message.content` is a JSON object. It adds a small
system instruction and sends the core-generated task as the user message.

## 2. Sensitive-word dictionary

Set `CONTRACT_REVIEW_SENSITIVE_WORDS_FILE` to a UTF-8 JSON file:

```json
{
  "terms": [
    {"keyword": "绝对禁止", "risk_type": "forbidden_phrase"},
    {"keyword": "保证收益", "risk_type": "misleading_promise"}
  ]
}
```

A bare array of the same term objects is also accepted. Duplicate keywords are
merged by the core scanner. If the file is absent or the variable is unset, the
scanner reports `UNKNOWN`; the gate then keeps the job in `needs_review`.

Provider code may also construct a catalog object and pass it to
`ReviewJobService(..., sensitive_catalog=...)`; the built-in file loader is
`contract_review_app.sensitive_words.catalog_from_file`.

## 3. External facts

Pass an object as `external_facts` to `review_start` / `review_contract`, or a
JSON file path to the CLI with `--external-facts`. It is validated at
`review_start` and consumed only by the fact assembler. Missing sources are
allowed and remain unresolved.

Optional automatic gateway: set `CONTRACT_REVIEW_EXTERNAL_FACTS_URL` (and
optionally `_API_KEY` / `_TIMEOUT_SECONDS`). After manifest assembly the service
POSTs:

```json
{
  "contract_id": "...",
  "documents": [
    {"file_name": "...", "title": "...", "document_type": "...", "parties": [], "summary": "..."}
  ]
}
```

The gateway must return the same `external_facts` JSON object described below.
Invalid or failed responses are recorded as a warning and leave sources
unresolved; they do not fabricate facts or fail the whole review.

Top-level source names:

- `business_registry`
- `financial_risk`
- `enforcement_records`
- `dishonesty_records`
- `judgments`
- `administrative_penalties`
- `erp_payment_history`

Most registry-style sources use:

```json
{
  "dishonesty_records": {
    "status": "verified",
    "source": "provider-a",
    "facts": {"hit": false},
    "data": {
      "checked_at": "2026-01-01T00:00:00+08:00",
      "page_complete": true,
      "records": []
    }
  }
}
```

Rules of thumb from the core validator:

- `status` is `verified`, `cached`, or `unavailable`.
- `source`, `facts` and `data` keys are required.
- `cached` and `unavailable` need a non-empty `message`; `unavailable` requires
  `facts={}`.
- `business_registry.facts.registration_tier`: `normal|revoked`; optional
  `paid_in_capital_cny` (non-negative number), `insured_employee_count`
  (non-negative integer).
- `financial_risk.facts.tier`: `normal|historical|current`.
- `enforcement_records.facts.tier`: `none|historical|current`; `data` must have
  `checked_at`, `page_complete=true`, `records` with the required case fields.
- `dishonesty_records.facts.hit`: boolean; `data.records` with required case
  fields.
- `judgments.facts.litigation_tier`: `none|P1|P2|fallback`; `data` additionally
  needs `unique_case_count_3y`, `unique_case_count_5y`, `decision_basis`.
- `erp_payment_history` uses `{IsSuccess, Message?, Data}`; when successful,
  `Data` needs `customer_name`, `customer_code`, `contracts` (each contract has
  its required fields). No-data is `contracts=[]`, not a fabricated none-risk.

The authoritative field checks are in `src/contract_mcp/review_external_facts.py`.
An unavailable source is explicitly not equivalent to a clean result.

## 4. OCR

There is no bundled OCR model. Two supported ways:

1. **Optional generic HTTP OCR gateway**: set `CONTRACT_REVIEW_OCR_URL` (and
   optionally `CONTRACT_REVIEW_OCR_API_KEY` / `CONTRACT_REVIEW_OCR_TIMEOUT_SECONDS`).
   For a scanned PDF or image, the service sends multipart form data:

   - `files`: the uploaded file (field name `files`);
   - `return_md=true`;
   - `return_content_list=false`.

   The adapter accepts either JSON `{"markdown": "..."}` or a result envelope
   such as `{"results":{"scan.pdf":{"md_content":"..."}}}`. If OCR fails, the
   job fails explicitly with `42001`; no silent pass is produced. Images are
   accepted for local file paths only when this provider is configured.
2. **Caller-supplied Markdown**: external OCR returns Markdown and the caller
   submits:

```json
{
  "spec_name": "sales_v6_28_1020",
  "documents": [
    {"file_name": "contract.md", "markdown": "# 合同\n\n第一条 ..."}
  ]
}
```

This keeps the OCR boundary explicit. A scanned PDF without a text layer is
rejected with `42001` when no OCR provider is configured, rather than scored silently.

## 5. HTTP file URLs

`file_url` / `file_urls` downloads through the recovered downloader. Configure:

- `CONTRACT_MCP_DOWNLOAD_ALLOWED_HOSTS` (comma-separated host allow-list);
- `CONTRACT_MCP_DOWNLOAD_ALLOW_PRIVATE_NETWORK=false` by default; localhost/private
  targets are refused for SSRF safety;
- size/count limits via `CONTRACT_MCP_DOWNLOAD_*`.

For a local-only deployment, prefer `file_paths` or `documents`.

## 6. API tokens

`CONTRACT_REVIEW_API_TOKENS` is a JSON object mapping opaque token strings to
`{"tenant": "...", "user": "..."}` (or `"tenant:user"`). Tokens are checked on
`/api/*` and `/mcp`; jobs are accessible only to the same tenant and user.

This is a starter-level mapping. For production, replace it with your normal
OIDC/API gateway and keep tokens out of source control.
