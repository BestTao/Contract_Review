from __future__ import annotations

import pytest

pytest.importorskip("langgraph")

from contract_review_app.auth import Identity
from contract_review_app.config import DEFAULT_RULES_DIR
from contract_review_app.review_service import ReviewJobService
from contract_review_agent.graph import ContractReviewAgent


class _ScriptedModel:
    """Scripted tool-calling model: proves the graph follows the LLM's decisions."""

    def __init__(self, responses: list[dict]) -> None:
        self.responses = responses
        self.calls: list[dict] = []

    def complete_chat(self, messages, *, tools=None, tool_choice=None, model=None, max_tokens=None):
        self.calls.append(
            {"messages": [dict(item) for item in messages], "tools": [t["function"]["name"] for t in (tools or [])]}
        )
        return self.responses.pop(0)


def _service(tmp_path) -> ReviewJobService:
    return ReviewJobService(workspace=tmp_path / "ws", rules_dir=DEFAULT_RULES_DIR)


def _tool_call(name: str, arguments: dict, call_id: str = "call_1") -> dict:
    import json
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
            }
        ],
    }


def test_model_decides_to_answer_directly_without_tools(tmp_path) -> None:
    model = _ScriptedModel([
        {"role": "assistant", "content": "你好，我是契察智能体。", "tool_calls": []}
    ])
    agent = ContractReviewAgent(_service(tmp_path), model, identity=Identity("t", "u"))
    state = agent.chat("你好", thread_id="t1")
    assert state["answer"] == "你好，我是契察智能体。"
    assert state["tool_trace"] == []
    assert set(model.calls[0]["tools"]) == {"review_capabilities", "review_contract", "review_result"}
    assert any("你好" in str(m.get("content")) for m in model.calls[0]["messages"])


def test_model_can_choose_review_capabilities_tool(tmp_path) -> None:
    model = _ScriptedModel([
        _tool_call("review_capabilities", {}),
        {"role": "assistant", "content": "支持销售和采购规则。", "tool_calls": []},
    ])
    agent = ContractReviewAgent(_service(tmp_path), model, identity=Identity("t", "u"))
    state = agent.chat("你们能审哪些合同？", thread_id="t2")
    assert state["tool_trace"][0]["name"] == "review_capabilities"
    assert state["answer"] == "支持销售和采购规则。"
    # Second model call must include the tool result in the tool message.
    assert any(m.get("role") == "tool" for m in model.calls[1]["messages"])


def test_model_decides_to_review_uploaded_file(tmp_path) -> None:
    from docx import Document

    contract = tmp_path / "contract.docx"
    doc = Document()
    doc.add_paragraph("销售合同")
    doc.add_paragraph("第一条 合同标的：设备。")
    doc.save(contract)
    model = _ScriptedModel([
        _tool_call("review_contract", {"spec_name": "sales_v6_28_1020"}),
        {"role": "assistant", "content": "已审查完成，结果为待补审。", "tool_calls": []},
    ])
    # Use a combined model: scripted for chat, MockLLMClient for extraction.
    from contract_review_app.mock_llm import MockLLMClient

    class _Combined(_ScriptedModel):
        def __init__(self, responses):
            super().__init__(responses)
            self.mock = MockLLMClient()
        def complete_json(self, prompt, tier="default"):
            return self.mock.complete_json(prompt, tier)
    combined = _Combined(model.responses)
    agent = ContractReviewAgent(_service(tmp_path), combined, identity=Identity("t", "u"))
    state = agent.chat(
        "请审查这份合同", file_paths=[str(contract)], file_names=["contract.docx"], thread_id="t3"
    )
    assert state["summary"]["decision"] == "needs_review"
    assert state["tool_trace"][0]["name"] == "review_contract"
    assert state["job_id"]
