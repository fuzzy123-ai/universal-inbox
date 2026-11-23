import httpx
import hashlib
import json
import os
import pytest
from fastapi.testclient import TestClient
from universal_inbox.app import create_app
from universal_inbox.paperless import Paperless
from universal_inbox.paperless import bound_account
from universal_inbox.store import Store


@pytest.mark.parametrize("status,payload,expected", [
    (200, {"user": {"username": "fixture-import"}, "email": "not-for-ui@example.invalid", "secret": "never-project"}, "fixture-import"),
    (403, {"user": {"username": "not-authenticated"}}, None),
    (200, {"user": {"username": "bad\nname"}}, None),
    (200, {"user": {"username": "a" * 151}}, None),
    (200, {"user": {"username": "<script>"}}, None),
    (200, {"user": {"username": "valid"}, "large": "x" * 17000}, None),
])
def test_only_token_owner_username_is_projected_and_cached(status, payload, expected):
    paths = []
    def handler(request):
        paths.append(request.url.path)
        return httpx.Response(status, json=payload)
    service = Paperless("a" * 40, transport=httpx.MockTransport(handler))
    try:
        assert service.identity() == expected
        assert service.identity() == expected
        assert paths == ["/api/ui_settings/"]
    finally:
        service.close()


def test_managed_username_is_owner_only_and_not_other_profile_fields(tmp_path):
    service = Paperless("a" * 40, transport=httpx.MockTransport(lambda request:
        httpx.Response(200, json={"user": {"username": "fixture-import"}, "email": "private@example.invalid"})))
    try:
        with Store(tmp_path / "data") as store, TestClient(create_app(store, 45999, "local-test-session", paperless=service), base_url="http://127.0.0.1:45999") as client:
            assert client.get("/api/connections").status_code == 401
            result = client.get("/api/connections", headers={"Authorization": "Bearer local-test-session"})
            assert result.json()["connections"]["paperless"]["username"] == "fixture-import"
            assert "private@example.invalid" not in result.text
    finally:
        service.close()


@pytest.mark.parametrize("status,expected", [(403, "fixture-bound"), (401, None), (404, None), (500, None)])
def test_private_binding_does_not_mask_auth_failure(status, expected):
    service = Paperless("a" * 40, transport=httpx.MockTransport(lambda request: httpx.Response(status)), account_identity="fixture-bound")
    try:
        assert service.identity() == expected
    finally:
        service.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX production socket sidecar; exercised in Debian image")
def test_account_binding_invalidates_on_token_rotation_and_untrusted_file(tmp_path):
    token = "a" * 40
    identity = tmp_path / "account-identity.json"
    identity.write_text(json.dumps({"username": "fixture-bound", "token_sha256": hashlib.sha256(token.encode()).hexdigest()}))
    identity.chmod(0o600)
    assert bound_account(token, identity) == "fixture-bound"
    assert bound_account("b" * 40, identity) is None
    identity.chmod(0o644)
    assert bound_account(token, identity) is None
    identity.chmod(0o600)
    link = tmp_path / "linked.json"
    link.symlink_to(identity)
    assert bound_account(token, link) is None
    identity.write_text('{"username":"fixture","token_sha256":"bad"}')
    assert bound_account(token, identity) is None
