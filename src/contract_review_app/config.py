from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RULES_DIR = PROJECT_ROOT / "rules"
DEFAULT_WORKSPACE = PROJECT_ROOT / "runtime" / "workspace"
DEFAULT_SPEC_NAME = "sales_v6_28_1020"


class SettingsError(ValueError):
    """Raised when required local configuration is missing or invalid."""


def _parse_bool(raw: str, default: bool) -> bool:
    value = raw.strip().lower()
    if not value:
        return default
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise SettingsError(f"invalid boolean value: {raw!r}")


def load_dotenv(path: Path | None = None, *, override: bool = False) -> None:
    """Load simple KEY=VALUE lines without adding a python-dotenv dependency."""
    env_path = path or (PROJECT_ROOT / ".env")
    if not env_path.is_file():
        return
    for line_number, raw_line in enumerate(
        env_path.read_text(encoding="utf-8-sig").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            raise SettingsError(f"{env_path}:{line_number}: missing '='")
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or not key.replace("_", "A").isalnum() or key[0].isdigit():
            raise SettingsError(f"{env_path}:{line_number}: invalid variable name")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if override or key not in os.environ:
            os.environ[key] = value


@dataclass(frozen=True)
class LLMSettings:
    base_url: str
    api_key: str
    model: str
    simple_model: str | None = None
    complex_model: str | None = None
    timeout_seconds: float = 300.0
    max_retries: int = 1
    temperature: float = 0.0
    json_mode: bool = True

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "LLMSettings":
        env = os.environ if env is None else env

        def text(name: str, default: str = "") -> str:
            return (env.get(name) or default).strip()

        try:
            timeout = float(text("CONTRACT_REVIEW_LLM_TIMEOUT_SECONDS", "300"))
            retries = int(text("CONTRACT_REVIEW_LLM_MAX_RETRIES", "1"))
            temperature = float(text("CONTRACT_REVIEW_LLM_TEMPERATURE", "0"))
        except ValueError as exc:
            raise SettingsError(f"invalid numeric LLM setting: {exc}") from exc
        if timeout <= 0 or retries < 0:
            raise SettingsError("timeout must be positive and retries must be non-negative")
        return cls(
            base_url=text("CONTRACT_REVIEW_LLM_BASE_URL"),
            api_key=text("CONTRACT_REVIEW_LLM_API_KEY"),
            model=text("CONTRACT_REVIEW_LLM_MODEL"),
            simple_model=text("CONTRACT_REVIEW_LLM_MODEL_SIMPLE") or None,
            complex_model=text("CONTRACT_REVIEW_LLM_MODEL_COMPLEX") or None,
            timeout_seconds=timeout,
            max_retries=retries,
            temperature=temperature,
            json_mode=_parse_bool(
                text("CONTRACT_REVIEW_LLM_JSON_MODE", "true"), True
            ),
        )

    def validate(self) -> None:
        if not self.base_url:
            raise SettingsError("CONTRACT_REVIEW_LLM_BASE_URL is required")
        if not self.base_url.lower().startswith(("http://", "https://")):
            raise SettingsError(
                "CONTRACT_REVIEW_LLM_BASE_URL must start with http:// or https://"
            )
        if not self.model:
            raise SettingsError("CONTRACT_REVIEW_LLM_MODEL is required")
