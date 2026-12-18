from __future__ import annotations

import contextvars
import json
import os
from dataclasses import dataclass
from typing import Mapping


class AuthError(RuntimeError):
    pass


@dataclass(frozen=True)
class Identity:
    tenant_id: str
    user_id: str

    @property
    def owner_key(self) -> str:
        return f"{self.tenant_id}|{self.user_id}"


_current_identity: contextvars.ContextVar[Identity | None] = contextvars.ContextVar(
    "contract_review_identity", default=None
)


def current_identity() -> Identity:
    return _current_identity.get() or Identity("local", "local")


def set_current_identity(identity: Identity | None):
    return _current_identity.set(identity)


def reset_current_identity(token) -> None:
    _current_identity.reset(token)


class TokenAuthenticator:
    """Bearer-token mapping loaded from CONTRACT_REVIEW_API_TOKENS.

    Format: {"token": {"tenant": "tenant-a", "user": "alice"}}
    The special token "local" is never accepted; use allow_anonymous only on a
    loopback-only development server.
    """

    def __init__(
        self, tokens: Mapping[str, Identity], *, allow_anonymous: bool = False
    ) -> None:
        self._tokens = dict(tokens)
        self.allow_anonymous = allow_anonymous

    @property
    def has_tokens(self) -> bool:
        return bool(self._tokens)

    def with_anonymous(self) -> "TokenAuthenticator":
        return TokenAuthenticator(self._tokens, allow_anonymous=True)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "TokenAuthenticator":
        env = os.environ if env is None else env
        raw = (env.get("CONTRACT_REVIEW_API_TOKENS") or "").strip()
        tokens: dict[str, Identity] = {}
        if raw:
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise AuthError("CONTRACT_REVIEW_API_TOKENS is not valid JSON") from exc
            if not isinstance(payload, dict):
                raise AuthError("CONTRACT_REVIEW_API_TOKENS must be an object")
            for token, value in payload.items():
                if not isinstance(token, str) or not token:
                    continue
                if isinstance(value, str) and ":" in value:
                    tenant, user = value.split(":", 1)
                elif isinstance(value, dict):
                    tenant = value.get("tenant")
                    user = value.get("user")
                else:
                    raise AuthError("token mapping must be 'tenant:user' or an object")
                if not isinstance(tenant, str) or not tenant.strip():
                    raise AuthError("token mapping tenant is required")
                if not isinstance(user, str) or not user.strip():
                    raise AuthError("token mapping user is required")
                tokens[token] = Identity(tenant.strip(), user.strip())
        allow = (env.get("CONTRACT_REVIEW_ALLOW_ANONYMOUS") or "").strip().lower() in {
            "1", "true", "yes", "on"
        }
        return cls(tokens, allow_anonymous=allow)

    def authenticate(self, authorization: str | None) -> Identity:
        token = ""
        if authorization:
            scheme, _, value = authorization.partition(" ")
            if scheme.lower() == "bearer":
                token = value.strip()
        if token and token in self._tokens:
            return self._tokens[token]
        if not token and self.allow_anonymous:
            return Identity("local", "local")
        raise AuthError("missing or invalid bearer token")
