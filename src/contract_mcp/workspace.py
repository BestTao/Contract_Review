import hashlib
import ipaddress
import logging
import os
import re
import socket
import shutil
from email.message import Message
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit
from uuid import uuid4

import requests
from pypdf import PdfReader

from contract_mcp.errors import DownloadError, ValidationError
from contract_mcp.project_paths import workspace_root


logger = logging.getLogger(__name__)
DOWNLOAD_TIMEOUT_SECONDS = 30
CHUNK_SIZE_BYTES = 1024 * 1024
MAX_REDIRECTS = 5
DEFAULT_MAX_URLS = 20
DEFAULT_MAX_FILE_BYTES = 100 * 1024 * 1024
DEFAULT_MAX_BATCH_BYTES = 500 * 1024 * 1024
# Linux NAME_MAX is typically 255 bytes.
MAX_FILE_NAME_BYTES = 255
INVALID_FILE_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
TEXT_DOCUMENT_EXTENSIONS = {".doc", ".docx"}
TEXT_DOCUMENT_CONTENT_TYPES = {
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
IMAGE_EXTENSIONS = {
    ".bmp",
    ".gif",
    ".heic",
    ".heif",
    ".jpeg",
    ".jpg",
    ".png",
    ".tif",
    ".tiff",
    ".webp",
}
PDF_CONTENT_TYPES = {"application/pdf", "application/x-pdf"}


class WorkspaceDownloader:
    def __init__(
        self,
        root: Path | None = None,
        *,
        allowed_hosts: set[str] | None = None,
        allow_private_network: bool | None = None,
        max_urls: int | None = None,
        max_file_bytes: int | None = None,
        max_batch_bytes: int | None = None,
    ) -> None:
        self._root = (root or workspace_root()).resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        configured_hosts = os.getenv("CONTRACT_MCP_DOWNLOAD_ALLOWED_HOSTS", "")
        self._allowed_hosts = {
            host.strip().lower()
            for host in (allowed_hosts if allowed_hosts is not None else configured_hosts.split(","))
            if host.strip()
        }
        self._allow_private_network = (
            allow_private_network
            if allow_private_network is not None
            else os.getenv("CONTRACT_MCP_DOWNLOAD_ALLOW_PRIVATE_NETWORK", "false").lower()
            in {"1", "true", "yes"}
        )
        self._max_urls = max_urls or _positive_env("CONTRACT_MCP_DOWNLOAD_MAX_URLS", DEFAULT_MAX_URLS)
        self._max_file_bytes = max_file_bytes or _positive_env(
            "CONTRACT_MCP_DOWNLOAD_MAX_FILE_BYTES", DEFAULT_MAX_FILE_BYTES
        )
        self._max_batch_bytes = max_batch_bytes or _positive_env(
            "CONTRACT_MCP_DOWNLOAD_MAX_BATCH_BYTES", DEFAULT_MAX_BATCH_BYTES
        )

    def download_oss_files(self, oss_urls: list[str], allow_partial: bool = False) -> dict:
        if not isinstance(allow_partial, bool):
            raise ValidationError("allow_partial must be a boolean.")
        urls = self._validate_urls(oss_urls)
        if len(urls) > self._max_urls:
            raise ValidationError(f"oss_urls exceeds maximum count {self._max_urls}.")
        job_workspace = self._root / "contract-general-mcp" / f"job_{uuid4().hex}"
        job_workspace.mkdir(parents=True, exist_ok=False)
        try:
            files = []
            failures = []
            batch_size = 0
            for url in urls:
                try:
                    downloaded = self._download(
                        url,
                        job_workspace,
                        min(self._max_file_bytes, self._max_batch_bytes - batch_size),
                    )
                except Exception as exc:
                    if not allow_partial:
                        raise
                    failures.append(
                        {"source_url": self._safe_source_url(url), "reason": str(exc)}
                    )
                    continue
                files.append(downloaded)
                batch_size += downloaded["size_bytes"]
            if not files:
                raise DownloadError("all downloads failed.")
        except Exception:
            shutil.rmtree(job_workspace, ignore_errors=True)
            raise
        return {
            "workspace_path": str(job_workspace.resolve()),
            "file_count": len(files),
            "files": files,
            "status": "PARTIAL_SUCCESS" if failures else "SUCCESS",
            "failures": failures,
        }

    def _validate_urls(self, oss_urls: list[str]) -> list[str]:
        if not isinstance(oss_urls, list) or not oss_urls:
            raise ValidationError("oss_urls must be a non-empty array.")
        urls: list[str] = []
        for index, value in enumerate(oss_urls):
            if not isinstance(value, str) or not value.strip():
                raise ValidationError(f"oss_urls[{index}] must be a non-empty string.")
            url = value.strip()
            if urlsplit(url).scheme not in {"http", "https"}:
                raise ValidationError(f"oss_urls[{index}] must use http or https.")
            self._validate_target(url)
            urls.append(url)
        return urls

    def _download(self, url: str, workspace: Path, byte_limit: int) -> dict:
        if byte_limit <= 0:
            raise DownloadError("download batch size limit exceeded.")
        try:
            with self._request_with_safe_redirects(url) as response:
                response.raise_for_status()
                declared_length = response.headers.get("Content-Length")
                if declared_length is not None:
                    try:
                        declared_bytes = int(declared_length)
                    except ValueError as exc:
                        raise DownloadError("download response has invalid Content-Length.") from exc
                    if declared_bytes < 0 or declared_bytes > byte_limit:
                        raise DownloadError(f"download exceeds byte limit {byte_limit}.")
                file_name = self._response_file_name(response, url)
                destination = self._unique_destination(workspace, file_name)
                # Short temp names avoid NAME_MAX overflow when the final name is long.
                temporary = workspace / f".part_{uuid4().hex}"
                digest = hashlib.sha256()
                size_bytes = 0
                try:
                    with temporary.open("wb") as file_obj:
                        for chunk in response.iter_content(chunk_size=CHUNK_SIZE_BYTES):
                            if not chunk:
                                continue
                            file_obj.write(chunk)
                            digest.update(chunk)
                            size_bytes += len(chunk)
                            if size_bytes > byte_limit:
                                raise DownloadError(f"download exceeds byte limit {byte_limit}.")
                    temporary.replace(destination)
                except Exception:
                    temporary.unlink(missing_ok=True)
                    raise
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip()
                return {
                    "source_url": self._safe_source_url(url),
                    "workspace_path": str(destination.resolve()),
                    "file_name": destination.name,
                    "extension": destination.suffix,
                    "content_type": content_type,
                    "size_bytes": size_bytes,
                    "sha256": digest.hexdigest(),
                    "has_extractable_text": self._has_extractable_text(destination, content_type),
                }
        except requests.RequestException as exc:
            raise DownloadError(
                f"failed to download OSS URL {self._safe_source_url(url)}: {exc}"
            ) from exc

    def _request_with_safe_redirects(self, url: str) -> requests.Response:
        current_url = url
        for _redirect in range(MAX_REDIRECTS + 1):
            self._validate_target(current_url)
            response = requests.get(
                current_url,
                stream=True,
                timeout=DOWNLOAD_TIMEOUT_SECONDS,
                allow_redirects=False,
            )
            if response.is_redirect or response.is_permanent_redirect:
                location = response.headers.get("Location")
                response.close()
                if not location:
                    raise DownloadError("download redirect is missing Location header.")
                current_url = requests.compat.urljoin(current_url, location)
                continue
            return response
        raise DownloadError(f"download exceeded maximum redirects {MAX_REDIRECTS}.")

    def _validate_target(self, url: str) -> None:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValidationError("download URL must contain a valid http(s) host.")
        if parsed.username or parsed.password:
            raise ValidationError("download URL must not contain user credentials.")
        hostname = parsed.hostname.rstrip(".").lower()
        if self._allowed_hosts and not any(
            hostname == allowed or (allowed.startswith(".") and hostname.endswith(allowed))
            for allowed in self._allowed_hosts
        ):
            raise ValidationError(f"download host is not allowed: {hostname}")
        if self._allow_private_network:
            return
        try:
            addresses = {
                item[4][0].split("%", 1)[0]
                for item in socket.getaddrinfo(hostname, parsed.port or 443, type=socket.SOCK_STREAM)
            }
        except socket.gaierror as exc:
            raise ValidationError(f"download host cannot be resolved: {hostname}") from exc
        if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
            raise ValidationError(f"download host resolves to a non-public address: {hostname}")

    def _response_file_name(self, response: requests.Response, url: str) -> str:
        content_disposition = response.headers.get("Content-Disposition")
        if content_disposition:
            message = Message()
            message["Content-Disposition"] = content_disposition
            header_name = message.get_filename()
            if header_name:
                return self._sanitize_file_name(header_name)
        url_name = Path(unquote(urlsplit(url).path)).name
        return self._sanitize_file_name(url_name or f"download_{uuid4().hex}")

    @staticmethod
    def _sanitize_file_name(file_name: str) -> str:
        # Content-Disposition / OSS keys often arrive percent-encoded; decode before length checks.
        sanitized = INVALID_FILE_NAME_CHARS.sub("_", Path(unquote(file_name)).name).rstrip(". ")
        if not sanitized:
            return f"download_{uuid4().hex}"
        if len(sanitized.encode("utf-8")) <= MAX_FILE_NAME_BYTES:
            return sanitized
        # Rare ultra-long names: keep a short hash + extension only.
        suffix = Path(sanitized).suffix
        if len(suffix.encode("utf-8")) > 32:
            suffix = ""
        digest = hashlib.sha256(sanitized.encode("utf-8")).hexdigest()[:16]
        return f"download_{digest}{suffix}"

    @staticmethod
    def _safe_source_url(url: str) -> str:
        parsed = urlsplit(url)
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))

    @staticmethod
    def _unique_destination(directory: Path, file_name: str) -> Path:
        destination = directory / file_name
        if not destination.exists():
            return destination
        index = 1
        while True:
            candidate = directory / f"{destination.stem}_{index}{destination.suffix}"
            if not candidate.exists():
                return candidate
            index += 1

    @classmethod
    def _has_extractable_text(cls, path: Path, content_type: str) -> bool:
        extension = path.suffix.lower()
        normalized_content_type = content_type.lower()
        if extension == ".pdf" or normalized_content_type in PDF_CONTENT_TYPES:
            return cls._pdf_has_extractable_text(path)
        if normalized_content_type.startswith("image/") or extension in IMAGE_EXTENSIONS:
            return False
        return extension in TEXT_DOCUMENT_EXTENSIONS or normalized_content_type in TEXT_DOCUMENT_CONTENT_TYPES

    @classmethod
    def _pdf_has_extractable_text(cls, path: Path) -> bool:
        try:
            reader = PdfReader(str(path))
            for page in reader.pages:
                if (page.extract_text() or "").strip():
                    return True
            return False
        except Exception as exc:
            logger.warning("failed to inspect PDF extractable text for %s: %s", path, exc)
            return False


def _positive_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValidationError(f"{name} must be a positive integer.") from exc
    if value <= 0:
        raise ValidationError(f"{name} must be a positive integer.")
    return value
