from contextlib import contextmanager
from time import time
from urllib.parse import quote

import httpx
from fastapi.testclient import TestClient

from universal_inbox.app import create_app
from universal_inbox.nextcloud import Nextcloud, destination_name
from universal_inbox.paperless import Paperless
from universal_inbox.provider_status import ProviderMonitor
from universal_inbox.store import Store


BASE = "http://127.0.0.1:39157"
AUTH = {"Authorization": "Bearer test-owner"}
ORIGINAL = b"%PDF-1.4 synthetic provider status"
TASK = "2ef3f4bb-8f14-4301-81dd-f115c724a8c6"


def dav(path, file_id, etag):
    return (f"<d:response><d:href>{path}</d:href><d:propstat><d:prop>"
            f"<d:getetag>&quot;{etag}&quot;</d:getetag><oc:fileid>{file_id}</oc:fileid>"
            "<d:resourcetype/></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>")


def test_nextcloud_observes_verified_identity_and_never_rewrites_receipt(tmp_path):
    code, etag, file_id = 207, "initial", 500
    copies = {}
    requests = []

    def nextcloud(request):
        requests.append(request.method)
        if request.method == "GET":
            assert request.headers["If-Match"] == '"initial"'
            return httpx.Response(200, content=ORIGINAL, headers={"ETag": '"initial"'})
        assert request.method == "PROPFIND"
        if code != 207:
            return httpx.Response(code)
        if request.headers["Depth"] == "0":
            rows = copies.get(request.url.path)
            if rows is None:
                return httpx.Response(404)
            rows = [(request.url.path, rows)]
        else:
            rows = copies.items()
        body = "".join(dav(quote(path, safe="/"), identity, version) for path, (identity, version) in rows)
        return httpx.Response(207, text=f'<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">{body}</d:multistatus>')

    service = Nextcloud("fixture", "a" * 20, transport=httpx.MockTransport(nextcloud))

    @contextmanager
    def connector(_name):
        yield service

    def check(store, moment):
        ProviderMonitor(store, connector).check_due("nextcloud", moment)
        return store.provider_statuses([item_id])[item_id]["checks"]["nextcloud"]

    now = time()
    location = tmp_path / "inbox"
    try:
        with Store(location) as store, TestClient(create_app(store, 39157, "test-owner", nextcloud=service), base_url=BASE) as client:
            item = client.post("/api/items?filename=test.pdf", headers=AUTH, content=ORIGINAL).json()["item"]
            item_id = item["id"]
            path = "/remote.php/dav/files/fixture/Universal Inbox/" + destination_name(item)
            copies[path] = (file_id, etag)
            assert store.provider_due("nextcloud", now) is None
            store.finish_nextcloud(item_id, "verified", now)
            confirmed = store.processing_receipts([item_id])
            assert check(store, now)["state"] == "current"
            assert requests == ["PROPFIND", "GET"]

        with Store(location) as store, TestClient(create_app(store, 39157, "test-owner", nextcloud=service), base_url=BASE) as client:
            moved = "/remote.php/dav/files/fixture/Universal Inbox/Bescheid April.pdf"
            copies[path] = (501, etag)
            copies[moved] = (file_id, "new-version")
            assert check(store, now + 121)["last_seen"] == {
                "name": "Bescheid April.pdf", "changed": True, "renamed": True,
            }
            endpoint = "/api/provider-status?ids=" + item_id
            assert client.get(endpoint).status_code == 401
            assert client.get("/api/provider-status?ids=invalid", headers=AUTH).status_code == 400
            snapshot = client.get(endpoint, headers=AUTH).json()
            assert snapshot["receipts"] == confirmed
            assert snapshot["statuses"][item_id]["checks"]["nextcloud"]["state"] == "changed"
            assert "new-version" not in str(snapshot)
            assert requests.count("GET") == 1

            code = 403
            lost = check(store, now + 242)
            assert lost["state"] == "access_denied" and lost["last_seen"]["changed"]
            code = 503
            assert check(store, now + 273)["state"] == "unavailable"
            code = 207
            copies[moved] = (file_id, etag)
            assert check(store, now + 304)["state"] == "moved"
            del copies[moved]
            assert check(store, now + 425)["state"] == "missing"
            copies[path] = (file_id, etag)
            assert check(store, now + 726)["state"] == "current"
            assert store.processing_receipts([item_id]) == confirmed
            assert client.get(f"/api/items/{item_id}/download", headers=AUTH).content == ORIGINAL
    finally:
        service.client.close()


def test_paperless_delayed_task_and_readback_of_title_and_tags(tmp_path):
    code, tasks_code, ready = 200, 200, False
    title, tag = "Synthetic document", "First tag"
    calls = []

    def paperless(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/tasks/":
            return httpx.Response(tasks_code, json={"results": [{
                "task_id": TASK, "status": "SUCCESS" if ready else "STARTED", "related_document": 42,
            }]})
        if request.url.path == "/api/documents/42/download/":
            return httpx.Response(200, content=ORIGINAL)
        if request.url.path == "/api/documents/42/":
            return httpx.Response(code, json={"id": 42, "title": title, "tags": [10], "content": "Private provider field"})
        assert request.url.path == "/api/tags/"
        return httpx.Response(200, json={"results": [{"id": 10, "name": tag}]})

    service = Paperless("a" * 40, transport=httpx.MockTransport(paperless))

    @contextmanager
    def connector(_name):
        yield service

    try:
        with Store(tmp_path / "inbox") as store, TestClient(
            create_app(store, 39157, "test-owner", paperless=service), base_url=BASE,
        ) as client:
            item_id = client.post("/api/items?filename=example.pdf", headers=AUTH, content=ORIGINAL).json()["item"]["id"]
            assert store.reserve_paperless(item_id)
            store.finish_paperless(item_id, "submitting", "queued", task_id=TASK)
            monitor = ProviderMonitor(store, connector)
            now = time()
            monitor.check_due("paperless", now)
            assert store.paperless_job(item_id)["state"] == "queued"
            tasks_code = 403
            monitor.check_due("paperless", now + 6)
            assert store.provider_statuses([item_id])[item_id]["reasons"]["paperless"] == "access_denied"
            ready, tasks_code = True, 200
            monitor.check_due("paperless", now + 12)
            assert store.paperless_job(item_id)["state"] == "archived"
            title, tag = "Renamed in Paperless", "Renamed tag"
            monitor.check_due("paperless", now + 133)
            endpoint = f"/api/items/{item_id}/receipt"
            updated = client.get(endpoint, headers=AUTH).json()
            assert updated["provider_status"]["checks"]["paperless"]["last_seen"] == {"title": title, "tags": [tag]}
            assert "Private provider field" not in str(updated)
            assert updated["provider_status"]["checks"]["paperless"]["state"] == "changed"
            code = 404
            monitor.check_due("paperless", now + 254)
            unavailable = client.get(endpoint, headers=AUTH).json()
            assert unavailable["provider_status"]["checks"]["paperless"]["state"] == "missing"
            assert unavailable["provider_status"]["checks"]["paperless"]["last_seen"]["title"] == title
            assert unavailable["receipt"] == updated["receipt"]
            assert all(method == "GET" for method, _ in calls)
    finally:
        service.close()
