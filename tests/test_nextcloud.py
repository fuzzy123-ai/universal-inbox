from time import time

import httpx
import pytest
from fastapi.testclient import TestClient

from universal_inbox.app import create_app
from universal_inbox.nextcloud import Nextcloud, destination_name
from universal_inbox.store import Store


PORT = 41029
HOST = f"http://127.0.0.1:{PORT}"
AUTH = {"Authorization": "Bearer session-test"}
DATA = b"synthetic Nextcloud original\n"


def client(store, *, nextcloud=None):
    return TestClient(create_app(store, PORT, "session-test", nextcloud=nextcloud), base_url=HOST)


def intake(inbox, filename="Nachweis #1.txt", content=DATA):
    response = inbox.post("/api/items", params={"filename": filename}, headers=AUTH, content=content)
    assert response.status_code == 200
    return response.json()["item"]


def connector(handler):
    return Nextcloud("universal-inbox-sync", "synthetic-token-for-tests", transport=httpx.MockTransport(handler))


def test_new_intake_survives_restart_and_verifies_remote_bytes(tmp_path):
    remote = {}
    calls = []

    def dav(request):
        calls.append(request.method)
        path = request.url.raw_path
        assert path.startswith(b"/remote.php/dav/files/universal-inbox-sync/Universal%20Inbox/")
        assert b"%23" in path and b"%2F" not in path
        if request.method == "PUT":
            assert request.headers["If-None-Match"] == "*"
            assert int(request.headers["Content-Length"]) == len(DATA)
            assert path not in remote
            remote[path] = request.read()
            return httpx.Response(201)
        return httpx.Response(200, content=remote[path]) if path in remote else httpx.Response(404)

    nextcloud = connector(dav)
    try:
        with Store(tmp_path / "inbox") as store, client(store) as inbox:
            existing = intake(inbox, "Alt.txt", b"old file")
        with Store(tmp_path / "inbox") as store, client(store, nextcloud=nextcloud) as inbox:
            assert inbox.get("/api/capabilities", headers=AUTH).json()["connectors"]["nextcloud"] == "configured"
            assert store.nextcloud_status(existing["id"]) is None
            item = intake(inbox)
            assert store.nextcloud_status(item["id"]) == {"state": "pending", "reason": None}
        with Store(tmp_path / "inbox") as store, client(store, nextcloud=nextcloud) as inbox:
            assert nextcloud.process_due(store)
            assert not nextcloud.process_due(store)
            assert store.nextcloud_status(existing["id"]) is None
            status_url = f"/api/items/{item['id']}/nextcloud"
            assert inbox.get(status_url).status_code == 401
            assert inbox.get(status_url, headers=AUTH).json() == {"transfer": {"state": "verified", "reason": None}}
            assert inbox.get(f"/api/items/{item['id']}/download", headers=AUTH).content == DATA
            assert intake(inbox)["id"] == item["id"]
            assert not nextcloud.process_due(store)
        assert calls == ["GET", "PUT", "GET"]
        assert list(remote.values()) == [DATA]
    finally:
        nextcloud.client.close()


@pytest.mark.parametrize("identical", [True, False])
def test_concurrent_creation_never_overwrites_and_checks_equal_size(tmp_path, identical):
    payload = DATA if identical else b"x" * len(DATA)
    calls = []

    def dav(request):
        calls.append(request.method)
        if len(calls) == 1:
            return httpx.Response(404)
        if request.method == "PUT":
            assert request.headers["If-None-Match"] == "*"
            return httpx.Response(412)
        return httpx.Response(200, content=payload)

    nextcloud = connector(dav)
    try:
        with Store(tmp_path / "inbox") as store, client(store, nextcloud=nextcloud) as inbox:
            item = intake(inbox)
            assert nextcloud.process_due(store)
            expected = {"state": "verified", "reason": None} if identical else {
                "state": "review", "reason": "content_mismatch",
            }
            assert store.nextcloud_status(item["id"]) == expected
            assert not nextcloud.process_due(store)
            assert calls == ["GET", "PUT", "GET"]
    finally:
        nextcloud.client.close()


def test_ambiguous_put_is_reconciled_without_resubmission(tmp_path):
    remote = None
    calls = []

    def dav(request):
        nonlocal remote
        calls.append(request.method)
        if request.method == "PUT":
            remote = request.read()
            raise httpx.ReadTimeout("unknown completion", request=request)
        if remote is None:
            return httpx.Response(404)
        return httpx.Response(200, content=remote)

    nextcloud = connector(dav)
    try:
        with Store(tmp_path / "inbox") as store, client(store, nextcloud=nextcloud) as inbox:
            item = intake(inbox)
            assert nextcloud.process_due(store)
            assert store.nextcloud_status(item["id"]) == {"state": "pending", "reason": "unavailable"}
            assert not nextcloud.process_due(store)
            assert store.nextcloud_due(time() + 10)["id"] == item["id"]
            assert nextcloud.copy(store, item) == "verified"
        assert calls == ["GET", "PUT", "GET"]
    finally:
        nextcloud.client.close()


def test_destination_is_windows_safe_and_preserves_identity():
    key = "a" * 32
    name = destination_name({"id": key, "filename": "CON.bad:bad.pdf"})
    assert name.startswith("_CON.bad_bad")
    assert name.endswith(f"[{key}].pdf")
    assert not any(c in name for c in ':\\/')


def test_source_cleanup_requires_current_readback_and_does_not_recreate_cloud_file(tmp_path):
    remote = {}
    methods = []

    def dav(request):
        methods.append(request.method)
        key = request.url.raw_path
        if request.method == "PUT":
            remote[key] = request.read()
            return httpx.Response(201)
        return httpx.Response(200, content=remote[key]) if key in remote else httpx.Response(404)

    nextcloud = connector(dav)
    try:
        with Store(tmp_path / "inbox") as store, client(store, nextcloud=nextcloud) as inbox:
            item = intake(inbox)
            proof = f"/api/items/{item['id']}/nextcloud/verify"
            assert inbox.get(proof).status_code == 401
            assert inbox.get(proof, headers=AUTH).json() == {"verified": False}
            assert methods == []
            assert nextcloud.process_due(store)
            assert inbox.get(proof, headers=AUTH).json() == {"verified": True}
            remote.clear()
            assert inbox.get(proof, headers=AUTH).json() == {"verified": False}
            assert store.nextcloud_status(item["id"])["state"] == "verified"
            assert inbox.get(f"/api/items/{item['id']}/download", headers=AUTH).content == DATA
            assert methods == ["GET", "PUT", "GET", "GET", "GET"]
    finally:
        nextcloud.client.close()


def test_nextcloud_rejects_encoded_bodies_before_reading():
    class UnreadableBody(httpx.SyncByteStream):
        def __iter__(self):
            pytest.fail("Encoded provider body was read")

    def fake(request):
        assert request.headers["Accept-Encoding"] == "identity"
        status = 207 if request.method == "PROPFIND" else 200
        return httpx.Response(status, headers={"Content-Encoding": "gzip"}, stream=UnreadableBody())

    nextcloud = connector(fake)
    try:
        assert nextcloud.dav_properties() == ("unavailable", [])
        assert nextcloud.readback(nextcloud.path + "fixture.txt", {"size_bytes": 8, "sha256": "0" * 64}) == "unavailable"
    finally:
        nextcloud.client.close()
