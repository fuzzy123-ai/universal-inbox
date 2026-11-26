import base64
import os
from time import monotonic, sleep

import httpx
from fastapi.testclient import TestClient

from universal_inbox.app import create_app
from universal_inbox.connections import Connections
from universal_inbox.nextcloud import Nextcloud
from universal_inbox.paperless import Paperless
from universal_inbox.store import Store

HOST = "http://127.0.0.1:45999"
AUTH = {"Authorization": "Bearer local-test-session"}
WRITE = {**AUTH, "Origin": HOST}
PASSWORD = "synthetic-test-password"
TOKEN = "d" * 40
TASK = "2ef3f4bb-8f14-4301-81dd-f115c724a8c6"
DAV = b"""<d:multistatus xmlns:d="DAV:"><d:response><d:propstat>
<d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop>
<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>"""
NEXTCLOUD = {"username": "fixture-inbox", "secret": PASSWORD, "folder": "Universal Inbox"}
PAPERLESS = {"secret": TOKEN, "mode": "automatic"}
PORTS = {"nextcloud": 45611, "paperless": 45612}


def call(client, name, action, data=None):
    return client.post(f"/api/connections/{name}/{action}", headers=WRITE, json={} if data is None else data)


def view(client, name):
    return client.get("/api/connections", headers=AUTH).json()["connections"][name]


def upload(client, name, data):
    reply = client.post("/api/items", headers=AUTH, params={"filename": name}, content=data)
    assert reply.status_code == 200
    return reply.json()["item"]["id"]


def wait_until(check, timeout=8):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if check():
            return
        sleep(.05)
    assert check()


def test_connection_api_requires_owner_origin_and_fixed_profile(tmp_path):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(207, content=DAV)

    with Store(tmp_path / "data") as store:
        manager = Connections(store, PORTS, transport=lambda _: httpx.MockTransport(handler))
        with TestClient(create_app(store, 45999, "local-test-session", connections=manager), base_url=HOST) as client:
            endpoint = "/api/connections/nextcloud/test"
            assert client.get("/api/connections").status_code == 401
            assert client.post(endpoint, json=NEXTCLOUD).status_code == 401
            assert client.post(endpoint, headers=AUTH, json=NEXTCLOUD).status_code == 400
            assert client.post(endpoint, headers={**AUTH, "Origin": "https://example.invalid"}, json=NEXTCLOUD).status_code == 403
            assert call(client, "nextcloud", "test", {**NEXTCLOUD, "url": "https://example.invalid"}).status_code == 400
            assert call(client, "nextcloud", "test", {**NEXTCLOUD, "folder": "../outside"}).status_code == 400
            assert client.post(endpoint, headers={**WRITE, "Content-Type": "application/json"}, content=b" " * 4097).status_code == 413
            assert call(client, "telegram", "save", NEXTCLOUD).status_code == 403
            assert not calls
        server_managed = Nextcloud(NEXTCLOUD["username"], PASSWORD, transport=httpx.MockTransport(handler))
        try:
            with TestClient(create_app(store, 45999, "local-test-session", nextcloud=server_managed), base_url=HOST) as client:
                assert view(client, "nextcloud") == {"state": "server_managed", "folder": "Universal Inbox", "username": NEXTCLOUD["username"]}
                assert call(client, "nextcloud", "disconnect").status_code == 403
                assert call(client, "nextcloud", "test", NEXTCLOUD).status_code == 400
                assert not calls
                assert client.post(endpoint, json={}).status_code == 401
                assert call(client, "nextcloud", "test").json() == {"verified": True}
                assert [request.method for request in calls] == ["PROPFIND"]
                reachability = "/api/connections/nextcloud/reachability"
                assert client.get(reachability).status_code == 401
                assert client.get(reachability, headers=AUTH).json() == {"status": "ok"}
                assert client.get("/api/connections/paperless/reachability", headers=AUTH).json() == {"status": "inactive"}
                assert [request.method for request in calls] == ["PROPFIND", "PROPFIND"]
                assert calls[-1].headers["Depth"] == "0"
                assert calls[-1].extensions["timeout"]["read"] == 3
        finally:
            server_managed.client.close()


def test_managed_paperless_check_and_personal_login_link(tmp_path):
    paths = []

    def handler(request):
        paths.append(request.url.path)
        if request.url.path == "/api/tasks/":
            return httpx.Response(200, json=[])
        return httpx.Response(403, content=b"private fixture response")

    paperless = Paperless(TOKEN, transport=httpx.MockTransport(handler))
    try:
        with Store(tmp_path / "data") as store:
            app = create_app(store, 45999, "local-test-session", paperless=paperless, paperless_auto=True)
            with TestClient(app, base_url=HOST) as client:
                assert view(client, "paperless") == {
                    "state": "server_managed", "mode": "automatic", "login_url": "http://127.0.0.1:18766/", "username": None,
                }
                reply = call(client, "paperless", "test")
                assert reply.status_code == 422
                assert reply.json()["error"]["code"] == "access_denied"
                assert "private fixture response" not in reply.text
                assert paths == ["/api/ui_settings/", "/api/tasks/", "/api/documents/"]
                reply = client.get("/api/connections/paperless/reachability", headers=AUTH)
                assert reply.json() == {"status": "access_denied"}
                assert paths == ["/api/ui_settings/"] + ["/api/tasks/", "/api/documents/"] * 2
    finally:
        paperless.close()


def test_nextcloud_test_save_pause_resume_and_pin(tmp_path):
    copies = {}
    calls = []
    bad_readback = False
    right_auth = "Basic " + base64.b64encode(f"{NEXTCLOUD['username']}:{PASSWORD}".encode()).decode()

    def dav(request):
        calls.append(request.method)
        assert request.url.port == PORTS["nextcloud"] and request.url.host == "127.0.0.1"
        assert request.url.path.startswith("/remote.php/dav/files/fixture-inbox/Universal Inbox/")
        if request.headers["authorization"] != right_auth:
            return httpx.Response(403, content=b"unredacted fixture error")
        if request.method == "PROPFIND":
            return httpx.Response(207, content=DAV)
        if request.method == "PUT":
            assert request.headers["If-None-Match"] == "*"
            assert request.url.path not in copies
            copies[request.url.path] = request.read()
            return httpx.Response(201)
        if request.url.path not in copies:
            return httpx.Response(404)
        return httpx.Response(200, content=b"wrong" if bad_readback else copies[request.url.path])

    def connected(store):
        return Connections(store, PORTS, folders=("Universal Inbox", "Other approved"),
                           transport=lambda _: httpx.MockTransport(dav))

    data = tmp_path / "data"
    with Store(data) as store:
        manager = connected(store)
        with TestClient(create_app(store, 45999, "local-test-session", connections=manager), base_url=HOST) as client:
            read = call(client, "nextcloud", "test", NEXTCLOUD)
            assert read.status_code == 200 and read.json()["connection"]["last_check"]["result"] == "read_verified"
            assert view(client, "nextcloud")["state"] == "unconfigured"
            assert calls == ["PROPFIND"] and not copies
            bad_readback = True
            reply = call(client, "nextcloud", "write-test", NEXTCLOUD)
            assert reply.json()["error"]["code"] == "content_mismatch"
            assert view(client, "nextcloud")["state"] == "unconfigured"
            bad_readback = False
            write = call(client, "nextcloud", "write-test", NEXTCLOUD).json()
            assert write["fixture"].startswith("Inbox-Verbindungstest-")
            saved = call(client, "nextcloud", "save", NEXTCLOUD)
            assert saved.status_code == 200 and view(client, "nextcloud")["state"] == "active"
            invalid = call(client, "nextcloud", "save", {**NEXTCLOUD, "secret": "synthetic-invalid-password"})
            assert invalid.json()["error"]["code"] == "access_denied"
            assert b"unredacted fixture error" not in invalid.content and PASSWORD.encode() not in saved.content
            assert view(client, "nextcloud")["state"] == "active"
            assert call(client, "nextcloud", "pause").status_code == 200
            item = upload(client, "test.pdf", b"%PDF-1.4 test")
            assert store.nextcloud_status(item)["state"] == "pending"
            assert view(client, "nextcloud")["pending"] == 1
            before = list(calls)
            locked = call(client, "nextcloud", "save", {**NEXTCLOUD, "folder": "Other approved"})
            assert locked.status_code == 409 and before == calls
        if os.name == "nt":
            assert PASSWORD.encode() not in (data / "connection-private/nextcloud.bin").read_bytes()
    with Store(data) as store:
        manager = connected(store)
        stop = manager.start()
        try:
            with TestClient(create_app(store, 45999, "local-test-session", connections=manager), base_url=HOST) as client:
                assert view(client, "nextcloud")["state"] == "paused"
                assert call(client, "nextcloud", "resume").status_code == 200
                wait_until(lambda: store.nextcloud_status(item)["state"] == "verified")
                assert b"%PDF-1.4 test" in copies.values()
                assert call(client, "nextcloud", "disconnect").status_code == 200
                assert manager.vault.read("nextcloud")["secret"] is None
                unqueued = upload(client, "after.txt", b"after disconnect")
                assert store.nextcloud_status(unqueued) is None
                assert client.get(f"/api/items/{item}/download", headers=AUTH).content == b"%PDF-1.4 test"
        finally:
            stop()
    with Store(data) as store:
        manager = Connections(store, {"nextcloud": 45613}, transport=lambda _: httpx.MockTransport(dav))
        assert manager.view("nextcloud")["state"] == "profile_changed"
        with manager.use("nextcloud") as service:
            assert service is None


def test_paperless_mode_only_queues_new_files_and_verifies_original(tmp_path):
    submissions = []
    contents = b"%PDF-1.4 synthetic settings fixture"

    def paperless(request):
        assert request.url.port == PORTS["paperless"]
        if request.headers["authorization"] != "Token " + TOKEN:
            return httpx.Response(401, content=b"private upstream output")
        if request.url.path == "/api/tasks/":
            results = [{"task_id": TASK, "status": "SUCCESS", "related_document": 42}] if request.url.params["task_id"] == TASK else []
            return httpx.Response(200, json=results)
        if request.url.path == "/api/documents/":
            return httpx.Response(200, json={"results": []})
        if request.url.path == "/api/documents/post_document/":
            submissions.append(request.read())
            return httpx.Response(200, json=TASK)
        assert request.url.path == "/api/documents/42/download/"
        assert request.url.params["original"] == "true"
        return httpx.Response(200, content=contents)

    with Store(tmp_path / "inbox") as store:
        manager = Connections(store, {"paperless": PORTS["paperless"]}, transport=lambda _: httpx.MockTransport(paperless))
        with TestClient(create_app(store, 45999, "local-test-session", connections=manager), base_url=HOST) as client:
            first = upload(client, "first.pdf", b"%PDF-1.4 preconfiguration")
            assert call(client, "paperless", "test", PAPERLESS).status_code == 200
            assert view(client, "paperless")["state"] == "unconfigured" and not submissions
            assert call(client, "paperless", "save", {**PAPERLESS, "mode": "manual"}).status_code == 200
            manual = upload(client, "manual.pdf", b"%PDF-1.4 manual")
            assert call(client, "paperless", "save", {"secret": "", "mode": "automatic"}).status_code == 200
            new = upload(client, "new.pdf", contents)
            assert upload(client, "duplicate.pdf", contents) == new
            bad = upload(client, "mismatch.pdf", b"not a PDF")
            assert not any(store.paperless_scheduled(item) for item in (first, manual, bad))
            assert store.paperless_scheduled(new)
            assert call(client, "paperless", "pause").status_code == 200
            paused = upload(client, "paused.pdf", b"%PDF-1.4 paused")
            assert not store.paperless_scheduled(paused)
            assert not submissions
            stop = manager.start()
            try:
                assert call(client, "paperless", "resume").status_code == 200
                wait_until(lambda: (store.paperless_job(new) or {}).get("state") == "archived")
                assert len(submissions) == 1 and contents in submissions[0]
                assert client.get(f"/api/items/{new}/download", headers=AUTH).content == contents
                assert client.get(f"/api/items/{new}/paperless", headers=AUTH).json()["automatic"] is True
            finally:
                stop()
