from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from contract_mcp.review_sensitive_words import (
    FixedSensitiveWordCatalog,
    STATUS_SUCCESS,
    merge_sensitive_rules,
)


def catalog_from_file(path: str | Path) -> FixedSensitiveWordCatalog:
    """Load a simple JSON dictionary into the core scanner's catalog.

    Accepted input:
      {"terms": [{"keyword": "word", "risk_type": "category"}]}
    or
      [{"keyword": "word", "risk_type": "category"}]

    Multiple terms with the same keyword are merged into one detection item.
    This is the integration point for a downstream sensitive-word provider;
    the provider can also call the service API directly with a catalog object.
    """
    p = Path(path).expanduser()
    raw = json.loads(p.read_text(encoding="utf-8-sig"))
    items = raw.get("terms") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError("sensitive word file must contain a terms array")
    dictionaries: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"terms[{index}] must be an object")
        keyword = item.get("keyword") or item.get("keywords")
        risk_type = item.get("risk_type") or "sensitive"
        if not isinstance(keyword, str) or not keyword:
            raise ValueError(f"terms[{index}].keyword is required")
        if not isinstance(risk_type, str) or not risk_type:
            raise ValueError(f"terms[{index}].risk_type is invalid")
        dictionaries.append(
            {
                "glossary_id": 1,
                "glossary_name": "file",
                "sensitive_terms": [
                    {"keywords": keyword, "risk_type": risk_type}
                ],
            }
        )
    merged = merge_sensitive_rules(dictionaries)
    merged["source"] = f"file:{p.name}"
    merged["status"] = STATUS_SUCCESS
    return FixedSensitiveWordCatalog(merged)
