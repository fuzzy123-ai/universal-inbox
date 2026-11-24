import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from universal_inbox.app import create_app
from universal_inbox.deletion import DeletionUnavailable, Deletions, _binding
from universal_inbox.deletion_link import DeletionLink
from universal_inbox.store import Store


AUTH = {"Authorization": "Bearer synthetic-owner"}

def receive(store):
    upload = store.new_upload()
    try:
        upload.append(b"synthetic deletion-link data")
        return store.receive(upload, "fixture.txt", None)[0]
    finally:
        upload.close()

def binding(item, provider="nextcloud", revision="a" * 64):
    return {"item_id": item["id"], "server": "synthetic-instance", "account": "1", "container": "2:3",
            "object_id": "42", "revision": revision, "ownership": "managed_for_item" if provider == "nextcloud" else "created_for_item",
            "sha256": item["sha256"], "size_bytes": item["size_bytes"]}

def linked(handler):
    return DeletionLink(Path("/synthetic"), transport=httpx.MockTransport(handler))

def test_link_enrollment_is_private_immutable_and_scheduling_rechecks(tmp_path):
    with Store(tmp_path / "data") as store:
        item = receive(store)
        with store._connect() as db:
            db.execute("INSERT INTO nextcloud_transfers(item_id,state) VALUES(?,'verified')", (item["id"],))
        state = {"check": True, "bind_calls": 0}
        def handler(request):
            payload = json.loads(request.content)
            assert set(payload) in ({"provider", "item_id"}, {"provider", "item_id", "binding"})
            if request.url.path == "/bind":
                state["bind_calls"] += 1
                return httpx.Response(200, json={"binding": binding(item, revision=str(state["bind_calls"]) * 64)})
            return httpx.Response(200, json={"matches": state["check"]})
        link = linked(handler)
        try:
            manager = Deletions(store, adapters=link.adapters(), clock=lambda: 1000)
            first = manager.capability(item["id"])
            assert first["can_schedule"] is True
            assert manager.capability(item["id"])["can_schedule"] is True
            assert state["bind_calls"] == 1
            assert "binding" not in first and "synthetic-instance" not in json.dumps(first)
            state["check"] = False
            with pytest.raises(DeletionUnavailable):manager.schedule(item["id"])
            assert manager.list()["items"] == []
            state["check"] = True
            assert manager.schedule(item["id"])["state"] == "pending"
        finally:link.close()

def test_enrollment_is_atomic_when_second_provider_denies(tmp_path):
    with Store(tmp_path / "data") as store:
        item = receive(store)
        with store._connect() as db:
            db.execute("INSERT INTO nextcloud_transfers(item_id,state) VALUES(?,'verified')", (item["id"],))
            db.execute("INSERT INTO paperless_imports(item_id,state,document_id,task_id) VALUES(?,'archived',42,'synthetic-task')", (item["id"],))
        def handler(request):
            provider = json.loads(request.content)["provider"]
            return httpx.Response(409, json={"error": "deletion_unavailable"}) if provider == "paperless" else httpx.Response(200, json={"binding": binding(item)})
        link = linked(handler)
        try:
            assert Deletions(store, adapters=link.adapters()).capability(item["id"])["can_schedule"] is False
            with store._connect() as db:assert db.execute("SELECT COUNT(*) FROM deletion_bindings").fetchone()[0] == 0
        finally:link.close()

def test_nextcloud_managed_attestation_does_not_expand_paperless_authority(tmp_path):
    with Store(tmp_path / "data") as store:
        item = receive(store)
        assert _binding(binding(item), item, "nextcloud")["ownership"] == "managed_for_item"
        with pytest.raises(DeletionUnavailable):_binding(binding(item), item, "paperless")

@pytest.mark.parametrize("body", [b'{"matches":true,"matches":false}', b'[]', b'x' * 65537], ids=["duplicate", "array", "oversized"])
def test_link_rejects_invalid_or_oversized_response(body):
    link = linked(lambda _: httpx.Response(200, content=body))
    try:
        with pytest.raises(ValueError):link.request("check", {})
    finally:link.close()

def test_broker_failure_remains_owner_safe_and_cannot_schedule(tmp_path):
    with Store(tmp_path / "data") as store:
        item = receive(store)
        with store._connect() as db:db.execute("INSERT INTO nextcloud_transfers(item_id,state) VALUES(?,'verified')", (item["id"],))
        link = linked(lambda _: httpx.Response(409, json={"error": "private-provider-detail"}))
        try:
            with TestClient(create_app(store, 42000, "synthetic-owner", deletion_adapters=link.adapters()), base_url="http://127.0.0.1:42000") as client:
                result = client.get(f"/api/items/{item['id']}/deletion", headers=AUTH)
                assert result.status_code == 200 and result.json()["can_schedule"] is False
                assert "private-provider-detail" not in result.text
        finally:link.close()

def test_cli_cannot_enable_native_delete_from_normal_desktop(monkeypatch, tmp_path):
    from universal_inbox import __main__ as cli
    monkeypatch.setattr("sys.argv", ["universal-inbox", "--deletion-link", "--no-browser", "--data-dir", str(tmp_path / "data")])
    assert cli.main() == 1
    assert not (tmp_path / "data").exists()

def test_partial_native_row_delete_resumes_conditional_media_cleanup(tmp_path):
    class Partial:
        row = True
        media = True
        calls = 0
        checks = 0
        def check(self, value):
            self.checks += 1
            return self.row
        def absent(self, value, operation):return not self.row and not self.media
        def purge(self, value, operation):
            assert value == expected
            self.calls += 1
            if self.row:
                self.row = False
                raise OSError("synthetic interruption after native commit")
            self.media = False
    with Store(tmp_path / "data") as store:
        item = receive(store)
        with store._connect() as db:
            db.execute("INSERT INTO paperless_imports(item_id,state,document_id,task_id) VALUES(?,'archived',42,'synthetic-task')", (item["id"],))
        adapter = Partial();clock = [1000]
        manager = Deletions(store, adapters={"paperless":adapter}, clock=lambda:clock[0])
        expected = binding(item, "paperless")
        manager.register_binding(item["id"], "paperless", expected)
        manager.schedule(item["id"]);clock[0] += 86400
        assert manager.process_due() is True
        assert not adapter.row and adapter.media and (store.originals / item["id"]).is_file()
        checks = adapter.checks;clock[0] += 6
        assert manager.process_due() is True
        assert not adapter.media and adapter.calls == 2 and adapter.checks == checks
        assert store.get(item["id"]) is None
