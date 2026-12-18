import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

from contract_mcp.errors import ConfigurationError, ValidationError
from contract_mcp.atomic_io import atomic_write_json
from contract_mcp.glossary_config import (
    GLOSSARY_AVAILABLE_URL_ENV,
    GLOSSARY_ENABLED_ENV,
    GLOSSARY_PLATFORM_KEY_ENV,
    TRANSLATION_CACHE_SCENE,
    resolve_glossary_connection_from_env,
    safe_url_for_message,
    scene_cache_path,
)


GLOSSARY_TIMEOUT_SECONDS = 30
TRANSLATION_SCENE_TYPE = "TRANSLATION"


@dataclass(frozen=True)
class GlossaryTerm:
    term_id: str
    source: str
    target: str
    dictionary_id: str
    dictionary_version: str
    domain: str | None = None
    priority: int = 0
    dictionary_priority: int = 0


class GlossaryService:
    def __init__(
        self,
        enabled: bool = False,
        available_url: str | None = None,
        platform_key: str | None = None,
        cache_dir: Path | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        self._enabled = enabled
        self._available_url = available_url
        self._platform_key = platform_key
        settings_cache = resolve_glossary_connection_from_env().cache_dir
        self._cache_root = (cache_dir or settings_cache).resolve()
        self._timeout_seconds = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else float(GLOSSARY_TIMEOUT_SECONDS)
        )
        self._terms: list[GlossaryTerm] | None = None
        self._version_meta: dict[str, Any] | None = None

    @classmethod
    def from_env(cls) -> "GlossaryService":
        settings = resolve_glossary_connection_from_env()
        return cls(
            enabled=settings.enabled,
            available_url=settings.available_url,
            platform_key=settings.platform_key,
            cache_dir=settings.cache_dir,
            timeout_seconds=settings.timeout_seconds,
        )

    def sync(
        self,
        source_language: str | None = None,
        target_language: str | None = None,
    ) -> dict[str, Any]:
        if not self._enabled:
            self._terms = []
            self._version_meta = {
                "enabled": False,
                "syncedAt": None,
                "catalogVersion": None,
                "dictionaries": [],
            }
            return self._version_meta
        if not self._available_url:
            raise ConfigurationError(
                f"{GLOSSARY_AVAILABLE_URL_ENV} must be set when "
                f"{GLOSSARY_ENABLED_ENV}=true."
            )
        if not self._platform_key:
            raise ConfigurationError(
                f"{GLOSSARY_PLATFORM_KEY_ENV} must be set when "
                f"{GLOSSARY_ENABLED_ENV}=true."
            )
        warning: str | None = None
        try:
            payload = self._fetch_json(
                _available_url(self._available_url, source_language, target_language)
            )
            terms, version_meta = self._catalog_from_response(payload)
            synced_at = datetime.now().astimezone().isoformat(timespec="seconds")
            try:
                self._write_snapshot(payload, synced_at)
            except OSError as exc:
                version_meta.setdefault("warnings", []).append(
                    f"failed to update glossary cache: {exc}"
                )
            self._terms = terms
            self._version_meta = {
                **version_meta,
                "enabled": True,
                "source": "live",
                "degraded": False,
                "syncedAt": synced_at,
            }
            return self._version_meta
        except (ConfigurationError, ValidationError) as exc:
            warning = str(exc)
        cached = self._load_snapshot()
        if cached is not None:
            terms, version_meta, synced_at = cached
            self._terms = terms
            self._version_meta = {
                **version_meta,
                "enabled": True,
                "source": "cache",
                "degraded": True,
                "syncedAt": synced_at,
                "warning": warning,
            }
            return self._version_meta
        self._terms = []
        self._version_meta = {
            "enabled": True,
            "source": "empty",
            "degraded": True,
            "syncedAt": None,
            "catalogVersion": None,
            "dictionaries": [],
            "warning": warning,
        }
        return self._version_meta

    def _catalog_from_response(
        self, payload: dict[str, Any]
    ) -> tuple[list[GlossaryTerm], dict[str, Any]]:
        if payload.get("code") != 200:
            raise ConfigurationError(
                f"glossary endpoint returned business error: code={payload.get('code')}, msg={payload.get('msg')}"
            )
        dictionaries = _list_value(payload.get("data"), "glossary data")
        self._cache_root.mkdir(parents=True, exist_ok=True)
        synced_dictionaries: list[dict[str, Any]] = []
        terms: list[GlossaryTerm] = []
        warnings: list[str] = []
        for index, item in enumerate(dictionaries):
            try:
                if not isinstance(item, dict):
                    raise ValidationError("glossary data must contain objects.")
                if item.get("sceneType") != TRANSLATION_SCENE_TYPE:
                    continue
                dictionary_id = str(_int_value(item.get("glossaryId"), "glossaryId"))
                version = str(_int_value(item.get("versionNo"), "versionNo"))
                dictionary_priority = _int_value(item.get("priority"), "glossary priority", default=0)
                bilingual_terms = _list_value(
                    item.get("bilingualTerms"),
                    f"bilingualTerms for glossary {dictionary_id}",
                )
            except ValidationError as exc:
                warnings.append(f"ignored glossary[{index}]: {exc}")
                continue
            normalized_terms, term_warnings = _normalize_terms_tolerant(
                bilingual_terms,
                dictionary_id,
                version,
                dictionary_priority,
                item.get("glossaryName"),
            )
            terms.extend(normalized_terms)
            warnings.extend(term_warnings)
            synced_dictionaries.append(
                {
                    "id": dictionary_id,
                    "name": item.get("glossaryName"),
                    "type": item.get("glossaryType"),
                    "version": version,
                    "versionTime": item.get("versionTime"),
                    "priority": dictionary_priority,
                    "termCount": len(bilingual_terms),
                }
            )
        catalog_version = _catalog_version(synced_dictionaries)
        return terms, {
            "catalogVersion": catalog_version,
            "dictionaries": synced_dictionaries,
            "warnings": warnings,
        }

    def match_text(self, text: str) -> list[dict[str, Any]]:
        if self._terms is None:
            self.sync()
        return longest_term_matches(text, self._terms or [])

    def _fetch_json(self, url: str) -> dict[str, Any]:
        try:
            response = requests.get(
                url,
                headers={"X-Platform-Key": self._platform_key},
                timeout=self._timeout_seconds,
            )
            response.raise_for_status()
            payload = response.json()
        except requests.RequestException as exc:
            raise ConfigurationError(
                f"failed to fetch glossary data from {safe_url_for_message(url)}: {exc}"
            ) from exc
        except ValueError as exc:
            raise ValidationError(
                f"glossary endpoint did not return valid JSON: {safe_url_for_message(url)}"
            ) from exc
        if not isinstance(payload, dict):
            raise ValidationError(
                f"glossary endpoint must return a JSON object: {safe_url_for_message(url)}"
            )
        return payload

    def _snapshot_path(self) -> Path:
        return scene_cache_path(self._cache_root, TRANSLATION_CACHE_SCENE)

    def _write_snapshot(self, response_payload: dict[str, Any], synced_at: str) -> None:
        payload = {
            "syncedAt": synced_at,
            "response": response_payload,
        }
        path = self._snapshot_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, payload)

    def _load_snapshot(self) -> tuple[list[GlossaryTerm], dict[str, Any], str | None] | None:
        return self._load_snapshot_path(self._snapshot_path())

    def _load_snapshot_path(
        self, path: Path
    ) -> tuple[list[GlossaryTerm], dict[str, Any], str | None] | None:
        try:
            snapshot = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(snapshot, dict) or not isinstance(snapshot.get("response"), dict):
                return None
            terms, meta = self._catalog_from_response(snapshot["response"])
            synced_at = snapshot.get("syncedAt")
            return terms, meta, synced_at if isinstance(synced_at, str) else None
        except (OSError, json.JSONDecodeError, ConfigurationError, ValidationError):
            return None


def longest_term_matches(text: str, terms: list[GlossaryTerm]) -> list[dict[str, Any]]:
    if not isinstance(text, str) or not text or not terms:
        return []
    source_terms = sorted(
        (term for term in terms if term.source),
        key=lambda item: len(item.source),
        reverse=True,
    )
    matches: list[dict[str, Any]] = []
    index = 0
    while index < len(text):
        selected = next((term for term in source_terms if text.startswith(term.source, index)), None)
        if selected is None:
            index += 1
            continue
        end = index + len(selected.source)
        candidates = [
            term
            for term in source_terms
            if term.source == selected.source and text.startswith(term.source, index)
        ]
        candidates.sort(
            key=lambda item: item.dictionary_priority,
            reverse=True,
        )
        selected = candidates[0]
        match = _term_payload(selected, selected=True)
        match.update(
            {
                "start": index,
                "end": end,
                "candidates": [
                    _term_payload(candidate, selected=candidate is selected)
                    for candidate in candidates
                ],
            }
        )
        matches.append(match)
        index = end
    return matches


def selected_term_matches(matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    for match in matches:
        selected.append(
            {
                key: value
                for key, value in match.items()
                if key not in {"candidates", "selected"}
            }
        )
    return selected


def _normalize_terms(
    raw_terms: list[Any],
    dictionary_id: str,
    dictionary_version: str,
    dictionary_priority: int,
    dictionary_name: Any,
) -> list[GlossaryTerm]:
    terms: list[GlossaryTerm] = []
    domain = dictionary_name if isinstance(dictionary_name, str) else None
    for index, item in enumerate(raw_terms):
        if not isinstance(item, dict):
            raise ValidationError(f"bilingualTerms[{index}] in glossary {dictionary_id} must be an object.")
        terms.append(
            GlossaryTerm(
                term_id=str(item.get("termId") or f"{dictionary_id}:{index + 1}"),
                source=_string_value(item.get("term"), "term"),
                target=_string_value(item.get("translation"), "translation"),
                dictionary_id=dictionary_id,
                dictionary_version=dictionary_version,
                domain=domain,
                priority=_int_value(item.get("priority"), "term priority", default=0),
                dictionary_priority=dictionary_priority,
            )
        )
    return terms


def _normalize_terms_tolerant(
    raw_terms: list[Any],
    dictionary_id: str,
    dictionary_version: str,
    dictionary_priority: int,
    dictionary_name: Any,
) -> tuple[list[GlossaryTerm], list[str]]:
    terms: list[GlossaryTerm] = []
    warnings: list[str] = []
    for index, item in enumerate(raw_terms):
        try:
            terms.extend(
                _normalize_terms(
                    [item],
                    dictionary_id,
                    dictionary_version,
                    dictionary_priority,
                    dictionary_name,
                )
            )
        except ValidationError as exc:
            warnings.append(f"ignored glossary {dictionary_id} term[{index}]: {exc}")
    return terms, warnings


def _term_payload(term: GlossaryTerm, selected: bool) -> dict[str, Any]:
    return {
        "termId": term.term_id,
        "source": term.source,
        "target": term.target,
        "dictionaryId": term.dictionary_id,
        "dictionaryVersion": term.dictionary_version,
        "dictionaryPriority": term.dictionary_priority,
        "domain": term.domain,
        "priority": term.priority,
        "selected": selected,
    }


def _available_url(
    url: str,
    source_language: str | None,
    target_language: str | None,
) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.update(
        {
            "sceneType": TRANSLATION_SCENE_TYPE,
            "glossaryType": "",
            "sourceLang": source_language or "",
            "targetLang": target_language or "",
        }
    )
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _catalog_version(dictionaries: list[dict[str, Any]]) -> str:
    return "|".join(
        f"{item['id']}:{item['version']}"
        for item in dictionaries
    )


def _string_value(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string.")
    return value


def _list_value(value: Any, name: str) -> list[Any]:
    if not isinstance(value, list):
        raise ValidationError(f"{name} must be an array.")
    return value


def _int_value(value: Any, name: str, default: int | None = None) -> int:
    if value is None:
        if default is not None:
            return default
        raise ValidationError(f"{name} must be an integer.")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise ValidationError(f"{name} must be an integer when provided.")
