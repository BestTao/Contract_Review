import io
import os
import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol
from uuid import uuid4

from contract_mcp.errors import ConfigurationError, ObjectStorageError


DEFAULT_REGION = "us-east-1"
DEFAULT_OCR_PREFIX = "ocr"
DEFAULT_PRESIGNED_TTL_SECONDS = 86400
MAX_PRESIGNED_TTL_SECONDS = 604800
ENDPOINT_PATTERN = re.compile(r"^[^/:?#\s]+(?::\d+)?$")


class ObjectStorage(Protocol):
    bucket: str
    prefix: str
    ttl_seconds: int

    def upload(self, object_key: str, data: bytes, mime_type: str) -> None: ...

    def presign_get(self, object_key: str) -> str: ...

    def delete(self, object_key: str) -> None: ...


@dataclass(frozen=True)
class MinioSettings:
    endpoint: str
    public_endpoint: str
    access_key: str
    secret_key: str
    bucket: str
    region: str
    secure: bool
    public_secure: bool
    prefix: str
    ttl_seconds: int

    @classmethod
    def from_env(cls) -> "MinioSettings":
        endpoint = _required_env("MINIO_ENDPOINT")
        public_endpoint = _required_env("MINIO_PUBLIC_ENDPOINT")
        access_key = _required_env("MINIO_ACCESS_KEY")
        secret_key = _required_env("MINIO_SECRET_KEY")
        bucket = _required_env("MINIO_BUCKET")
        _validate_endpoint(endpoint, "MINIO_ENDPOINT")
        _validate_endpoint(public_endpoint, "MINIO_PUBLIC_ENDPOINT")
        secure = _bool_env("MINIO_SECURE", False)
        public_secure = _bool_env("MINIO_PUBLIC_SECURE", secure)
        prefix = os.getenv("CONTRACT_OCR_MINIO_PREFIX", DEFAULT_OCR_PREFIX).strip().strip("/")
        _validate_prefix(prefix)
        ttl_seconds = _bounded_int_env(
            "CONTRACT_OCR_PRESIGNED_TTL_SECONDS",
            DEFAULT_PRESIGNED_TTL_SECONDS,
            1,
            MAX_PRESIGNED_TTL_SECONDS,
        )
        return cls(
            endpoint=endpoint,
            public_endpoint=public_endpoint,
            access_key=access_key,
            secret_key=secret_key,
            bucket=bucket,
            region=os.getenv("MINIO_REGION", DEFAULT_REGION).strip() or DEFAULT_REGION,
            secure=secure,
            public_secure=public_secure,
            prefix=prefix,
            ttl_seconds=ttl_seconds,
        )


class MinioObjectStorage:
    def __init__(self, settings: MinioSettings) -> None:
        try:
            from minio import Minio
        except ImportError as exc:
            raise ConfigurationError("minio Python SDK is required for OCR object storage.") from exc
        self.bucket = settings.bucket
        self.prefix = settings.prefix
        self.ttl_seconds = settings.ttl_seconds
        self._upload_client = Minio(
            settings.endpoint,
            access_key=settings.access_key,
            secret_key=settings.secret_key,
            secure=settings.secure,
            region=settings.region,
        )
        self._public_client = Minio(
            settings.public_endpoint,
            access_key=settings.access_key,
            secret_key=settings.secret_key,
            secure=settings.public_secure,
            region=settings.region,
        )

    @classmethod
    def from_env(cls) -> "MinioObjectStorage":
        return cls(MinioSettings.from_env())

    def upload(self, object_key: str, data: bytes, mime_type: str) -> None:
        try:
            self._upload_client.put_object(
                self.bucket,
                object_key,
                io.BytesIO(data),
                len(data),
                content_type=mime_type,
            )
        except Exception as exc:
            raise ObjectStorageError(
                f"MinIO upload failed for bucket {self.bucket}, object {object_key}."
            ) from exc

    def presign_get(self, object_key: str) -> str:
        try:
            return self._public_client.presigned_get_object(
                self.bucket,
                object_key,
                expires=timedelta(seconds=self.ttl_seconds),
            )
        except Exception as exc:
            raise ObjectStorageError(
                f"MinIO URL signing failed for bucket {self.bucket}, object {object_key}."
            ) from exc

    def delete(self, object_key: str) -> None:
        try:
            self._upload_client.remove_object(self.bucket, object_key)
        except Exception as exc:
            raise ObjectStorageError(
                f"MinIO delete failed for bucket {self.bucket}, object {object_key}."
            ) from exc

    def startup_probe(self) -> None:
        object_key = f"{self.prefix}/_startup_probe/{uuid4().hex}"
        uploaded = False
        try:
            try:
                self.upload(object_key, b"", "application/octet-stream")
                uploaded = True
            except Exception as exc:
                raise ConfigurationError(
                    f"MinIO startup probe upload failed for bucket {self.bucket}."
                ) from exc
            try:
                self.presign_get(object_key)
            except Exception as exc:
                raise ConfigurationError(
                    f"MinIO startup probe signing failed for bucket {self.bucket}."
                ) from exc
        finally:
            if uploaded:
                try:
                    self.delete(object_key)
                except Exception as exc:
                    raise ConfigurationError(
                        f"MinIO startup probe delete failed for bucket {self.bucket}."
                    ) from exc


def _required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigurationError(f"MinIO configuration invalid: {name} is required.")
    return value


def _validate_endpoint(value: str, name: str) -> None:
    if not ENDPOINT_PATTERN.fullmatch(value):
        raise ConfigurationError(
            f"MinIO configuration invalid: {name} must be host[:port] without scheme or path."
        )


def _bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized == "true":
        return True
    if normalized == "false":
        return False
    raise ConfigurationError(f"MinIO configuration invalid: {name} must be true or false.")


def _bounded_int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"MinIO configuration invalid: {name} must be an integer.") from exc
    if value < minimum or value > maximum:
        raise ConfigurationError(
            f"MinIO configuration invalid: {name} must be between {minimum} and {maximum}."
        )
    return value


def _validate_prefix(prefix: str) -> None:
    parts = prefix.split("/")
    if not prefix or "\\" in prefix or any(part in {"", ".", ".."} for part in parts):
        raise ConfigurationError(
            "MinIO configuration invalid: CONTRACT_OCR_MINIO_PREFIX must be a safe object prefix."
        )
