import calendar
from datetime import date, datetime
import math
from typing import Any

from contract_mcp.errors import ValidationError


ERP_PAYMENT_HISTORY_SOURCE = "erp_payment_history"
AVAILABLE_EXTERNAL_STATUSES = {"verified", "cached"}
REVIEW_EXTERNAL_SOURCES = frozenset(
    {
        "business_registry",
        "financial_risk",
        "enforcement_records",
        "dishonesty_records",
        "judgments",
        "administrative_penalties",
        "sensitive_word_review",
    }
)
# Backward-compatible alias for callers that imported the earlier internal name.
PURCHASE_EXTERNAL_SOURCES = REVIEW_EXTERNAL_SOURCES
NORMALIZED_EXTERNAL_STATUSES = AVAILABLE_EXTERNAL_STATUSES | {"unavailable"}
BUSINESS_REGISTRATION_TIERS = frozenset({"normal", "revoked"})
FINANCIAL_RISK_TIERS = frozenset({"normal", "historical", "current"})
ENFORCEMENT_TIERS = frozenset({"none", "historical", "current"})
ENFORCEMENT_RECORD_STATUSES = frozenset({"historical", "current"})
LITIGATION_TIERS = frozenset({"none", "P1", "P2", "fallback"})
JUDGMENT_DATE_BASES = frozenset({"filing", "submission"})
EXTERNAL_FACT_STATUSES = frozenset({"verified", "cached", "unavailable"})


def normalize_external_facts(value: Any, allow_partial: bool = False) -> dict[str, Any]:
    """Normalize caller-provided external facts before they enter review-facts.json.

    The ERP payment-history source deliberately accepts the response shape supplied by
    the caller. The review service does not issue an ERP request itself.
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValidationError("external_facts must be an object.")

    normalized = dict(value)
    payment_history = value.get(ERP_PAYMENT_HISTORY_SOURCE)
    if payment_history is not None:
        try:
            normalized[ERP_PAYMENT_HISTORY_SOURCE] = _normalize_erp_payment_history(
                payment_history
            )
        except ValidationError as exc:
            if not allow_partial:
                raise
            normalized[ERP_PAYMENT_HISTORY_SOURCE] = {
                "status": "invalid",
                "source": "caller_input",
                "message": str(exc),
                "data": None,
                "facts": {},
            }
    for source_name in REVIEW_EXTERNAL_SOURCES:
        source = value.get(source_name)
        if source is None:
            continue
        try:
            normalized[source_name] = _normalize_external_envelope(source_name, source)
        except ValidationError as exc:
            if not allow_partial:
                raise
            normalized[source_name] = {
                "status": "invalid",
                "source": "caller_input",
                "message": str(exc),
                "data": None,
                "facts": {},
            }
    return normalized


def _normalize_external_envelope(source_name: str, value: Any) -> dict[str, Any]:
    name = f"external_facts.{source_name}"
    if not isinstance(value, dict):
        raise ValidationError(f"{name} must be an object.")
    status = _non_empty_string(value.get("status"), f"{name}.status")
    if status not in EXTERNAL_FACT_STATUSES:
        raise ValidationError(
            f"{name}.status must be one of {sorted(EXTERNAL_FACT_STATUSES)}."
        )
    if "facts" not in value:
        raise ValidationError(f"{name}.facts is required.")
    facts = value["facts"]
    if not isinstance(facts, dict):
        raise ValidationError(f"{name}.facts must be an object.")
    if "source" not in value:
        raise ValidationError(f"{name}.source is required.")
    source = _non_empty_string(value["source"], f"{name}.source")
    message = _optional_string(value.get("message"), f"{name}.message")
    if "data" not in value:
        raise ValidationError(f"{name}.data is required.")
    data = value["data"]
    if status == "unavailable":
        if facts:
            raise ValidationError(f"{name}.facts must be empty when status is unavailable.")
        if not message:
            raise ValidationError(f"{name}.message is required when status is unavailable.")
        if data is not None and not isinstance(data, (dict, list)):
            raise ValidationError(
                f"{name}.data must be an object, array, or null when status is unavailable."
            )
    elif status == "cached" and not message:
        raise ValidationError(f"{name}.message must explain cache use when status is cached.")
    else:
        _validate_external_fact_values(source_name, facts)
        _validate_external_source_data(source_name, facts, data, name)
    return {
        "status": status,
        "source": source,
        "message": message,
        "data": data,
        "facts": dict(facts),
    }


def _validate_external_fact_values(source_name: str, facts: dict[str, Any]) -> None:
    if source_name == "business_registry":
        for field in ("paid_in_capital_cny", "insured_employee_count"):
            value = facts.get(field)
            if value is None:
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
                or (field == "insured_employee_count" and not float(value).is_integer())
            ):
                raise ValidationError(
                    f"external_facts.business_registry.facts.{field} "
                    "must be a non-negative number (integer for employee count)."
                )
        _validate_required_tier(
            facts,
            "registration_tier",
            BUSINESS_REGISTRATION_TIERS,
            "external_facts.business_registry.facts.registration_tier",
        )
        return
    if source_name == "financial_risk":
        _validate_required_tier(
            facts,
            "tier",
            FINANCIAL_RISK_TIERS,
            "external_facts.financial_risk.facts.tier",
        )
        return
    if source_name == "enforcement_records":
        _validate_required_tier(
            facts,
            "tier",
            ENFORCEMENT_TIERS,
            "external_facts.enforcement_records.facts.tier",
        )
        return
    if source_name == "dishonesty_records":
        hit = facts.get("hit")
        if not isinstance(hit, bool):
            raise ValidationError(
                "external_facts.dishonesty_records.facts.hit must be a boolean."
            )
        return
    if source_name == "judgments":
        _validate_required_tier(
            facts,
            "litigation_tier",
            LITIGATION_TIERS,
            "external_facts.judgments.facts.litigation_tier",
        )


def _validate_external_source_data(
    source_name: str,
    facts: dict[str, Any],
    data: Any,
    name: str,
) -> None:
    if source_name not in {
        "enforcement_records",
        "dishonesty_records",
        "judgments",
    }:
        return
    if not isinstance(data, dict):
        raise ValidationError(f"{name}.data must be an object for M4 sources.")
    _validate_checked_at(data.get("checked_at"), f"{name}.data.checked_at")
    page_complete = data.get("page_complete")
    if page_complete is not True:
        raise ValidationError(
            f"{name}.data.page_complete must be true for a usable external fact."
        )
    records = data.get("records")
    if not isinstance(records, list):
        raise ValidationError(f"{name}.data.records must be an array.")
    if source_name == "enforcement_records":
        _validate_enforcement_records(records, name)
        _validate_enforcement_consistency(facts["tier"], records, name)
    elif source_name == "dishonesty_records":
        _validate_dishonesty_records(records, name)
        _validate_dishonesty_consistency(facts["hit"], records, name)
    elif source_name == "judgments":
        _validate_judgment_records(
            records,
            name,
            require_complete_classification=facts["litigation_tier"] == "P2",
        )

    if source_name == "judgments":
        for field in ("unique_case_count_3y", "unique_case_count_5y"):
            value = data.get(field)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValidationError(f"{name}.data.{field} must be a non-negative integer.")
        decision_basis = data.get("decision_basis")
        if not isinstance(decision_basis, list) or any(
            not isinstance(item, str) or not item.strip() for item in decision_basis
        ):
            raise ValidationError(f"{name}.data.decision_basis must be a string array.")
        _validate_judgment_consistency(
            facts["litigation_tier"],
            records,
            data["unique_case_count_3y"],
            data["unique_case_count_5y"],
            name,
        )


def _validate_enforcement_records(records: list[Any], name: str) -> None:
    required = (
        "case_number",
        "filing_date",
        "status_raw",
        "status_normalized",
        "amount_raw",
        "amount_cny",
    )
    for index, record in enumerate(records):
        record_name = f"{name}.data.records[{index}]"
        _require_record_object(record, record_name, required)
        _validate_iso_date(record["filing_date"], f"{record_name}.filing_date")
        _validate_non_negative_number(record["amount_cny"], f"{record_name}.amount_cny")
        status = _non_empty_string(
            record["status_normalized"], f"{record_name}.status_normalized"
        )
        if status not in ENFORCEMENT_RECORD_STATUSES:
            raise ValidationError(
                f"{record_name}.status_normalized must be one of "
                f"{sorted(ENFORCEMENT_RECORD_STATUSES)}."
            )


def _validate_enforcement_consistency(
    tier: str, records: list[Any], name: str
) -> None:
    statuses = [record["status_normalized"] for record in records]
    if tier == "none" and records:
        raise ValidationError(f"{name}.data.records must be empty when facts.tier is none.")
    if tier == "historical":
        if not records or any(status != "historical" for status in statuses):
            raise ValidationError(
                f"{name}.facts.tier historical requires only historical records."
            )
    if tier == "current" and "current" not in statuses:
        raise ValidationError(
            f"{name}.facts.tier current requires at least one current record."
        )


def _validate_dishonesty_records(records: list[Any], name: str) -> None:
    required = ("case_number", "publish_date", "status_raw", "active")
    for index, record in enumerate(records):
        record_name = f"{name}.data.records[{index}]"
        _require_record_object(record, record_name, required)
        _validate_iso_date(record["publish_date"], f"{record_name}.publish_date")
        if not isinstance(record["active"], bool):
            raise ValidationError(f"{record_name}.active must be a boolean.")


def _validate_dishonesty_consistency(
    hit: bool, records: list[Any], name: str
) -> None:
    has_active_record = any(record["active"] for record in records)
    if hit and not has_active_record:
        raise ValidationError(
            f"{name}.facts.hit true requires at least one active record."
        )
    if not hit and has_active_record:
        raise ValidationError(
            f"{name}.facts.hit false is inconsistent with an active record."
        )


def _validate_judgment_records(
    records: list[Any],
    name: str,
    require_complete_classification: bool,
) -> None:
    required = (
        "document_id",
        "case_number",
        "case_date",
        "date_basis",
        "case_cause",
        "party_role",
        "document_type",
        "amount_raw",
        "close_basis",
        "major_keyword_hits",
    )
    for index, record in enumerate(records):
        record_name = f"{name}.data.records[{index}]"
        _require_record_object(record, record_name, required)
        _validate_iso_date(record["case_date"], f"{record_name}.case_date")
        date_basis = _non_empty_string(
            record["date_basis"], f"{record_name}.date_basis"
        )
        if date_basis not in JUDGMENT_DATE_BASES:
            raise ValidationError(
                f"{record_name}.date_basis must be one of {sorted(JUDGMENT_DATE_BASES)}."
            )
        major_keyword_hits = record["major_keyword_hits"]
        if not isinstance(major_keyword_hits, list) or any(
            not isinstance(item, str) or not item.strip()
            for item in major_keyword_hits
        ):
            raise ValidationError(
                f"{record_name}.major_keyword_hits must be a string array."
            )
        amount_cny = record.get("amount_cny")
        if amount_cny is not None:
            _validate_non_negative_number(amount_cny, f"{record_name}.amount_cny")
        closed = record.get("closed")
        if closed is not None and not isinstance(closed, bool):
            raise ValidationError(f"{record_name}.closed must be a boolean or null.")
        if require_complete_classification:
            if amount_cny is None:
                raise ValidationError(
                    f"{record_name}.amount_cny is required for litigation tier P2."
                )
            if closed is not True:
                raise ValidationError(
                    f"{record_name}.closed must be true for litigation tier P2."
                )
            if major_keyword_hits:
                raise ValidationError(
                    f"{record_name}.major_keyword_hits must be empty for litigation tier P2."
                )


def _validate_judgment_consistency(
    tier: str,
    records: list[Any],
    count_3y: int,
    count_5y: int,
    name: str,
) -> None:
    if count_3y > count_5y:
        raise ValidationError(
            f"{name}.data.unique_case_count_3y cannot exceed unique_case_count_5y."
        )
    if tier == "none" and (count_3y != 0 or count_5y != 0):
        raise ValidationError(
            f"{name}.facts.litigation_tier none requires zero case counts."
        )
    if tier == "none" and records:
        raise ValidationError(
            f"{name}.data.records must be empty when facts.litigation_tier is none."
        )
    frequency_p1 = tier == "P1" and (count_3y >= 3 or count_5y >= 5)
    if tier != "none" and count_5y == 0:
        raise ValidationError(
            f"{name}.facts.litigation_tier {tier} requires a recent case record."
        )
    if tier != "none" and not records and not frequency_p1:
        raise ValidationError(
            f"{name}.facts.litigation_tier {tier} requires supporting records."
        )


def _require_record_object(
    value: Any, name: str, required_fields: tuple[str, ...]
) -> None:
    if not isinstance(value, dict):
        raise ValidationError(f"{name} must be an object.")
    for field in required_fields:
        if field not in value:
            raise ValidationError(f"{name}.{field} is required.")
    string_fields = {
        "execution_id",
        "case_number",
        "filing_date",
        "status_raw",
        "status_normalized",
        "amount_raw",
        "publish_date",
        "document_id",
        "case_date",
        "date_basis",
        "case_cause",
        "party_role",
        "document_type",
        "close_basis",
    }
    for field in required_fields:
        if field in string_fields:
            _non_empty_string(value[field], f"{name}.{field}")


def _validate_iso_date(value: Any, name: str) -> None:
    raw = _non_empty_string(value, name)
    try:
        date.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError(f"{name} must use YYYY-MM-DD format.") from exc


def _validate_non_negative_number(value: Any, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{name} must be a non-negative number.")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValidationError(f"{name} must be a non-negative number.")
    if value < 0:
        raise ValidationError(f"{name} must be a non-negative number.")


def _validate_checked_at(value: Any, name: str) -> None:
    raw = _non_empty_string(value, name)
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationError(f"{name} must be an ISO 8601 datetime with timezone.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValidationError(f"{name} must include a timezone offset.")


def _validate_required_tier(
    facts: dict[str, Any],
    field_name: str,
    allowed_values: frozenset[str],
    name: str,
) -> None:
    value = facts.get(field_name)
    if value is None:
        raise ValidationError(f"{name} is required.")
    _validate_optional_tier(facts, field_name, allowed_values, name)


def _validate_optional_tier(
    facts: dict[str, Any],
    field_name: str,
    allowed_values: frozenset[str],
    name: str,
) -> None:
    value = facts.get(field_name)
    if value is None:
        return
    if not isinstance(value, str) or value not in allowed_values:
        raise ValidationError(
            f"{name} must be one of {sorted(allowed_values)}."
        )


def _normalize_erp_payment_history(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError("external_facts.erp_payment_history must be an object.")
    is_success = value.get("IsSuccess")
    if not isinstance(is_success, bool):
        raise ValidationError(
            "external_facts.erp_payment_history.IsSuccess must be a boolean."
        )

    message = _optional_string(value.get("Message"), "erp_payment_history.Message")
    if not is_success:
        return {
            "status": "unavailable",
            "source": "caller_input",
            "message": message,
            "data": None,
            "facts": {},
        }

    data = value.get("Data")
    if not isinstance(data, dict):
        raise ValidationError(
            "external_facts.erp_payment_history.Data must be an object when IsSuccess is true."
        )
    customer_name = _non_empty_string(data.get("customer_name"), "erp_payment_history.Data.customer_name")
    customer_code = _non_empty_string(data.get("customer_code"), "erp_payment_history.Data.customer_code")
    contracts_value = data.get("contracts")
    if not isinstance(contracts_value, list):
        raise ValidationError("erp_payment_history.Data.contracts must be an array.")

    contracts = [
        _normalize_contract(contract, index)
        for index, contract in enumerate(contracts_value)
    ]
    as_of_date = date.today()
    window_start_date = _subtract_calendar_years(as_of_date, 3)
    reviewed_contracts = [
        contract
        for contract in contracts
        if window_start_date <= contract["contract_date_value"] <= as_of_date
    ]
    for contract in contracts:
        contract.pop("contract_date_value", None)
    overdue_count = sum(
        contract["is_ever_overdue"] for contract in reviewed_contracts
    )
    has_outstanding_amount = any(
        contract["overdue_amount"] > 0 for contract in reviewed_contracts
    )
    customer_type = "old" if contracts else "new"
    tier = (
        _payment_history_tier(overdue_count, has_outstanding_amount)
        if customer_type == "old"
        else None
    )
    return {
        "status": "verified",
        "source": "caller_input",
        "message": message,
        "data": {
            "customer_name": customer_name,
            "customer_code": customer_code,
            "contracts": reviewed_contracts,
            "as_of_date": as_of_date.isoformat(),
            "window_start_date": window_start_date.isoformat(),
            "excluded_contract_count": len(contracts) - len(reviewed_contracts),
        },
        "facts": {
            "customer_type": customer_type,
            "contract_count": len(reviewed_contracts),
            "overdue_count": overdue_count,
            "has_outstanding_amount": has_outstanding_amount,
            "tier": tier,
        },
    }


def _normalize_contract(value: Any, index: int) -> dict[str, Any]:
    name = f"erp_payment_history.Data.contracts[{index}]"
    if not isinstance(value, dict):
        raise ValidationError(f"{name} must be an object.")
    contract_date = _contract_date(value.get("contract_date"), f"{name}.contract_date")
    return {
        "contract_no": _non_empty_string(value.get("contract_no"), f"{name}.contract_no"),
        "contract_date": _non_empty_string(value.get("contract_date"), f"{name}.contract_date"),
        "contract_date_value": contract_date,
        "contract_amount": _non_negative_number(value.get("contract_amount"), f"{name}.contract_amount"),
        "paid_amount": _non_negative_number(value.get("paid_amount"), f"{name}.paid_amount"),
        "is_ever_overdue": _boolean(value.get("is_ever_overdue"), f"{name}.is_ever_overdue"),
        "overdue_amount": _non_negative_number(value.get("overdue_amount"), f"{name}.overdue_amount"),
    }


def _contract_date(value: Any, name: str) -> date:
    raw_value = _non_empty_string(value, name)
    try:
        return datetime.fromisoformat(raw_value.replace("Z", "+00:00")).date()
    except ValueError as exc:
        raise ValidationError(f"{name} must be an ISO 8601 date or datetime.") from exc


def _subtract_calendar_years(value: date, years: int) -> date:
    target_year = value.year - years
    target_day = min(value.day, calendar.monthrange(target_year, value.month)[1])
    return value.replace(year=target_year, day=target_day)


def _payment_history_tier(overdue_count: int, has_outstanding_amount: bool) -> str:
    if overdue_count >= 2 or has_outstanding_amount:
        return "S3"
    if overdue_count == 1:
        return "S2"
    return "S1"


def _boolean(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    raise ValidationError(f"{name} must be a boolean or the string true/false.")


def _non_negative_number(value: Any, name: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValidationError(f"{name} must be a non-negative number.")
    return value


def _non_empty_string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string.")
    return value.strip()


def _optional_string(value: Any, name: str) -> str | None:
    if value is None:
        return None
    return _non_empty_string(value, name)
