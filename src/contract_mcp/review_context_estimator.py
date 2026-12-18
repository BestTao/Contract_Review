from __future__ import annotations

import json
import math
from typing import Any

from contract_mcp.errors import ValidationError


ESTIMATION_METHOD = "utf8_weighted_estimate"
DEFAULT_PLANNING_OPTIONS = {
    "max_input_tokens": 60000,
    "reserved_output_tokens": 8000,
    "max_fact_paths_per_task": 8,
    "max_subchecks_per_task": 10,
    "max_evidence_items_per_fact": 3,
    "target_input_token_ratio": 0.55,
    "reserved_output_token_ratio": 0.25,
    "context_strategy": "auto",
    "max_adjacent_blocks": 2,
}
HARD_LIMITS = {
    "max_input_tokens": 200000,
    "reserved_output_tokens": 50000,
    "max_fact_paths_per_task": 100,
    "max_subchecks_per_task": 200,
    "max_evidence_items_per_fact": 20,
}
OPTION_KEYS = {
    *DEFAULT_PLANNING_OPTIONS,
    "context_window_tokens",
}


def normalize_planning_options(value: Any) -> dict[str, Any]:
    if value is None:
        return dict(DEFAULT_PLANNING_OPTIONS)
    if not isinstance(value, dict):
        raise ValidationError("planning_options must be an object.")
    unknown = set(value) - OPTION_KEYS
    if unknown:
        raise ValidationError(f"planning_options contains unsupported fields: {sorted(unknown)}")

    options = dict(DEFAULT_PLANNING_OPTIONS)
    for name, raw in value.items():
        if name in {
            "max_input_tokens",
            "reserved_output_tokens",
            "max_fact_paths_per_task",
            "max_subchecks_per_task",
            "max_evidence_items_per_fact",
            "context_window_tokens",
        }:
            options[name] = _positive_int(raw, f"planning_options.{name}")
            if name in HARD_LIMITS and options[name] > HARD_LIMITS[name]:
                raise ValidationError(
                    f"planning_options.{name} exceeds hard limit {HARD_LIMITS[name]}."
                )
        elif name == "max_adjacent_blocks":
            options[name] = _non_negative_int(raw, f"planning_options.{name}")
            if options[name] > 20:
                raise ValidationError(
                    "planning_options.max_adjacent_blocks exceeds hard limit 20."
                )
        elif name in {"target_input_token_ratio", "reserved_output_token_ratio"}:
            options[name] = _ratio(raw, f"planning_options.{name}")
        elif name == "context_strategy":
            if raw not in {
                "full_document",
                "candidate_blocks",
                "global_inventory",
                "cross_document_fields",
                "auto",
            }:
                raise ValidationError(
                    "planning_options.context_strategy must be one of full_document, "
                    "candidate_blocks, global_inventory, cross_document_fields, auto."
                )
            options[name] = raw

    if "context_window_tokens" in options:
        context_window = options["context_window_tokens"]
        if context_window > 300000:
            raise ValidationError(
                "planning_options.context_window_tokens exceeds hard limit 300000."
            )
        if options["reserved_output_tokens"] >= context_window:
            raise ValidationError(
                "planning_options.reserved_output_tokens must be less than context_window_tokens."
            )
    return options


def input_budget_tokens(options: dict[str, Any]) -> int:
    budget = int(options["max_input_tokens"])
    context_window = options.get("context_window_tokens")
    if context_window is not None:
        output_reserve = max(
            int(options["reserved_output_tokens"]),
            math.ceil(context_window * options["reserved_output_token_ratio"]),
        )
        budget = min(
            budget,
            math.floor(context_window * options["target_input_token_ratio"]),
            context_window - output_reserve,
        )
    if budget <= 0:
        raise ValidationError("planning_options leaves no positive input token budget.")
    return budget


def estimate_json_tokens(value: Any) -> int:
    """Estimate tokens without requiring the target model tokenizer.

    UTF-8 bytes are intentionally weighted conservatively so that non-ASCII contract
    text does not look artificially cheap during planning.
    """
    serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return max(1, math.ceil(len(serialized.encode("utf-8")) / 3))


def estimate_output_tokens(
    fact_path_count: int,
    subcheck_count: int,
    max_evidence_items_per_fact: int,
) -> int:
    return max(
        1,
        256
        + (subcheck_count * 96)
        + (fact_path_count * 160)
        + (fact_path_count * max_evidence_items_per_fact * 96),
    )


def build_size_estimation(
    input_payload: dict[str, Any],
    fact_path_count: int,
    subcheck_count: int,
    options: dict[str, Any],
) -> dict[str, Any]:
    return {
        "method": ESTIMATION_METHOD,
        "estimated_input_tokens": estimate_json_tokens(input_payload),
        "estimated_output_tokens": estimate_output_tokens(
            fact_path_count,
            subcheck_count,
            options["max_evidence_items_per_fact"],
        ),
        "input_budget_tokens": input_budget_tokens(options),
        "reserved_output_tokens": options["reserved_output_tokens"],
    }


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValidationError(f"{name} must be a positive integer.")
    return value


def _non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValidationError(f"{name} must be a non-negative integer.")
    return value


def _ratio(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 1:
        raise ValidationError(f"{name} must be greater than 0 and at most 1.")
    return float(value)
