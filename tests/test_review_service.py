from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from docx import Document

from contract_review_app.auth import Identity
from contract_review_app.config import DEFAULT_RULES_DIR, DEFAULT_SPEC_NAME
from contract_review_app.mock_llm import MockLLMClient
from contract_review_app.review_service import ReviewJobService, ServiceError
from contract_review_app.worker import LocalWorker


ALICE = Identity("tenant-a", "alice")


def _make_contract(path: Path) -> None:
    document = Document()
    document.add_heading("销售合同", level=1)
    for text in [
        "合同编号：TEST-001",
        "甲方（买方）：模拟甲方有限公司",
        "乙方（卖方）：模拟乙方有限公司",
        "第一条 合同标的：合同中列明的变压器设备。",
        "第二条 合同金额：人民币100,000元。",
        "第三条 付款方式：合同签订后30日内支付全部款项。",
        "第四条 质量保证：质保期为12个月。",
        "第五条 违约责任：按合同约定承担违约责任。",
    ]:
        document.add_paragraph(text)
    document.save(path)


def _service(workspace: Path) -> ReviewJobService:
    return ReviewJobService(workspace=workspace, rules_dir=DEFAULT_RULES_DIR)


def test_persistent_pipeline_and_html_report(tmp_path: Path) -> None:
    contract = tmp_path / "small_contract.docx"
    _make_contract(contract)
    workspace = tmp_path / "workspace"
    service = _service(workspace)
    started = service.start(
        DEFAULT_SPEC_NAME,
        identity=ALICE,
        file_paths=[contract],
        contract_id="test-sales-001",
    )
    assert started["status"] == "PREPARING"

    final = LocalWorker(service, MockLLMClient()).run_job(
        started["job_id"], identity=ALICE
    )
    assert final["decision"] == "needs_review"
    assert final["score_is_final"] is False
    assert final["fact_gap_count"] > 0

    summary_result = service.result(
        started["job_id"], identity=ALICE, detail="summary"
    )
    summary = summary_result["summary"]
    assert summary["decision"] == "needs_review"
    assert summary["status"] == "PARTIAL_SUCCESS"
    assert summary["reasons"] and "SCORE_NOT_FINAL" in summary["reasons"]
    assert "risk_finding_summary" in summary
    assert "finding_deduction_total" in summary["risk_finding_summary"]
    assert Path(summary["report_path"]).is_file()
    assert Path(summary["html_report_path"]).is_file()
    assert Path(summary["docx_report_path"]).is_file()
    assert Path(summary["pdf_report_path"]).is_file()
    assert Path(summary["pdf_report_path"]).stat().st_size > 1000
    report = Path(summary["report_path"]).read_text(encoding="utf-8")
    assert "合同审查报告" in report and "规则引擎明细" in report
    html = Path(summary["html_report_path"]).read_text(encoding="utf-8")
    assert "<!doctype html>" in html and "待补审" in html

    full = service.result(started["job_id"], identity=ALICE, detail="full")
    assert full["result"]["summary"]["fact_gap_count"] > 0
    assert full["result"]["summary"]["decision"] == "needs_review"
    sections = service.result(
        started["job_id"],
        identity=ALICE,
        detail="section",
        section="subcheck_appendix",
        limit=0,
    )
    assert sections["total"] >= 53
    assert sum(row["row_type"] == "subcheck" for row in sections["items"]) == 53
    risk = service.result(
        started["job_id"], identity=ALICE, detail="section", section="risk_findings"
    )
    assert risk["total"] == 0

    # A fresh service instance must still see the persisted job/result.
    reopened = _service(workspace)
    persisted = reopened.result(started["job_id"], identity=ALICE, detail="summary")
    assert persisted["summary"]["decision"] == "needs_review"


def test_tenant_isolation_and_resume(tmp_path: Path) -> None:
    contract = tmp_path / "small_contract.docx"
    _make_contract(contract)
    workspace = tmp_path / "workspace"
    service = _service(workspace)
    started = service.start(
        DEFAULT_SPEC_NAME, identity=ALICE, file_paths=[contract]
    )
    job_id = started["job_id"]

    with pytest.raises(ServiceError) as excinfo:
        service.result(job_id, identity=Identity("tenant-b", "bob"))
    assert excinfo.value.code == 42007

    first = service.next_task(job_id, identity=ALICE)
    assert first["type"] == "manifest"
    answer = MockLLMClient().complete_json(json.dumps(first["payload"]["task"]))
    service.submit(
        job_id,
        first["task_id"],
        {"metadata_results": [answer]},
        identity=ALICE,
    )

    # Simulate a restart before extraction planning: a new service sees the
    # persisted manifest result and creates the remaining tasks.
    reopened = _service(workspace)
    second = reopened.next_task(job_id, identity=ALICE)
    assert second["type"] == "extraction"
    final = LocalWorker(reopened, MockLLMClient()).run_job(job_id, identity=ALICE)
    assert final["decision"] == "needs_review"


def test_lease_reissue_idempotent_submit_and_conflict(tmp_path: Path) -> None:
    contract = tmp_path / "small_contract.docx"
    _make_contract(contract)
    service = _service(tmp_path / "workspace")
    started = service.start(
        DEFAULT_SPEC_NAME, identity=ALICE, file_paths=[contract]
    )
    job_id = started["job_id"]
    first = service.next_task(job_id, identity=ALICE)
    second = service.next_task(job_id, identity=ALICE)
    assert first["task_id"] == second["task_id"]
    assert second["reissued"] is True

    answer = MockLLMClient().complete_json(json.dumps(first["payload"]["task"]))
    wrapped = {"metadata_results": [answer]}
    one = service.submit(job_id, first["task_id"], wrapped, identity=ALICE)
    assert one["idempotent"] is False
    two = service.submit(job_id, first["task_id"], wrapped, identity=ALICE)
    assert two["idempotent"] is True

    changed = {"metadata_results": [dict(answer, title="different")]}
    with pytest.raises(ServiceError) as excinfo:
        service.submit(job_id, first["task_id"], changed, identity=ALICE)
    assert excinfo.value.code == 42007


def test_markdown_document_mode(tmp_path: Path) -> None:
    service = _service(tmp_path / "workspace")
    started = service.start(
        DEFAULT_SPEC_NAME,
        identity=ALICE,
        documents=[
            {
                "file_name": "sample.md",
                "markdown": "# 销售合同\n\n第一条 合同标的：设备。\n\n第二条 合同金额：100,000元。",
            }
        ],
    )
    final = LocalWorker(service, MockLLMClient()).run_job(
        started["job_id"], identity=ALICE
    )
    assert final["decision"] == "needs_review"
    assert Path(final["report_path"]).is_file()


def _next_extraction_task(service: ReviewJobService, job_id: str) -> dict:
    manifest = service.next_task(job_id, identity=ALICE)
    assert manifest["type"] == "manifest"
    answer = MockLLMClient().complete_json(json.dumps(manifest["payload"]["task"]))
    service.submit(
        job_id,
        manifest["task_id"],
        {"metadata_results": [answer]},
        identity=ALICE,
    )
    extraction = service.next_task(job_id, identity=ALICE)
    assert extraction["type"] == "extraction"
    return extraction


def test_strict_submit_validation_returns_errors_and_keeps_task_open(
    tmp_path: Path,
) -> None:
    contract = tmp_path / "small_contract.docx"
    _make_contract(contract)
    service = _service(tmp_path / "workspace")
    started = service.start(DEFAULT_SPEC_NAME, identity=ALICE, file_paths=[contract])
    job_id = started["job_id"]
    task = _next_extraction_task(service, job_id)
    payload = task["payload"]["task"]
    mapping = payload["review_spec"]["fact_path_subcheck_ids"]
    fact_path = next(iter(mapping))
    document = payload["documents"][0]
    block = document["blocks"][0]
    bad_result = {
        "task_id": payload["task_id"],
        "domain": payload["domain"],
        "facts": {},
        "signals": {},
        "extracted_fields": {},
        "evidence": [
            {
                "fact_path": fact_path,
                "document_id": document["document_id"],
                "block_id": block["block_id"],
                "quote": "这段引文不在合同原文中",
                "subcheck_ids": [mapping[fact_path][0]],
            }
        ],
    }
    with pytest.raises(ServiceError) as excinfo:
        service.submit(job_id, task["task_id"], bad_result, identity=ALICE)
    assert excinfo.value.code == 42006
    codes = {item["code"] for item in excinfo.value.details["errors"]}
    assert "EVIDENCE_QUOTE_MISMATCH" in codes
    assert service.store.get_task(job_id, task["task_id"])["status"] == "IN_FLIGHT"

    corrected = dict(bad_result, evidence=[])
    accepted = service.submit(job_id, task["task_id"], corrected, identity=ALICE)
    assert accepted["accepted"] is True


def test_expired_job_cleanup_removes_db_and_directory(tmp_path: Path) -> None:
    contract = tmp_path / "small_contract.docx"
    _make_contract(contract)
    workspace = tmp_path / "workspace"
    service = ReviewJobService(
        workspace=workspace,
        rules_dir=DEFAULT_RULES_DIR,
        ttl_seconds=0.01,
    )
    started = service.start(DEFAULT_SPEC_NAME, identity=ALICE, file_paths=[contract])
    job_dir = workspace / "jobs" / started["job_id"]
    assert job_dir.is_dir()
    removed = service.cleanup_expired(now=time.time() + 60)
    assert removed["removed_count"] == 1
    assert service.store.get_job(started["job_id"]) is None
    assert not job_dir.exists()


def test_async_prepare_and_finalize_complete_in_background(tmp_path: Path) -> None:
    contract = tmp_path / "small_contract.docx"
    _make_contract(contract)
    service = ReviewJobService(
        workspace=tmp_path / "workspace",
        rules_dir=DEFAULT_RULES_DIR,
        async_prepare=True,
        async_finalize=True,
    )
    started = service.start(DEFAULT_SPEC_NAME, identity=ALICE, file_paths=[contract])
    job_id = started["job_id"]
    first = None
    for _ in range(200):
        first = service.next_task(job_id, identity=ALICE)
        if first["type"] != "waiting":
            break
        time.sleep(0.05)
    assert first is not None and first["type"] == "manifest"

    LocalWorker(service, MockLLMClient()).run_job(job_id, identity=ALICE)
    final = None
    for _ in range(200):
        final = service.result(job_id, identity=ALICE, detail="summary")
        if final.get("ready", True) is not False:
            break
        time.sleep(0.05)
    assert final is not None and final.get("summary", {}).get("decision") == "needs_review"


def test_failed_job_result_is_an_error_not_ready(tmp_path: Path) -> None:
    service = _service(tmp_path / "workspace")
    started = service.start(
        DEFAULT_SPEC_NAME,
        identity=ALICE,
        documents=[{"file_name": "a.md", "markdown": "第一条 合同标的：设备。"}],
    )
    service.store.update_job(
        started["job_id"],
        status="FAILED",
        stage="FAILED",
        error={"code": 50000, "message": "synthetic failure"},
    )
    result = service.result(started["job_id"], identity=ALICE)
    assert result["ok"] is False
    assert result["status"] == "FAILED"
    assert result["message"] == "synthetic failure"


def test_retry_task_resets_a_completed_extraction_task(tmp_path: Path) -> None:
    contract = tmp_path / "small_contract.docx"
    _make_contract(contract)
    service = _service(tmp_path / "workspace")
    started = service.start(DEFAULT_SPEC_NAME, identity=ALICE, file_paths=[contract])
    job_id = started["job_id"]
    task = _next_extraction_task(service, job_id)
    payload = task["payload"]["task"]
    valid = {
        "task_id": payload["task_id"],
        "domain": payload["domain"],
        "facts": {},
        "signals": {},
        "extracted_fields": {},
        "evidence": [],
    }
    service.submit(job_id, task["task_id"], valid, identity=ALICE)
    assert service.store.get_task(job_id, task["task_id"])["status"] == "DONE"
    retried = service.retry_tasks(job_id, [task["task_id"]], identity=ALICE)
    assert retried["reset_count"] == 1
    assert service.store.get_task(job_id, task["task_id"])["status"] == "PENDING"
    again = service.next_task(job_id, identity=ALICE)
    assert again["task_id"] == task["task_id"]
