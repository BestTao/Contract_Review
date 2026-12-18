import json

import pytest

from contract_review_app.auth import AuthError, TokenAuthenticator


def test_token_mapping_to_tenant_and_user() -> None:
    auth = TokenAuthenticator.from_env(
        {
            "CONTRACT_REVIEW_API_TOKENS": json.dumps(
                {"tok-1": {"tenant": "tenant-a", "user": "alice"}}
            )
        }
    )
    identity = auth.authenticate("Bearer tok-1")
    assert identity.tenant_id == "tenant-a"
    assert identity.user_id == "alice"
    with pytest.raises(AuthError):
        auth.authenticate("Bearer wrong")


def test_anonymous_only_when_enabled() -> None:
    auth = TokenAuthenticator({}, allow_anonymous=False)
    with pytest.raises(AuthError):
        auth.authenticate(None)
    anonymous = TokenAuthenticator({}, allow_anonymous=True)
    assert anonymous.authenticate(None).tenant_id == "local"
