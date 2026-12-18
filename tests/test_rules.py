import json
from pathlib import Path

from contract_mcp.review_spec import summarize_review_spec, validate_review_spec


ROOT = Path(__file__).resolve().parents[1]


def test_bundled_rules_are_valid() -> None:
    files = sorted((ROOT / "rules").glob("*.json"))
    assert {path.name for path in files} == {
        "purchase_v6_26.json",
        "sales_v6_28_1020.json",
    }
    for path in files:
        spec = json.loads(path.read_text(encoding="utf-8-sig"))
        validate_review_spec(spec)
        summary = summarize_review_spec(spec)
        assert summary["spec_name"] == spec["spec_name"]
        assert summary["total_score"] == spec["total_score"]


def test_latest_sales_rule_has_expected_shape() -> None:
    path = ROOT / "rules" / "sales_v6_28_1020.json"
    spec = json.loads(path.read_text(encoding="utf-8-sig"))
    assert spec["status"] == "draft"
    assert spec["total_score"] == 100
    assert spec["policies"]["uncertain_default"] == "no_deduction_no_veto"
    assert "sales_v6_28_1020" == spec["spec_name"]
