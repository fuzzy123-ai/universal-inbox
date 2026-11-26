"""Linux broker boundary tests; all catalogs and native providers are synthetic."""
from copy import deepcopy
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import sys
from threading import Event, Thread
from time import time

import pytest

pytest.importorskip("fcntl")
spec = importlib.util.spec_from_file_location("inbox_deletion_broker_test", Path(__file__).parents[1] / "ops/debian/deletion-bridge/broker.py")
broker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(broker)

ID = "1" * 32

def private(path, value):
    path.write_bytes(json.dumps(value).encode());path.chmod(0o600)

class SyntheticBroker(broker.Broker):
    def __init__(self, root):
        root.mkdir(mode=0o700)
        private(root / "settings.json", {"inbox_container": "ui-pilot-inbox-app", "images": {}, "scopes": {
            "nextcloud": {"instance": "synthetic", "owner": "owner", "folder_id": "2", "storage_id": "3"},
            "paperless": {"instance": "synthetic", "owner": 1}}, "helpers": {"nextcloud": "a" * 64, "paperless": "b" * 64}, "peer_uid": os.getuid()})
        super().__init__(root)
        self.row = {"item": {"id": ID, "filename": "synthetic-private.txt", "sha256": "a" * 64, "size_bytes": 10},
                    "target_name": "synthetic-private [" + ID + "].txt", "nextcloud": {"state": "verified"},
                    "paperless": {"state": "archived", "task_id": "synthetic-task", "document_id": 42},
                    "baseline": None, "request": None, "targets": []}
        self.alive = {name: True for name in broker.PROVIDERS}
        self.purges = []
        self.catalog_error = False
        self.lose_response = False

    def catalog(self, identifier, *, missing_ok=False, timeout=150):
        if self.catalog_error:raise RuntimeError("synthetic catalog unavailable")
        if self.row is None:
            broker.require(missing_ok);return None
        assert identifier == ID
        return deepcopy(self.row)

    def native(self, provider, payload):
        action = payload["op"]
        if action == "bind":return {"ok": True, "snapshot": {"file_id": "42", "etag": '"fixture"'}}
        if action == "check":
            broker.require(self.alive[provider])
            return {"ok": True, **({"matches": True} if provider == "nextcloud" else {})}
        if action == "purge":
            self.purges.append(provider);self.alive[provider] = False
            if self.lose_response:raise RuntimeError("synthetic lost provider reply")
            return {"ok": True, **({"purged": True} if provider == "nextcloud" else {"absent": True})}
        return {"ok": True, "matches" if provider == "nextcloud" else "absent": not self.alive[provider]}

def enrolled(tmp_path, provider="nextcloud"):
    service = SyntheticBroker(tmp_path / "private")
    binding = service.handle("bind", {"provider": provider, "item_id": ID})["binding"]
    service.row["request"] = {"request_id": "2" * 32, "state": "pending", "delete_after": time() + 86400}
    service.row["targets"] = [{"provider": provider, "state": "purge_intent", "binding": json.dumps(binding)}]
    data = {"provider": provider, "item_id": ID, "binding": binding, "operation_id": "2" * 32 + ":" + provider}
    return service, data

def test_no_early_purge_or_caller_supplied_path(tmp_path):
    service, data = enrolled(tmp_path)
    with pytest.raises(broker.Denied):service.handle("purge", data)
    with pytest.raises(broker.Denied):service.handle("bind", {"provider": "nextcloud", "item_id": ID, "path": "/foreign"})
    service.row["request"]["state"] = "purging"
    with pytest.raises(broker.Denied):service.handle("purge", data)
    assert service.purges == []

@pytest.mark.parametrize("provider", ["nextcloud", "paperless"])
def test_lost_native_reply_reconciles_then_gc_removes_private_metadata(tmp_path, provider):
    service, data = enrolled(tmp_path, provider)
    service.row["request"].update(state="purging", delete_after=time() - 1)
    service.lose_response = True
    with pytest.raises(RuntimeError):service.handle("purge", data)
    assert service.handle("absent", data) == {"matches": True}
    assert service.purges == [provider]
    service.gc()
    assert list(service.completed.glob("*.json"))
    service.row = None
    service.catalog_error = True
    service.gc()
    assert list(service.completed.glob("*.json"))
    service.catalog_error = False
    service.gc()
    assert not list(service.receipts.glob("*.json"))
    assert not list(service.completed.glob("*.json"))
    assert not list(service.receipts.glob("*.lock"))

def test_binding_is_never_refreshed_and_known_replacement_is_denied(tmp_path):
    service = SyntheticBroker(tmp_path / "private")
    service.row["baseline"] = {"name": service.row["target_name"], "file_id": "99", "etag": '"fixture"'}
    with pytest.raises(broker.Denied):service.handle("bind", {"provider": "nextcloud", "item_id": ID})
    assert not list(service.receipts.glob("*.json"))

def test_atomic_receipt_publication_never_overwrites_or_publishes_partial(tmp_path, monkeypatch):
    path = tmp_path / "receipt.json"
    original = broker.os.fsync
    def fail(_):raise OSError("synthetic fsync failure")
    monkeypatch.setattr(broker.os, "fsync", fail)
    with pytest.raises(OSError):broker.save_new(path, {"value": "first"})
    assert not path.exists()
    monkeypatch.setattr(broker.os, "fsync", original)
    broker.save_new(path, {"value": "first"})
    with pytest.raises(OSError):broker.save_new(path, {"value": "second"})
    assert broker.private_read(path) == {"value": "first"}

def test_gc_fair_cursor_reaches_later_item_after_live_and_failed_markers(tmp_path):
    service = SyntheticBroker(tmp_path / "private")
    identifiers = [f"{index:032x}" for index in range(1, 19)]
    for identifier in identifiers:
        broker.save_new(service.completed / ("nextcloud-" + identifier + ".json"),
                        {"operation_id": "synthetic", "binding": {"item_id": identifier}})
        private(service.receipts / ("nextcloud-" + identifier + ".json"), {"filename": "synthetic private name"})
    reads = []
    def catalog(identifier, *, missing_ok=False, timeout=150):
        assert missing_ok and timeout == 2
        reads.append(identifier)
        if identifier == identifiers[0]:raise RuntimeError("synthetic catalog timeout")
        return None if identifier == identifiers[-1] else {"present": True}
    service.catalog = catalog
    for _ in range(20):service.gc(limit=2)
    assert identifiers[-1] in reads
    assert not (service.completed / ("nextcloud-" + identifiers[-1] + ".json")).exists()
    assert (service.completed / ("nextcloud-" + identifiers[0] + ".json")).exists()

def test_gc_sync_failure_retains_proof_and_restart_resumes(tmp_path, monkeypatch):
    service, data = enrolled(tmp_path)
    service.row["request"].update(state="purging", delete_after=time() - 1)
    assert service.handle("purge", data) == {"matches": True}
    service.row = None
    original = broker.sync_directory
    def fail_receipts(path):
        if path == service.receipts:raise OSError("synthetic interrupted directory sync")
        original(path)
    monkeypatch.setattr(broker, "sync_directory", fail_receipts)
    service.gc()
    assert (service.completed / ("nextcloud-" + ID + ".json")).exists()
    monkeypatch.setattr(broker, "sync_directory", original)
    service._gc_cursors.clear()
    service.gc()
    assert not list(service.completed.glob("*.json"))

def test_blocked_gc_does_not_block_unrelated_owner_operation(tmp_path):
    service = SyntheticBroker(tmp_path / "private")
    broker.save_new(service.completed / ("nextcloud-" + ID + ".json"), {"operation_id":"synthetic", "binding":{"item_id":ID}})
    started, release = Event(), Event()
    other = "f" * 32
    def catalog(identifier, *, missing_ok=False, timeout=150):
        if timeout == 2:
            started.set();assert release.wait(5);return {"present":True}
        result=deepcopy(service.row);result["item"]["id"]=identifier
        result["target_name"]="synthetic ["+identifier+"].txt"
        return result
    service.catalog = catalog
    worker = Thread(target=service.gc)
    worker.start();assert started.wait(2)
    try:
        result = service.handle("bind", {"provider":"nextcloud", "item_id":other})
        assert result["binding"]["item_id"] == other
    finally:release.set();worker.join(5)
    assert not worker.is_alive()

@pytest.mark.parametrize("provider,user", [("nextcloud","www-data"),("paperless","paperless")])
def test_native_execution_uses_pinned_source_and_application_identity(tmp_path, provider, user):
    service = SyntheticBroker(tmp_path / "private")
    name = "nextcloud.php" if provider == "nextcloud" else "paperless.py"
    source = b"<?php\necho '{}';\n" if provider == "nextcloud" else b"print('{}')\n"
    (service.root / name).write_bytes(source);(service.root / name).chmod(0o400)
    service.config["helpers"][provider] = sha256(source).hexdigest()
    calls = []
    service.pinned_image = lambda name:None
    def command(args, data=None, timeout=150):
        calls.append(args)
        return json.dumps({"ok":True, **({"matches":True} if provider == "nextcloud" else {})}).encode()
    service.command = command
    broker.Broker.native(service, provider, {"op":"check"})
    assert calls[0][calls[0].index("--user")+1] == user
    assert broker.PROVIDERS[provider] in calls[0]
    (service.root / name).chmod(0o600)
    (service.root / name).write_bytes(source+b"changed")
    (service.root / name).chmod(0o400)
    with pytest.raises(broker.Denied):broker.Broker.native(service, provider, {"op":"check"})
    assert len(calls) == 1
