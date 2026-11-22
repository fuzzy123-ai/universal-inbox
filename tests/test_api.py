import asyncio
import hashlib
import json
import secrets
import sqlite3
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from universal_inbox import __version__
from universal_inbox.app import create_app
from universal_inbox.store import Store


HOST = "127.0.0.1:38179"
ORIGIN = f"http://{HOST}"


@pytest.fixture
def api(tmp_path):
    token = secrets.token_urlsafe(32)
    with Store(tmp_path / "data", upload_limit=16) as store:
        app = create_app(store, 38179, token, web_root=tmp_path / "web")
        with TestClient(app, base_url=ORIGIN) as client:
            yield app, client, {"Authorization": f"Bearer {token}"}, store


def test_local_host_origin_and_bearer(api):
    _, client, auth, _ = api
    health = client.get("/api/health")
    assert health.json() == {"product": "universal-inbox", "version": __version__, "readiness": "api_only"}
    assert auth["Authorization"][7:] not in health.text
    assert health.headers["cache-control"] == "no-store"
    assert health.headers["x-content-type-options"] == "nosniff"
    assert client.get("/api/items").json()["error"]["code"] == "unauthorized"
    assert client.get("/api/capabilities").status_code == 401
    assert client.get("/api/items", headers={**auth, "Host": "host.invalid"}).status_code == 403
    assert client.get("/api/items", headers={**auth, "Origin": "null"}).status_code == 403
    assert client.get("/api/items", headers={**auth, "Origin": ORIGIN + "0"}).status_code == 403
    assert client.get("/api/items", headers={**auth, "Origin": ORIGIN}).status_code == 200
    assert client.get("/api/health", headers=[("Host", HOST), ("Host", HOST)]).status_code == 403
    assert client.get("/api/items", headers=list(auth.items()) * 2).status_code == 401
    assert "access-control-allow-origin" not in health.headers
    assert client.get("/").json()["error"]["code"] == "ui_unavailable"


def test_filename_and_download_are_safe_for_arbitrary_files(api):
    _, client, auth, store = api
    original = b"MZ\x00\x01\xfe"
    response = client.post(
        "/api/items",
        params={"filename": "../x\\CON.\r\nexe", "relative_path": "..\\fake"},
        content=original,
        headers=auth,
    )
    assert response.status_code == 200
    item = response.json()["item"]
    assert item["filename"] == "CON.exe"
    assert item["relative_path"] == "../fake"
    assert item["status"] == "stored"
    assert item["family"] == "dangerous"
    assert item["sha256"] == hashlib.sha256(original).hexdigest()
    assert sorted(path.name for path in store.originals.iterdir()) == [item["id"]]

    endpoint = f"/api/items/{item['id']}"
    assert client.get(endpoint + "/download").status_code == 401
    download = client.get(endpoint + "/download", headers=auth)
    assert download.content == original
    assert download.headers["content-type"] == "application/octet-stream"
    assert download.headers["content-disposition"] == "attachment; filename=\"download\"; filename*=UTF-8''_CON.exe"
    assert client.get("/api/items/invalid/download", headers=auth).status_code == 404
    assert client.get("/api/items/%2e%2e%2fstorage/download", headers=auth).status_code == 404
    assert client.get(endpoint + "/preview", headers=auth).json()["kind"] == "unavailable"
    analysed = client.post(endpoint + "/analyse", headers=auth).json()["item"]
    assert analysed["status"] == "needs_review"
    assert analysed["reason_codes"] == ["dangerous_type_blocked"]
    assert client.post(endpoint + "/analyse", headers=auth).json()["item"] == analysed
    assert client.get(endpoint + "/download", headers=auth).content == original


def test_text_search_filter_duplicate_and_pagination(api):
    _, client, auth, _ = api
    data = "Straße".encode()
    first = client.post("/api/items", params={"filename": "Änderung.txt"}, content=data, headers=auth).json()
    same = client.post("/api/items", params={"filename": "second.png"}, content=data, headers=auth).json()
    assert not first["duplicate"]
    assert same == {"duplicate": True, "item": first["item"]}
    endpoint = "/api/items/" + first["item"]["id"]
    assert client.post(endpoint + "/analyse", headers=auth).json()["item"]["status"] == "ready"
    assert client.get(endpoint + "/preview", headers=auth).json() == {
        "kind": "text", "text": "Straße", "truncated": False, "reason": None,
    }
    assert client.get(endpoint + "/download", headers=auth).headers["content-disposition"].endswith("%C3%84nderung.txt")

    second = client.post("/api/items", params={"filename": "empty.bin"}, content=b"", headers=auth).json()["item"]
    assert client.get("/api/items", params={"limit": 1}, headers=auth).json() == {"items": [second], "total": 2}
    page = client.get("/api/items", params={"limit": 1, "offset": 1}, headers=auth).json()
    assert page["items"][0]["id"] == first["item"]["id"]
    for query in ("STRASSE", "änderung"):
        result = client.get("/api/items", params={"q": query, "status": "ready"}, headers=auth).json()
        assert result["total"] == 1
        assert result["items"][0]["id"] == first["item"]["id"]
    assert client.get("/api/items", params={"q": "%"}, headers=auth).json()["total"] == 0
    assert client.get("/api/items", params={"limit": 0}, headers=auth).status_code == 400
    assert client.get("/api/items", params={"status": "bogus"}, headers=auth).status_code == 400
    assert client.get("/api/capabilities", headers=auth).json()["connectors"] == {
        "paperless": "unconfigured", "nextcloud": "unconfigured", "telegram": "unconfigured",
    }


@pytest.mark.parametrize("detail_first", [True, False])
def test_analysis_final_write_failure_is_reconciled_on_status_reads(api, monkeypatch, detail_first):
    _, client, auth, store = api
    original = b"retry fixture"
    response = client.post("/api/items?filename=fixture.txt", content=original, headers=auth)
    assert response.status_code == 200
    endpoint = "/api/items/" + response.json()["item"]["id"]
    failed_attempts = []
    with monkeypatch.context() as patch:
        def blocked(_item_id, result):
            failed_attempts.append(result.status)
            raise sqlite3.OperationalError()

        patch.setattr(store, "_complete_analysis", blocked)
        failed = client.post(endpoint + "/analyse", headers=auth)
        assert failed.status_code == 503
    assert failed_attempts == ["ready", "failed"]

    def read_detail():
        return client.get(endpoint, headers=auth).json()["item"]

    def read_failed():
        listed = client.get("/api/items?status=failed", headers=auth).json()
        assert listed["total"] == 1
        return listed["items"][0]

    first, second = (read_detail(), read_failed()) if detail_first else (read_failed(), read_detail())
    assert first == second
    assert first["status"] == "failed"
    assert first["reason_codes"] == ["analysis_failed"]
    assert client.get("/api/items?status=processing", headers=auth).json()["total"] == 0
    assert client.get(endpoint + "/download", headers=auth).content == original
    assert client.post(endpoint + "/analyse", headers=auth).json()["item"]["status"] == "ready"


def _send_stream(app, auth, events):
    async def execute():
        messages = []
        request_events = iter(events)

        async def receive():
            return next(request_events)

        async def send(message):
            messages.append(message)

        endpoint = "/api/items"
        await app({
            "type": "http", "http_version": "1.1", "method": "POST",
            "scheme": "http", "path": endpoint, "raw_path": endpoint.encode(),
            "root_path": "", "query_string": urlencode({"filename": "stream.txt"}).encode(),
            "headers": [(b"host", HOST.encode()), (b"authorization", auth["Authorization"].encode())],
            "client": ("127.0.0.1", 12345), "server": ("127.0.0.1", 38179),
        }, receive, send)
        return messages[0]["status"], json.loads(messages[1]["body"])

    return asyncio.run(execute())


@pytest.mark.parametrize(("last", "status", "code"), [
    ({"type": "http.disconnect"}, 400, "upload_interrupted"),
    ({"type": "http.request", "body": b"x" * 9, "more_body": False}, 413, "upload_too_large"),
])
def test_interrupted_and_oversized_streams_leave_no_metadata_or_parts(api, last, status, code):
    app, client, auth, store = api
    assert client.post("/api/items?filename=x", content=b"x" * 17, headers=auth).status_code == 413
    actual, payload = _send_stream(app, auth, [
        {"type": "http.request", "body": b"x" * 8, "more_body": True}, last,
    ])
    assert actual == status
    assert payload["error"]["code"] == code
    assert list(store.staging.iterdir()) == []
    assert list(store.originals.iterdir()) == []
    assert client.get("/api/items", headers=auth).json()["total"] == 0


def test_static_bundle_is_separate_from_storage(tmp_path):
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<title>Inbox</title>", encoding="utf-8")
    (web / "app.js").write_text("void 0;", encoding="utf-8")
    (web / ".private.js").write_text("void 0;", encoding="utf-8")
    with Store(tmp_path / "data") as store:
        app = create_app(store, 38179, secrets.token_urlsafe(32), web_root=web)
        with TestClient(app, base_url=ORIGIN) as client:
            assert client.get("/api/health").json()["readiness"] == "ready"
            page = client.get("/")
            assert page.status_code == 200
            assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
            assert client.get("/app.js").headers["content-type"].startswith("text/javascript")
            assert client.get("/.private.js").status_code == 404
            assert client.get("/data/inbox.sqlite3").status_code == 404
