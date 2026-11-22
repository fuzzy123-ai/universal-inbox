from json import dumps
from time import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from universal_inbox.access import CloudflareAccess
from universal_inbox.app import create_app
from universal_inbox.intranet import MobileTunnel
from universal_inbox.store import Store


TEAM = "synthetic-team"
AUDIENCE = "a" * 64
ORIGIN = "https://inbox.example.com"
OWNER = "http://127.0.0.1:42000"
OWNER_AUTH = {"Authorization": "Bearer synthetic-owner"}
ASSERTION_HEADER = "CF-Access-Jwt-Assertion"


def write_keys(path, key, kid):
    public = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    pending = path.with_suffix(".tmp")
    pending.write_text(dumps({"keys": [dict(public, kid=kid, alg="RS256", use="sig")]}), encoding="utf-8")
    pending.replace(path)


@pytest.fixture
def access_fixture(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "access.json"
    write_keys(path, key, "initial")
    verifier = CloudflareAccess(TEAM, AUDIENCE, path)

    def token(*, signing_key=key, kid="initial", **values):
        now = int(time())
        claims = {
            "iss": verifier.issuer, "aud": [AUDIENCE], "iat": now - 10, "nbf": now - 10,
            "exp": now + 3600, "type": "app", "sub": "synthetic-user", "email": "fixture@example.com",
        }
        claims.update(values)
        return jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": kid})

    return verifier, token, path


@pytest.mark.parametrize("claims", [
    {"aud": ["b" * 64]}, {"iss": "https://other.cloudflareaccess.com"},
    {"exp": 10}, {"nbf": 4102444800}, {"sub": ""}, {"email": ""},
    {"type": "org"},
])
def test_denies_access_without_a_matching_user_token(access_fixture, claims):
    verifier, token, _ = access_fixture
    verified = verifier.valid([(b"cf-access-jwt-assertion", token(**claims).encode())])
    assert verified is False


def test_verify_assertion_and_reload_rotated_keys(access_fixture):
    verifier, token, path = access_fixture
    start = (b"cf-access-jwt-assertion", token().encode())
    verified = verifier.valid([start])
    assert verified is True
    rotated = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    replacement = (start[0], token(signing_key=rotated, kid="new").encode())
    wrong_key = (start[0], token(signing_key=rotated).encode())
    rejected = [
        verifier.valid([start, start]),
        verifier.valid([(b"cookie", b"CF_Authorization=" + start[1])]),
        verifier.valid([(start[0], b"invalid")]),
        verifier.valid([wrong_key]),
        verifier.valid([replacement]),
    ]
    assert rejected == [False] * 5
    write_keys(path, rotated, "new")
    current = verifier.valid([replacement])
    old = verifier.valid([start])
    assert (current, old) == (True, False)
    path.unlink()
    verified = verifier.valid([replacement])
    assert verified is False


def test_cloudflare_access_without_local_password_or_pairing(tmp_path, access_fixture):
    verifier, token, _ = access_fixture
    headers = {ASSERTION_HEADER: token(), "Origin": ORIGIN}
    with Store(tmp_path / "inbox") as store:
        app = create_app(store, 42000, "synthetic-owner", android_web_app=True,
                         mobile_tunnel=MobileTunnel("inbox.example.com"), cloudflare_access=verifier)
        with TestClient(app, base_url=OWNER) as owner, TestClient(app.mobile_socket, base_url="http://inbox.example.com") as phone:
            assert phone.get("/manifest.webmanifest").status_code == 200
            assert phone.get("/android/").status_code == 401
            assert phone.get("/api/android/session").json()["error"]["code"] == "login_required"
            assert owner.get("/android/", headers={**headers, "Host": "inbox.example.com"}).status_code == 403
            home = phone.get("/android/", headers=headers)
            assert home.status_code == 200 and b"Dokument scannen" in home.content and b'id="inbox-password"' not in home.content
            root = phone.get("/", headers=headers, follow_redirects=False)
            assert root.status_code == 303 and root.headers["location"] == "/android/"
            assert b'class="session-menu"' in home.content and b"/cdn-cgi/access/logout" in home.content
            assert phone.post("/auth/login", headers=headers).status_code == 404
            assert phone.get("/api/items", headers={**OWNER_AUTH, **headers}).status_code == 404
            assert phone.post("/api/android/pair-code", headers=headers, json={}).status_code == 404
            assert phone.get("/api/android/session", headers=headers).json()["managed_by"] == "cloudflare"
            assert phone.get("/api/android/paperless-tags", headers=headers).status_code == 200
            assert phone.post("/api/android/pair", headers=headers, json={"code": "A" * 12}).status_code == 404
            assert owner.get("/api/android/owner", headers=OWNER_AUTH).json()["managed_by"] == "cloudflare"
            assert owner.post("/api/android/pair-code", headers={**OWNER_AUTH, "Origin": OWNER}, json={}).status_code == 404
            endpoint = "/api/android/upload?filename=passkey-test.txt"
            assert phone.post(endpoint, headers={"Origin": ORIGIN}, content=b"synthetic").status_code == 401
            assert phone.post(endpoint, headers={**headers, "Origin": "https://other.example"}, content=b"fixture").status_code == 403
            assert phone.post(endpoint + "&relative_path=fixture", headers=headers, content=b"synthetic").status_code == 400
            assert phone.post(endpoint, headers=headers, content=b"synthetic").json() == {"saved": True, "duplicate": False}
            result = phone.post(endpoint, headers={**headers, "X-Inbox-History": "1"}, content=b"synthetic").json()
            assert result["saved"] and result["duplicate"]
            history = "/api/android/history"
            receipt_header = {"X-Inbox-Receipt": result["history_receipt"]}
            assert phone.get(history, headers=receipt_header).status_code == 401
            other = {ASSERTION_HEADER: token(sub="other-user"), **receipt_header}
            assert phone.get(history + "/file", headers=other).status_code == 404
            assert phone.get(history, headers={**headers, "X-Inbox-Receipt": "A" * 43}).status_code == 404
            confirmed = {ASSERTION_HEADER: token(), **receipt_header}
            assert phone.get(history, headers=confirmed).json() == {"available": True, "size_bytes": 9}
            original = phone.get(history + "/file", headers=confirmed)
            assert original.content == b"synthetic"
            assert original.headers["content-type"] == "application/octet-stream"
            assert original.headers["content-disposition"] == "attachment"
            assert owner.get("/api/items", headers=OWNER_AUTH).json()["total"] == 1


def test_mobile_upload_rechecks_cloudflare_before_publishing(tmp_path, access_fixture, monkeypatch):
    verifier, token, _ = access_fixture
    current_assertion = token()
    principal = verifier.principal
    checks = 0

    def expire_before_publish(headers):
        nonlocal checks
        checks += 1
        return principal(headers) if checks == 1 else None

    monkeypatch.setattr(verifier, "principal", expire_before_publish)
    with Store(tmp_path / "inbox") as store:
        app = create_app(store, 42000, "synthetic-owner", android_web_app=True,
                         mobile_tunnel=MobileTunnel("inbox.example.com"), cloudflare_access=verifier)
        with TestClient(app, base_url=OWNER) as owner, TestClient(app.mobile_socket, base_url="http://inbox.example.com") as phone:
            result = phone.post("/api/android/upload?filename=expired.txt", content=b"synthetic",
                                headers={ASSERTION_HEADER: current_assertion, "Origin": ORIGIN})
            assert result.status_code == 401 and result.json()["error"]["code"] == "login_required"
            assert checks == 2
            assert owner.get("/api/items", headers=OWNER_AUTH).json()["total"] == 0
