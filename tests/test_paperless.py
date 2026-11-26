from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from paperless_fixtures import docx_fixture, pdf_fixture
import pytest
import httpx
from fastapi.testclient import TestClient
from universal_inbox.app import create_app
from universal_inbox.paperless import Paperless
from universal_inbox.store import Store

AUTH = {"Authorization": "Bearer local-session"}
PAPERLESS_TOKEN = "a" * 40
TASK = "2ef3f4bb-8f14-4301-81dd-f115c724a8c6"
BASE = "http://127.0.0.1:39157"


def upload(client, name, content):
    response = client.post("/api/items", params={"filename": name}, content=content, headers=AUTH)
    assert response.status_code == 200
    return response.json()["item"]["id"]


@pytest.mark.parametrize("suffix", ["pdf", "docx"])
def test_copy_waits_for_task_and_verifies_original(tmp_path, suffix):
    fixture = {"pdf": pdf_fixture, "docx": docx_fixture}[suffix]
    content = fixture("Synthetic Paperless import")
    submitted = []
    ready = False

    def fake(request):
        assert request.headers["Authorization"] == "Token " + PAPERLESS_TOKEN
        assert request.headers["Accept"] == "application/json; version=9"
        if request.url.path.endswith("/post_document/"):
            submitted.append(request.read())
            return httpx.Response(200, json=TASK)
        if request.url.path == "/api/tasks/":
            assert request.url.params["task_id"] == TASK
            return httpx.Response(200, json=[{
                "task_id": TASK, "status": "SUCCESS" if ready else "STARTED",
                "related_document": 42 if ready else None,
            }])
        assert request.url.path == "/api/documents/42/download/"
        assert request.url.params["original"] == "true"
        return httpx.Response(200, content=content)

    paperless = Paperless(PAPERLESS_TOKEN, transport=httpx.MockTransport(fake))
    with Store(tmp_path / "inbox") as store, TestClient(create_app(store, 39157, "local-session", paperless=paperless), base_url=BASE) as client:
        item = upload(client, f"example.{suffix}", content)
        path = f"/api/items/{item}/paperless"
        assert client.post(path).status_code == 401
        with ThreadPoolExecutor(max_workers=2) as executor:
            replies = list(executor.map(lambda _: client.post(path, headers=AUTH), range(2)))
        assert all(response.status_code == 200 for response in replies)
        assert len(submitted) == 1 and content in submitted[0]
        assert client.get(path, headers=AUTH).json()["job"]["state"] == "queued"
        ready = True
        assert client.get(path, headers=AUTH).json()["job"]["state"] == "archived"
        assert client.get(f"/api/items/{item}/download", headers=AUTH).content == content
        assert client.post(path, headers=AUTH).json()["job"]["document_id"] == 42
        assert len(submitted) == 1
    paperless.close()


def test_automatic_new_items_only_and_verified_archive_preview(tmp_path):
    original = b"%PDF-1.4 synthetic original"
    rendered = b"%PDF-1.4 synthetic archive"
    provider_original = original
    submissions = []

    def fake(request):
        if request.method == "POST":
            submissions.append(request.read())
            return httpx.Response(200, json=TASK)
        if request.url.path == "/api/tasks/":
            return httpx.Response(200, json=[{"task_id": TASK, "status": "SUCCESS", "related_document": 42}])
        assert request.url.params["version"] == "42"
        return httpx.Response(200, content=provider_original if request.url.params["original"] == "true" else rendered)

    paperless = Paperless(PAPERLESS_TOKEN, transport=httpx.MockTransport(fake))
    root = tmp_path / "inbox"
    try:
        with Store(root) as store, TestClient(create_app(store, 39157, "local-session", paperless=paperless), base_url=BASE) as client:
            historical = upload(client, "history.pdf", b"%PDF-1.4 old")
            assert client.get(f"/api/items/{historical}/paperless", headers=AUTH).json()["job"] is None
        with Store(root) as store, TestClient(create_app(store, 39157, "local-session", paperless=paperless,
                                                       paperless_auto=True), base_url=BASE) as client:
            item = upload(client, "auto.pdf", original)
            assert upload(client, "same.pdf", original) == item
            invalid = upload(client, "mismatch.pdf", b"not a PDF")
            assert not store.paperless_scheduled(invalid)
            assert not store.paperless_scheduled(historical)
            path = f"/api/items/{item}/paperless"
            assert client.get(path, headers=AUTH).json() == {"available": True, "job": None, "automatic": True}
            assert client.get(path + "/preview", headers=AUTH).status_code == 404
            stop = paperless.start_automatic(store)
            try:
                deadline = monotonic() + 10
                while monotonic() < deadline and (store.paperless_job(item) or {}).get("state") != "archived":
                    sleep(.05)
                assert store.paperless_job(item)["state"] == "archived"
                assert client.get(path + "/preview").status_code == 401
                assert client.get(path + "/preview", headers=AUTH).content == rendered
                provider_original = b"changed version"
                assert client.get(path + "/preview", headers=AUTH).status_code == 404
                assert client.get(f"/api/items/{item}/download", headers=AUTH).content == original
                assert len(submissions) == 1
            finally:
                stop()
    finally:
        paperless.close()


def test_timeout_and_restart_do_not_send_again(tmp_path):
    submitted = []

    def fake(request):
        submitted.append(request.method)
        raise httpx.ReadTimeout("synthetic timeout")

    paperless = Paperless(PAPERLESS_TOKEN, transport=httpx.MockTransport(fake))
    root = tmp_path / "inbox"
    with Store(root) as store, TestClient(create_app(store, 39157, "local-session", paperless=paperless), base_url=BASE) as client:
        item = upload(client, "example.docx", b"PK\x03\x04fake")
        path = f"/api/items/{item}/paperless"
        assert client.post(path, headers=AUTH).json()["job"]["state"] == "review"
        interrupted = upload(client, "other.docx", b"PK\x03\x04other")
        assert store.reserve_paperless(interrupted)
    with Store(root) as store, TestClient(create_app(store, 39157, "local-session", paperless=paperless), base_url=BASE) as client:
        assert client.post(path, headers=AUTH).json()["job"]["state"] == "review"
        assert client.post(f"/api/items/{interrupted}/paperless", headers=AUTH).json()["job"]["state"] == "review"
        assert submitted == ["POST"]
    paperless.close()


def test_mismatch_is_never_reported_as_archived(tmp_path):
    def fake(request):
        if request.method == "POST":
            return httpx.Response(200, json=TASK)
        if request.url.path == "/api/tasks/":
            return httpx.Response(200, json=[{"task_id": TASK, "status": "SUCCESS", "related_document": 7}])
        return httpx.Response(200, content=b"wrong bytes")

    paperless = Paperless(PAPERLESS_TOKEN, transport=httpx.MockTransport(fake))
    with Store(tmp_path / "inbox") as store, TestClient(create_app(store, 39157, "local-session", paperless=paperless), base_url=BASE) as client:
        item = upload(client, "example.pdf", b"%PDF-1.4")
        path = f"/api/items/{item}/paperless"
        assert client.post(path, headers=AUTH).json()["job"]["state"] == "queued"
        assert client.get(path, headers=AUTH).json()["job"]["reason"] == "original_mismatch"
    paperless.close()


def test_paperless_rejects_encoded_bodies_before_reading():
    class UnreadableBody(httpx.SyncByteStream):
        def __iter__(self):
            pytest.fail("Encoded provider body was read")

    def fake(request):
        assert request.headers["Accept-Encoding"] == "identity"
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=UnreadableBody())

    paperless = Paperless(PAPERLESS_TOKEN, transport=httpx.MockTransport(fake))
    try:
        assert paperless.tag_catalog() == {"state": "unavailable", "tags": []}
        assert paperless.archive_pdf(42, 8, "0" * 64) is None
        assert paperless.verify_original(42, 8, "0" * 64) is None
    finally:
        paperless.close()
