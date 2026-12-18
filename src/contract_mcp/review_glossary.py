"""REVIEW scene sensitive-word catalog: sync, cache, merge, and degradation."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

from contract_mcp.atomic_io import atomic_write_json
from contract_mcp.errors import ConfigurationError, ValidationError
from contract_mcp.glossary_config import (
    REVIEW_CACHE_SCENE,
    GlossaryConnectionSettings,
    redact_secret_text,
    resolve_glossary_connection_from_env,
    safe_url_for_message,
    scene_cache_path,
)


REVIEW_SCENE_TYPE = "REVIEW"
STATUS_SUCCESS = "SUCCESS"
STATUS_PARTIAL = "PARTIAL"
STATUS_UNKNOWN = "UNKNOWN"


class ReviewSensitiveWordCatalog:
    """Loads merged REVIEW detection items from live platform or scene cache."""

    def __init__(
        self,
        enabled: bool = False,
        available_url: str | None = None,
        platform_key: str | None = None,
        cache_dir: Path | None = None,
        timeout_seconds: float = 30.0,
        cache_max_age_seconds: float = 86400.0,
        config_warnings: list[str] | None = None,
    ) -> None:
        self._enabled = enabled
        self._available_url = available_url
        self._platform_key = platform_key
        self._cache_root = (
            cache_dir
            if cache_dir is not None
            else resolve_glossary_connection_from_env().cache_dir
        ).resolve()
        self._timeout_seconds = timeout_seconds
        self._cache_max_age_seconds = cache_max_age_seconds
        self._config_warnings = list(config_warnings or [])

    @classmethod
    def from_env(cls) -> "ReviewSensitiveWordCatalog":
        settings = resolve_glossary_connection_from_env()
        return cls.from_settings(settings)

    @classmethod
    def from_settings(cls, settings: GlossaryConnectionSettings) -> "ReviewSensitiveWordCatalog":
        return cls(
            enabled=settings.enabled,
            available_url=settings.available_url,
            platform_key=settings.platform_key,
            cache_dir=settings.cache_dir,
            timeout_seconds=settings.timeout_seconds,
            cache_max_age_seconds=settings.review_cache_max_age_seconds,
            config_warnings=list(settings.warnings),
        )

    def load(self) -> dict[str, Any]:
        base_warnings = list(self._config_warnings)

        if not self._enabled:
            return _unknown_catalog(
                warnings=base_warnings
                + ["REVIEW sensitive-word catalog is disabled."],
            )
        if not self._available_url or not self._platform_key:
            return _unknown_catalog(
                warnings=base_warnings
                + [
                    "REVIEW sensitive-word catalog is enabled but AVAILABLE_URL "
                    "or PLATFORM_KEY is missing."
                ],
            )

        live_error: str | None = None
        try:
            payload = self._fetch_json(self._available_url)
            catalog = self._catalog_from_response(payload, source="live", degraded=False)
            if catalog["status"] == STATUS_UNKNOWN:
                # Non-empty unusable response: do not treat as success cache source.
                catalog["warnings"] = base_warnings + list(catalog["warnings"])
                return catalog

            synced_at = datetime.now().astimezone().isoformat(timespec="seconds")
            try:
                self._write_snapshot(payload, synced_at)
            except OSError as exc:
                catalog["warnings"] = list(catalog["warnings"]) + [
                    f"failed to update REVIEW glossary cache: {exc}"
                ]
                # Live data remains usable; do not mark degraded solely for cache write.
            catalog["warnings"] = base_warnings + list(catalog["warnings"])
            return catalog
        except (ConfigurationError, ValidationError, requests.RequestException) as exc:
            live_error = self._safe_error_message(exc)
        except Exception as exc:  # pragma: no cover - defensive
            live_error = self._safe_error_message(exc)

        cached = self._load_snapshot()
        if cached is not None:
            catalog, _synced_at = cached
            catalog["source"] = "cache"
            catalog["degraded"] = True
            if catalog["status"] == STATUS_SUCCESS:
                catalog["status"] = STATUS_PARTIAL
            elif catalog["status"] == STATUS_PARTIAL:
                pass
            # UNKNOWN cache content is not usable
            if catalog["status"] == STATUS_UNKNOWN:
                return _unknown_catalog(
                    warnings=base_warnings
                    + [
                        live_error or "live REVIEW glossary fetch failed",
                        "REVIEW glossary cache is unusable.",
                    ],
                )
            catalog["warnings"] = base_warnings + [
                live_error or "live REVIEW glossary fetch failed",
                *list(catalog["warnings"]),
            ]
            catalog["degraded"] = True
            return catalog

        return _unknown_catalog(
            warnings=base_warnings
            + [
                live_error or "live REVIEW glossary fetch failed",
                "no usable unexpired REVIEW glossary cache.",
            ],
        )

    def _fetch_json(self, url: str) -> dict[str, Any]:
        request_url = _review_available_url(url)
        try:
            response = requests.get(
                request_url,
                headers={"X-Platform-Key": self._platform_key or ""},
                timeout=self._timeout_seconds,
            )
            response.raise_for_status()
            payload = response.json()
        except requests.RequestException as exc:
            raise ConfigurationError(
                f"failed to fetch REVIEW glossary from {safe_url_for_message(url)}"
            ) from exc
        except ValueError as exc:
            raise ValidationError(
                f"REVIEW glossary endpoint did not return valid JSON: "
                f"{safe_url_for_message(url)}"
            ) from exc
        if not isinstance(payload, dict):
            raise ValidationError(
                f"REVIEW glossary endpoint must return a JSON object: "
                f"{safe_url_for_message(url)}"
            )
        return payload

    def _catalog_from_response(
        self,
        payload: dict[str, Any],
        *,
        source: str,
        degraded: bool,
    ) -> dict[str, Any]:
        if payload.get("code") != 200:
            raise ConfigurationError(
                f"REVIEW glossary endpoint returned business error: "
                f"code={payload.get('code')}"
            )
        raw_data = payload.get("data")
        if not isinstance(raw_data, list):
            raise ValidationError("REVIEW glossary data must be an array.")

        rules: list[tuple[str, dict[str, Any]]] = []
        warnings: list[str] = []
        valid_dictionaries: list[dict[str, Any]] = []
        source_rule_count = 0
        had_review_candidate = False
        had_unusable_content = False

        for index, item in enumerate(raw_data):
            try:
                if not isinstance(item, dict):
                    raise ValidationError("glossary entry must be an object.")
                if item.get("sceneType") != REVIEW_SCENE_TYPE:
                    continue
                had_review_candidate = True
                dictionary_id = _int_value(item.get("glossaryId"), "glossaryId")
                version = _int_value(item.get("versionNo"), "versionNo")
                glossary_name = _non_empty_string(
                    item.get("glossaryName"), "glossaryName"
                )
                sensitive_terms = item.get("sensitiveTerms", [])
                if sensitive_terms is None:
                    sensitive_terms = []
                if not isinstance(sensitive_terms, list):
                    raise ValidationError(
                        f"sensitiveTerms for glossary {dictionary_id} must be an array."
                    )
            except ValidationError as exc:
                had_unusable_content = True
                warnings.append(f"ignored glossary[{index}]: {exc}")
                continue

            dict_rule_count = 0
            for term_index, term in enumerate(sensitive_terms):
                try:
                    if not isinstance(term, dict):
                        raise ValidationError("sensitive term must be an object.")
                    keywords = _non_empty_string(term.get("keywords"), "keywords")
                    risk_type = _non_empty_string(term.get("riskType"), "riskType")
                except ValidationError as exc:
                    had_unusable_content = True
                    warnings.append(
                        f"ignored glossary {dictionary_id} term[{term_index}]: {exc}"
                    )
                    continue
                rules.append(
                    (
                        keywords,
                        {
                            "glossary_id": dictionary_id,
                            "glossary_name": glossary_name,
                            "risk_type": risk_type,
                        },
                    )
                )
                dict_rule_count += 1
                source_rule_count += 1

            valid_dictionaries.append(
                {
                    "id": dictionary_id,
                    "name": glossary_name,
                    "version": version,
                    "termCount": dict_rule_count,
                }
            )

        detection_items = merge_sensitive_rules(rules)
        catalog_version = _catalog_version(valid_dictionaries)

        if source_rule_count > 0:
            if had_unusable_content or warnings:
                status = STATUS_PARTIAL
                degraded = True
            else:
                status = STATUS_SUCCESS
                degraded = False if source == "live" else degraded
            return {
                "status": status,
                "source": source,
                "degraded": degraded,
                "catalog_version": catalog_version,
                "warnings": warnings,
                "dictionary_count": len(valid_dictionaries),
                "source_rule_count": source_rule_count,
                "merged_keyword_count": len(detection_items),
                "detection_items": detection_items,
            }

        # Zero usable rules.
        if not raw_data:
            # Explicit empty directory.
            return {
                "status": STATUS_SUCCESS,
                "source": source,
                "degraded": False if source == "live" else degraded,
                "catalog_version": None,
                "warnings": warnings,
                "dictionary_count": 0,
                "source_rule_count": 0,
                "merged_keyword_count": 0,
                "detection_items": [],
            }

        if had_review_candidate and not had_unusable_content:
            # Valid REVIEW glossaries with empty sensitiveTerms.
            return {
                "status": STATUS_SUCCESS,
                "source": source,
                "degraded": False if source == "live" else degraded,
                "catalog_version": catalog_version or None,
                "warnings": warnings,
                "dictionary_count": len(valid_dictionaries),
                "source_rule_count": 0,
                "merged_keyword_count": 0,
                "detection_items": [],
            }

        if had_unusable_content or had_review_candidate:
            # Non-empty payload but every rule unusable → UNKNOWN (not zero-hit SUCCESS).
            return {
                "status": STATUS_UNKNOWN,
                "source": "none" if source == "live" else source,
                "degraded": True,
                "catalog_version": None,
                "warnings": warnings
                + ["REVIEW glossary response contained no usable sensitive-word rules."],
                "dictionary_count": 0,
                "source_rule_count": 0,
                "merged_keyword_count": 0,
                "detection_items": [],
            }

        # Only non-REVIEW dictionaries in data — treat as empty SUCCESS catalog.
        return {
            "status": STATUS_SUCCESS,
            "source": source,
            "degraded": False if source == "live" else degraded,
            "catalog_version": None,
            "warnings": warnings,
            "dictionary_count": 0,
            "source_rule_count": 0,
            "merged_keyword_count": 0,
            "detection_items": [],
        }

    def _write_snapshot(self, response_payload: dict[str, Any], synced_at: str) -> None:
        path = scene_cache_path(self._cache_root, REVIEW_CACHE_SCENE)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(
            path,
            {
                "syncedAt": synced_at,
                "response": response_payload,
            },
        )

    def _load_snapshot(self) -> tuple[dict[str, Any], str] | None:
        path = scene_cache_path(self._cache_root, REVIEW_CACHE_SCENE)
        try:
            snapshot = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("response"), dict):
            return None
        synced_at = snapshot.get("syncedAt")
        if not isinstance(synced_at, str) or not synced_at.strip():
            return None
        if not _cache_within_max_age(synced_at, self._cache_max_age_seconds):
            return None
        try:
            catalog = self._catalog_from_response(
                snapshot["response"], source="cache", degraded=True
            )
        except (ConfigurationError, ValidationError):
            return None
        if catalog["status"] == STATUS_UNKNOWN:
            return None
        return catalog, synced_at

    def _safe_error_message(self, exc: BaseException) -> str:
        text = redact_secret_text(
            str(exc),
            platform_key=self._platform_key,
            sensitive_substrings=_query_secrets(self._available_url),
        )
        # Never echo raw request URL with query string.
        if self._available_url and self._available_url in text:
            text = text.replace(self._available_url, safe_url_for_message(self._available_url))
        if self._platform_key and self._platform_key in text:
            text = text.replace(self._platform_key, "[REDACTED]")
        return text


def merge_sensitive_rules(
    rules: list[tuple[str, dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Merge identical keywords into one detection item; keep every source rule.

    Sources sort by glossary_id, risk_type, glossary_name (stable for ties).
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for keywords, source in rules:
        if keywords not in grouped:
            grouped[keywords] = []
            order.append(keywords)
        grouped[keywords].append(dict(source))

    items: list[dict[str, Any]] = []
    for keywords in order:
        sources = sorted(
            grouped[keywords],
            key=lambda item: (
                item["glossary_id"],
                item["risk_type"],
                item["glossary_name"],
            ),
        )
        items.append({"keywords": keywords, "sources": sources})
    return items


def _unknown_catalog(*, warnings: list[str]) -> dict[str, Any]:
    return {
        "status": STATUS_UNKNOWN,
        "source": "none",
        "degraded": True,
        "catalog_version": None,
        "warnings": list(warnings),
        "dictionary_count": 0,
        "source_rule_count": 0,
        "merged_keyword_count": 0,
        "detection_items": [],
    }


def _review_available_url(url: str) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.update(
        {
            "sceneType": REVIEW_SCENE_TYPE,
            "glossaryType": "",
            "sourceLang": "",
            "targetLang": "",
        }
    )
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    )


def _catalog_version(dictionaries: list[dict[str, Any]]) -> str | None:
    if not dictionaries:
        return None
    ordered = sorted(dictionaries, key=lambda item: int(item["id"]))
    return "|".join(f"{item['id']}:{item['version']}" for item in ordered)


def _cache_within_max_age(synced_at: str, max_age_seconds: float) -> bool:
    parsed = _parse_synced_at(synced_at)
    if parsed is None:
        return False
    now = datetime.now(timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    age = (now - parsed.astimezone(timezone.utc)).total_seconds()
    return 0 <= age <= max_age_seconds


def _parse_synced_at(value: str) -> datetime | None:
    text = value.strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _query_secrets(url: str | None) -> list[str]:
    if not url:
        return []
    try:
        parts = urlsplit(url)
    except Exception:
        return []
    secrets: list[str] = []
    if parts.query:
        secrets.append(parts.query)
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            lowered = key.lower()
            if value and any(
                token in lowered for token in ("key", "token", "secret", "password")
            ):
                secrets.append(value)
    return secrets


def _non_empty_string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string.")
    return value.strip()


def _int_value(value: Any, name: str) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise ValidationError(f"{name} must be an integer.")
