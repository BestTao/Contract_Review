#!/usr/bin/env python
"""Fail if tracked text contains secret-like values or private addresses.

Organization-specific identifiers can be supplied at check time through the
comma-separated CONTRACT_REVIEW_PUBLIC_DENYLIST environment variable. Keeping
that list out of the repository avoids repeating the identifiers in the repo.
This is a hygiene aid, not a substitute for a rights/privacy review.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TEXT_SUFFIXES = {
    ".py", ".json", ".md", ".toml", ".txt", ".ps1", ".yml", ".yaml",
    ".example", ".ini", ".cfg", ".html", ".js", ".css", ".sh",
}
SKIP_DIRS = {
    ".git", ".venv", ".tmp", ".pip-cache", ".pytest_cache", ".smoke",
    "runtime", "__pycache__",
}
SECRET_PATTERNS = [
    re.compile(
        r"(?i)(?:api[_-]?key|secret|password|bearer[_-]?token)\s*[=:]\s*['\"][A-Za-z0-9_\-]{20,}['\"]"
    ),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"\b(?:10|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"),
    re.compile(r"[A-Za-z]:\\Users\\[^\\\s]+", re.IGNORECASE),
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
]


def _candidate_files() -> list[Path]:
    if (ROOT / ".git").exists():
        try:
            output = subprocess.check_output(
                ["git", "-C", str(ROOT), "ls-files", "-z"], stderr=subprocess.DEVNULL
            )
            return [ROOT / item.decode("utf-8") for item in output.split(b"\0") if item]
        except Exception:
            pass
    result: list[Path] = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or any(
            part in SKIP_DIRS or part.endswith(".egg-info") for part in path.parts
        ):
            continue
        if path.suffix.lower() in TEXT_SUFFIXES or path.name in {".env.example", ".gitignore", ".gitattributes"}:
            result.append(path)
    return result


def main() -> int:
    terms = [
        item.strip().lower()
        for item in os.getenv("CONTRACT_REVIEW_PUBLIC_DENYLIST", "").split(",")
        if item.strip()
    ]
    findings: list[str] = []
    for path in _candidate_files():
        if path.suffix.lower() not in TEXT_SUFFIXES and path.name not in {
            ".env.example", ".gitignore", ".gitattributes"
        }:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        lowered = text.lower()
        for term in terms:
            if term in lowered:
                findings.append(f"{path.relative_to(ROOT)}: forbidden identifier")
        for line_number, line in enumerate(text.splitlines(), start=1):
            for pattern in SECRET_PATTERNS:
                if pattern.search(line):
                    findings.append(
                        f"{path.relative_to(ROOT)}:{line_number}: secret/private-address pattern"
                    )
                    break
    if findings:
        print("Public-safety check FAILED:")
        for finding in findings:
            print(" -", finding)
        return 1
    print("Public-safety check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
