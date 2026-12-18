"""Shared glossary platform connection config (TRANSLATION + REVIEW).

Only CONTRACT_GLOSSARY_* environment variables are supported.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from contract_mcp.errors import ConfigurationError
from contract_mcp.project_paths import workspace_root


GLOSSARY_ENABLED_ENV = "CONTRACT_GLOSSARY_ENABLED"
GLOSSARY_AVAILABLE_URL_ENV = "CONTRACT_GLOSSARY_AVAILABLE_URL"
GLOSSARY_PLATFORM_KEY_ENV = "CONTRACT_GLOSSARY_PLATFORM_KEY"
GLOSSARY_CACHE_DIR_ENV = "CONTRACT_GLOSSARY_CACHE_DIR"
GLOSSARY_TIMEOUT_SECONDS_ENV = "CONTRACT_GLOSSARY_TIMEOUT_SECONDS"
REVIEW_GLOSSARY_CACHE_MAX_AGE_SECONDS_ENV = "CONTRACT_REVIEW_GLOSSARY_CACHE_MAX_AGE_SECONDS"

DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_REVIEW_CACHE_MAX_AGE_SECONDS = 86400.0

TRANSLATION_CACHE_SCENE = "translation"
REVIEW_CACHE_SCENE = "review"
CACHE_FILE_NAME = "available.json"


@dataclass(frozen=True)
class GlossaryConnectionSettings:
    enabled: bool
    available_url: str | None
    platform_key: str | None
    cache_dir: Path
    timeout_seconds: float
    review_cache_max_age_seconds: float
    warnings: tuple[str, ...] = field(default_factory=tuple)


def resolve_glossary_connection_from_env() -> GlossaryConnectionSettings:
    """Resolve glossary connection settings from CONTRACT_GLOSSARY_* only."""
    enabled_raw = os.getenv(GLOSSARY_ENABLED_ENV)
    url = os.getenv(GLOSSARY_AVAILABLE_URL_ENV)
    key = os.getenv(GLOSSARY_PLATFORM_KEY_ENV)
    cache_raw = os.getenv(GLOSSARY_CACHE_DIR_ENV)

    timeout_seconds = _env_float(
        os.getenv(GLOSSARY_TIMEOUT_SECONDS_ENV),
        DEFAULT_TIMEOUT_SECONDS,
        GLOSSARY_TIMEOUT_SECONDS_ENV,
    )
    review_max_age = _env_float(
        os.getenv(REVIEW_GLOSSARY_CACHE_MAX_AGE_SECONDS_ENV),
        DEFAULT_REVIEW_CACHE_MAX_AGE_SECONDS,
        REVIEW_GLOSSARY_CACHE_MAX_AGE_SECONDS_ENV,
    )

    if not any(_env_present(value) for value in (enabled_raw, url, key, cache_raw)):
        return GlossaryConnectionSettings(
            enabled=False,
            available_url=None,
            platform_key=None,
            cache_dir=_default_cache_root(),
            timeout_seconds=timeout_seconds,
            review_cache_max_age_seconds=review_max_age,
            warnings=(),
        )

    enabled = _env_flag(enabled_raw, default=False)
    cache_dir = _optional_path(cache_raw) or _default_cache_root()
    return GlossaryConnectionSettings(
        enabled=enabled,
        available_url=_non_empty_or_none(url),
        platform_key=_non_empty_or_none(key),
        cache_dir=cache_dir.resolve(),
        timeout_seconds=timeout_seconds,
        review_cache_max_age_seconds=review_max_age,
        warnings=(),
    )


def scene_cache_path(cache_root: Path, scene: str) -> Path:
    """Return scene-isolated snapshot path under the shared cache root."""
    return cache_root.resolve() / scene / CACHE_FILE_NAME


def redact_secret_text(
    text: str,
    *,
    platform_key: str | None = None,
    sensitive_substrings: list[str] | None = None,
) -> str:
    """Remove platform key and other sensitive substrings from warning text."""
    redacted = text
    candidates = list(sensitive_substrings or [])
    if platform_key and platform_key.strip():
        candidates.append(platform_key.strip())
    # Longer secrets first to avoid partial replace issues.
    for secret in sorted({item for item in candidates if item}, key=len, reverse=True):
        if secret in redacted:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def safe_url_for_message(url: str | None) -> str:
    """Return a URL safe for logs/warnings (scheme/host/path only, no query)."""
    if not url:
        return "<unset>"
    try:
        from urllib.parse import urlsplit, urlunsplit

        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except Exception:
        return "<invalid-url>"


def _env_present(value: str | None) -> bool:
    """True when the env var is set to a non-empty value.

    Compose often injects blank strings for unset ``${VAR:-}`` mappings; treat
    those as absent.
    """
    return value is not None and value.strip() != ""


def _default_cache_root() -> Path:
    return (workspace_root() / "contract-mcp" / "glossaries").resolve()


def _env_flag(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigurationError(f"invalid boolean value: {value}")


def _env_float(value: str | None, default: float, name: str) -> float:
    if value is None or value.strip() == "":
        return default
    try:
        parsed = float(value.strip())
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a number.") from exc
    if parsed <= 0:
        raise ConfigurationError(f"{name} must be positive.")
    return parsed


def _optional_path(value: str | None) -> Path | None:
    if value is None or value.strip() == "":
        return None
    return Path(value).expanduser()


def _non_empty_or_none(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def connection_settings_as_dict(settings: GlossaryConnectionSettings) -> dict[str, Any]:
    return {
        "enabled": settings.enabled,
        "available_url": settings.available_url,
        "platform_key_set": bool(settings.platform_key),
        "cache_dir": str(settings.cache_dir),
        "timeout_seconds": settings.timeout_seconds,
        "review_cache_max_age_seconds": settings.review_cache_max_age_seconds,
        "warnings": list(settings.warnings),
    }
