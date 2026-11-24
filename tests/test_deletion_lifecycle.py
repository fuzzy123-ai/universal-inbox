from copy import deepcopy
import hashlib
import json
from threading import Event, Thread

import pytest
import httpx
from fastapi.testclient import TestClient

from universal_inbox.app import create_app
from universal_inbox.deletion import Deletions, DeletionUnavailable
from universal_inbox.store import OriginalUnavailable, Store, StoreBusy
from universal_inbox.intranet import MobileTunnel
from universal_inbox.nextcloud import Nextcloud
from universal_inbox.paperless import Paperless
from universal_inbox.provider_status import ProviderMonitor
from contextlib import contextmanager


class Clock:
    now = 1800000000.0
    def __call__(self):
        return self.now


class Adapter:
    def __init__(self, store):
        self.store = store
        self.objects = {}
        self.calls = []
        self.fail = False
        self.crash = False
        self.reappear = False
        self.absence_reads = 0

    def check(self, binding):
        return self.objects.get(binding["object_id"]) == binding

    def absent(self, binding, operation):
        self.absence_reads += 1
        if self.reappear and self.absence_reads >= 3:
            self.objects[binding["object_id"]] = binding
        return binding["object_id"] not in self.objects and operation in self.calls

    def purge(self, binding, operation):
        # Every external deletion must precede deletion of the last original.
        assert (self.store.originals / binding["item_id"]).is_file()
        if self.fail:
            raise RuntimeError("private provider error must not escape")
        assert self.check(binding)
        self.objects.pop(binding["object_id"])
        self.calls.append(operation)
        if self.crash:
            raise SystemExit("synthetic process crash after provider mutation")


def receive(store, body=b"synthetic document", *, nc=False):
    upload = store.new_upload()
    try:
        upload.append(body)
        return store.receive(upload, "private-fixture.pdf", "source-folder/private-fixture.pdf", queue_nextcloud=nc)[0]
    finally:
        upload.close()


def bind(manager, adapter, item, provider, object_id):
    value = {"item_id": item["id"], "server": "synthetic-server", "account": "synthetic-account",
             "container": "synthetic-archive", "object_id": str(object_id), "revision": "revision-1",
             "ownership": "created_for_item", "sha256": item["sha256"], "size_bytes": item["size_bytes"]}
    adapter.objects[str(object_id)] = deepcopy(value)
    manager.register_binding(item["id"], provider, value)


def connected(store, clock, *, body=b"synthetic document", providers=("nextcloud", "paperless")):
    item = receive(store, body, nc="nextcloud" in providers)
    if "nextcloud" in providers:
        store.finish_nextcloud(item["id"], "verified", clock())
    if "paperless" in providers:
        assert store.reserve_paperless(item["id"])
        store.finish_paperless(item["id"], "submitting", "archived", document_id=123)
    adapters = {provider: Adapter(store) for provider in providers}
    manager = Deletions(store, adapters=adapters, clock=clock)
    for provider, adapter in adapters.items():
        bind(manager, adapter, item, provider, 123 if provider == "paperless" else item["id"])
    return manager, item, adapters


def test_pending_is_metadata_only_and_undo_restores_visibility_and_receipts(tmp_path):
    clock = Clock()
    with Store(tmp_path / "data") as store:
        manager, item, adapters = connected(store, clock)
        receipt = store.issue_android_receipt(item["id"], b"synthetic-principal")
        result = manager.schedule(item["id"])
        assert result["state"] == "pending" and result["can_restore"] is True
        assert store.list(None, None, 100, 0) == ([], 0)
        assert store.android_receipt_item(receipt, b"synthetic-principal") is None
        assert (store.originals / item["id"]).read_bytes() == b"synthetic document"
        assert all(not adapter.calls for adapter in adapters.values())
        assert manager.list()["total"] == 1
        clock.now += 86399
        assert manager.process_due() is False
        assert manager.restore(item["id"])["state"] == "active"
        assert store.list(None, None, 100, 0)[1] == 1
        assert store.android_receipt_item(receipt, b"synthetic-principal")["id"] == item["id"]
        assert all(not adapter.calls for adapter in adapters.values())
        assert store.nextcloud_status(item["id"])["state"] == "verified"


def test_exact_deadline_purges_providers_then_original_and_all_personal_metadata(tmp_path):
    clock = Clock()
    with Store(tmp_path / "data") as store:
        manager, item, adapters = connected(store, clock)
        receipt = store.issue_android_receipt(item["id"], b"synthetic-principal")
        with store._connect() as db:
            db.execute("UPDATE items SET text='private OCR',intake=? WHERE id=?", (json.dumps({"note": "private note"}), item["id"]))
            db.execute("INSERT INTO provider_checks VALUES(?,'nextcloud','current',0,1,?,?)", (item["id"], '{}', '{}'))
        manager.schedule(item["id"])
        clock.now += 86400
        with pytest.raises(DeletionUnavailable):
            manager.restore(item["id"])
        assert manager.process_due()
        assert all(len(adapter.calls) == 1 for adapter in adapters.values())
        assert not (store.originals / item["id"]).exists()
        assert store.get(item["id"]) is None
        assert store.android_receipt_item(receipt, b"synthetic-principal") is None
        with store._connect() as db:
            for table in ("items", "android_receipts", "paperless_imports", "paperless_automatic", "nextcloud_transfers", "provider_checks", "deletion_bindings", "deletion_targets", "deletion_requests"):
                assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        assert manager.process_due() is False
        # Once final deletion completes, a later explicit upload is new intake.
        assert receive(store)["id"] != item["id"]


def test_pending_blocks_duplicate_requeue_analysis_and_android_aliases(tmp_path):
    clock = Clock()
    with Store(tmp_path / "data") as store:
        manager, item, _ = connected(store, clock)
        manager.schedule(item["id"])
        with pytest.raises(StoreBusy):
            receive(store, nc=True)
        with pytest.raises(StoreBusy):
            store.analyse(item["id"])
        with pytest.raises(StoreBusy):
            store.issue_android_receipt(item["id"], b"synthetic-principal")
        assert store.nextcloud_due(clock()) is None
        assert store.paperless_automatic_items("") == []


def test_in_flight_admission_and_fetched_scheduler_rows_cannot_race_schedule(tmp_path):
    clock = Clock()
    with Store(tmp_path / "data") as store:
        manager, item, _ = connected(store, clock)
        entered, release = Event(), Event()
        def work():
            with store.item_operation(item["id"]) as admitted:
                assert admitted
                entered.set()
                assert release.wait(5)
        thread = Thread(target=work)
        thread.start()
        assert entered.wait(5)
        try:
            with pytest.raises(DeletionUnavailable):
                manager.schedule(item["id"])
        finally:
            release.set()
            thread.join(5)
        assert not thread.is_alive()
        manager.schedule(item["id"])
        # A row selected before scheduling cannot subsequently acquire admission.
        with store.item_operation(item["id"]) as admitted:
            assert admitted is False


def test_restart_after_ambiguous_provider_purge_reconciles_without_second_mutation(tmp_path):
    clock = Clock()
    root = tmp_path / "data"
    with Store(root) as store:
        manager, item, adapters = connected(store, clock, providers=("nextcloud",))
        adapter = adapters["nextcloud"]
        manager.schedule(item["id"])
        clock.now += 86400
        adapter.crash = True
        with pytest.raises(SystemExit):
            manager.process_due()
        assert (store.originals / item["id"]).is_file()
        assert manager.capability(item["id"])["state"] == "purging"
    with Store(root) as reopened:
        adapter.store = reopened
        adapter.crash = False
        manager = Deletions(reopened, adapters=adapters, clock=clock)
        assert manager.process_due()
        assert len(adapter.calls) == 1
        assert reopened.get(item["id"]) is None


def test_failed_first_request_does_not_starve_later_due_request(tmp_path):
    clock = Clock()
    with Store(tmp_path / "data") as store:
        manager, first, adapters = connected(store, clock, body=b"first", providers=("nextcloud",))
        second = receive(store, b"second", nc=True)
        store.finish_nextcloud(second["id"], "verified", clock())
        bind(manager, adapters["nextcloud"], second, "nextcloud", second["id"])
        manager.schedule(first["id"])
        clock.now += 1
        manager.schedule(second["id"])
        adapter = adapters["nextcloud"]
        original_purge = adapter.purge
        def conditional_failure(binding, operation):
            if binding["item_id"] == first["id"]:
                raise RuntimeError("synthetic transient")
            return original_purge(binding, operation)
        adapter.purge = conditional_failure
        clock.now += 86400
        assert manager.process_due()
        assert manager.process_due()
        assert store.get(second["id"]) is None
        assert (store.originals / first["id"]).is_file()
        assert manager.capability(first["id"])["reason_code"] == "deletion_retry_required"


def test_authoritative_entity_reappearing_keeps_last_original(tmp_path):
    clock = Clock()
    with Store(tmp_path / "data") as store:
        manager, item, adapters = connected(store, clock, providers=("nextcloud",))
        manager.schedule(item["id"])
        adapters["nextcloud"].reappear = True
        clock.now += 86400
        assert manager.process_due()
        assert (store.originals / item["id"]).is_file()
        assert manager.capability(item["id"])["state"] == "purging"


@pytest.mark.parametrize("case", ["no_adapter", "legacy_receipt", "queued", "shared_paperless", "shared_nextcloud", "changed_revision"])
def test_unknown_unmanaged_shared_or_changed_targets_never_purge(tmp_path, case):
    clock = Clock()
    with Store(tmp_path / "data") as store:
        manager, item, adapters = connected(store, clock)
        if case == "no_adapter":
            manager = Deletions(store, clock=clock)
        elif case == "legacy_receipt":
            with store._connect() as db:
                db.execute("DELETE FROM deletion_bindings WHERE item_id=?", (item["id"],))
        elif case == "queued":
            with store._connect() as db:
                db.execute("UPDATE paperless_imports SET state='queued' WHERE item_id=?", (item["id"],))
        elif case == "shared_paperless":
            other = receive(store, b"other")
            store.reserve_paperless(other["id"])
            store.finish_paperless(other["id"], "submitting", "review", document_id=123)
        elif case == "shared_nextcloud":
            other = receive(store, b"other")
            store.record_provider_check(other["id"], "nextcloud", "current", clock(), 30, {"file_id": item["id"]}, None)
        elif case == "changed_revision":
            adapters["nextcloud"].objects[item["id"]]["revision"] = "new-revision"
        with pytest.raises(DeletionUnavailable):
            manager.schedule(item["id"])
        assert all(not adapter.calls for adapter in adapters.values())
        assert (store.originals / item["id"]).is_file()


def test_local_unlink_intent_replays_after_crash_without_losing_other_files(tmp_path, monkeypatch):
    clock = Clock()
    root = tmp_path / "data"
    with Store(root) as store:
        manager = Deletions(store, adapters={}, clock=clock)
        item = receive(store)
        unrelated = store.root / "unrelated"
        unrelated.write_bytes(b"keep")
        manager.schedule(item["id"])
        clock.now += 86400
        import universal_inbox.deletion as module
        real_sync = module._sync_directory
        def crash_after_unlink(path):
            raise SystemExit("synthetic local crash")
        with monkeypatch.context() as patch:
            patch.setattr(module, "_sync_directory", crash_after_unlink)
            with pytest.raises(SystemExit):
                manager.process_due()
        assert not (store.originals / item["id"]).exists()
    with Store(root) as store:
        manager = Deletions(store, adapters={}, clock=clock)
        assert manager.process_due()
        assert manager.list() == {"total": 0, "items": []}
        assert unrelated.read_bytes() == b"keep"


@pytest.mark.parametrize("body", ['{"confirm":1}', '{"confirm":true,"confirm":true}', '{"confirm":true,"extra":0}', '[]', 'null', '"yes"', '{bad'])
def test_schedule_json_is_strict_and_never_deletes(tmp_path, body):
    with Store(tmp_path / "data") as store:
        item = receive(store)
        app = create_app(store, 42000, "synthetic-owner", deletion_adapters={})
        with TestClient(app, base_url="http://127.0.0.1:42000") as client:
            response = client.post(f"/api/items/{item['id']}/deletion", content=body,
                                   headers={"Authorization": "Bearer synthetic-owner", "Content-Type": "application/json"})
            assert response.status_code == 400
            assert (store.originals / item["id"]).exists()


def test_positive_api_queue_schedule_restore_and_bounds(tmp_path):
    clock = Clock()
    with Store(tmp_path / "data") as store:
        item = receive(store)
        app = create_app(store, 42000, "synthetic-owner", deletion_adapters={}, deletion_clock=clock)
        with TestClient(app, base_url="http://127.0.0.1:42000") as client:
            auth = {"Authorization": "Bearer synthetic-owner"}
            url = f"/api/items/{item['id']}/deletion"
            assert client.get(url, headers=auth).json()["can_schedule"] is True
            assert client.post(url, json={"confirm": True}, headers=auth).json()["state"] == "pending"
            result = client.get("/api/deletions", headers=auth).json()
            assert result["total"] == 1 and result["items"][0]["can_restore"] is True
            assert "binding" not in json.dumps(result)
            for query in ("?limit=101", "?limit=0", "?offset=-1", "?limit=1&limit=2", "?secret=1"):
                assert client.get("/api/deletions" + query, headers=auth).status_code == 400
            assert client.post(url + "/restore", json={}, headers=auth).json()["state"] == "active"
            assert client.get("/api/deletions", headers=auth).json()["total"] == 0
            assert client.post(url, json={"confirm": True}, headers={**auth, "Content-Type": "text/plain"}).status_code == 400
            assert client.post(url, content=b" " * 4097, headers={**auth, "Content-Type": "application/json"}).status_code == 400


def test_fetched_provider_jobs_and_direct_calls_cannot_send_after_schedule(tmp_path, monkeypatch):
    clock = Clock()
    requests = []
    def deny_network(request):
        requests.append(request.method)
        raise AssertionError("Provider IO must remain fenced")
    with Store(tmp_path / "data") as store:
        manager, item, _ = connected(store, clock)
        manager.schedule(item["id"])
        monkeypatch.setattr(store, "nextcloud_due", lambda now: item)
        nc = Nextcloud("fixture", "synthetic-password", transport=httpx.MockTransport(deny_network))
        pl = Paperless("a" * 40, transport=httpx.MockTransport(deny_network))
        try:
            assert nc.process_due(store) is False
            assert nc.copy(store, item) == "deletion_pending"
            assert pl.submit(store, item)["state"] == "archived"
            assert pl.status(store, item)["state"] == "archived"
            assert not requests
        finally:
            nc.client.close()
            pl.client.close()


def test_foreign_revision_or_local_change_at_expiry_preserves_original(tmp_path):
    clock = Clock()
    with Store(tmp_path / "data") as store:
        manager, item, adapters = connected(store, clock, providers=("nextcloud",))
        manager.schedule(item["id"])
        adapters["nextcloud"].objects[item["id"]]["revision"] = "foreign-revision"
        clock.now += 86400
        manager.process_due()
        assert not adapters["nextcloud"].calls
        assert (store.originals / item["id"]).is_file()


def test_simultaneous_expiry_and_undo_cannot_restore_after_deadline(tmp_path):
    clock = Clock()
    with Store(tmp_path / "data") as store:
        manager, item, _ = connected(store, clock)
        manager.schedule(item["id"])
        clock.now += 86400
        start = Event()
        results = []
        def undo():
            assert start.wait(5)
            try:
                manager.restore(item["id"])
                results.append("restored")
            except DeletionUnavailable:
                results.append("restore_denied")
        thread = Thread(target=undo)
        thread.start()
        start.set()
        manager.process_due()
        thread.join(5)
        assert not thread.is_alive() and results == ["restore_denied"]
        manager.process_due()  # expiry may have initially yielded to undo admission
        assert store.get(item["id"]) is None


@pytest.mark.parametrize("owner", [False, True])
def test_owner_command_auth_origin_and_mobile_scope(tmp_path, owner):
    class Access:
        def principal(self, headers):
            return b"fixture" if (b"cf-access-jwt-assertion", b"fixture") in headers else None
    clock = Clock()
    with Store(tmp_path / "data") as store:
        item = receive(store)
        app = create_app(store, 42000, "synthetic-owner", android_web_app=True,
                         mobile_tunnel=MobileTunnel("inbox.example.com"), cloudflare_access=Access(),
                         cloudflare_desktop_owner=owner, deletion_adapters={}, deletion_clock=clock)
        with TestClient(app.mobile_socket, base_url="http://inbox.example.com") as client:
            url = f"/api/items/{item['id']}/deletion"
            good = {"CF-Access-Jwt-Assertion": "fixture", "Origin": "https://inbox.example.com", "Sec-Fetch-Site": "same-origin"}
            assert client.post(url, json={"confirm": True}).status_code in (403, 404)
            assert client.post(url, json={"confirm": True}, headers={**good, "Origin": "https://other.example.com"}).status_code in (403, 404)
            assert client.post(url, json={"confirm": True}, headers={k:v for k,v in good.items() if k != "Sec-Fetch-Site"}).status_code in (403, 404)
            assert client.post(url, json={"confirm": True}, headers=good).status_code == (200 if owner else 404)
            assert client.get("/api/deletions", headers=good).status_code == (200 if owner else 404)
            if owner:
                assert client.post(url + "/restore", json={}, headers=good).status_code == 200


def test_deep_json_and_unknown_command_query_are_bounded(tmp_path):
    with Store(tmp_path / "data") as store:
        item = receive(store)
        app = create_app(store, 42000, "synthetic-owner", deletion_adapters={})
        with TestClient(app, base_url="http://127.0.0.1:42000") as client:
            auth = {"Authorization": "Bearer synthetic-owner", "Content-Type": "application/json"}
            url = f"/api/items/{item['id']}/deletion"
            assert client.post(url, content=b"[" * 1500 + b"]" * 1500, headers=auth).status_code == 400
            assert client.post(url + "?anything=1", json={"confirm": True}, headers=auth).status_code == 400


def test_worker_drains_bounded_batches_and_stops_without_waiting_thirty_seconds(tmp_path, monkeypatch):
    with Store(tmp_path / "data") as store:
        manager = Deletions(store, adapters={})
        completed = Event()
        calls = []
        def work():
            calls.append(1)
            if len(calls) == 20:
                completed.set()
            return len(calls) <= 20
        monkeypatch.setattr(manager, "process_due", work)
        close = manager.start()
        try:
            assert completed.wait(3)
        finally:
            close()
        assert 20 <= len(calls) <= 21


def test_binding_registration_after_completed_purge_cannot_create_orphan(tmp_path):
    clock = Clock()
    with Store(tmp_path / "data") as store:
        manager, item, adapters = connected(store, clock, providers=("nextcloud",))
        binding = deepcopy(adapters["nextcloud"].objects[item["id"]])
        manager.schedule(item["id"])
        clock.now += 86400
        manager.process_due()
        with pytest.raises(DeletionUnavailable):
            manager.register_binding(item["id"], "nextcloud", binding)
        with store._connect() as db:
            assert db.execute("SELECT COUNT(*) FROM deletion_bindings").fetchone()[0] == 0


def test_stale_provider_and_android_work_after_final_purge_cannot_recreate_metadata(tmp_path, monkeypatch):
    clock = Clock()
    with Store(tmp_path / "data") as store:
        manager, item, _ = connected(store, clock, providers=("nextcloud",))
        stale_due = (item, None, None)
        manager.schedule(item["id"])
        clock.now += 86400
        assert manager.process_due()
        calls = []
        @contextmanager
        def connector(provider):
            calls.append(provider)
            raise AssertionError("Stale work must not reach provider")
            yield
        monkeypatch.setattr(store, "provider_due", lambda provider, now: stale_due)
        ProviderMonitor(store, connector).check_due("nextcloud", clock())
        assert calls == []
        with store.item_operation(item["id"]) as admitted:
            assert not admitted
        with pytest.raises(StoreBusy):
            store.issue_android_receipt(item["id"], b"synthetic-principal")
        # Defense in depth for callers bypassing admission: atomic INSERT-SELECT
        # must not create orphan rows in legacy databases without FK enforcement.
        with pytest.raises(StoreBusy):
            store._issue_android_receipt(item["id"], b"synthetic-principal")
        store.record_provider_check(item["id"], "nextcloud", "current", clock(), 30,
                                    {"file_id": "private-id"}, {"name": "private-name"})
        with store._connect() as db:
            assert db.execute("SELECT COUNT(*) FROM android_receipts").fetchone()[0] == 0
            assert db.execute("SELECT COUNT(*) FROM provider_checks").fetchone()[0] == 0
        assert store.analyse(item["id"]) is None


@pytest.mark.parametrize("case", ["replacement_request", "fresh_backoff", "clock_correction"])
def test_stale_expiry_selection_requires_current_generation_deadline_and_backoff(tmp_path, monkeypatch, case):
    clock = Clock()
    with Store(tmp_path / "data") as store:
        manager, item, adapters = connected(store, clock, providers=("nextcloud",))
        manager.schedule(item["id"])
        clock.now += 86400
        ordinary_admission = store.item_operation
        injected = False
        @contextmanager
        def delayed_admission(item_id, *, exclusive=False, deletion=False):
            nonlocal injected
            if deletion and exclusive and not injected:
                injected = True
                if case == "replacement_request":
                    # Old request A was selected due. A clock correction allows
                    # undo, then a distinct request B has a future deadline.
                    clock.now -= 100
                    manager.restore(item_id)
                    manager.schedule(item_id)
                elif case == "fresh_backoff":
                    # Another runner already tried the same request and stored
                    # a future retry time before this selected runner admitted.
                    adapters["nextcloud"].fail = True
                    assert manager.process_due()
                else:
                    clock.now -= 1
            with ordinary_admission(item_id, exclusive=exclusive, deletion=deletion) as admitted:
                yield admitted
        monkeypatch.setattr(store, "item_operation", delayed_admission)
        assert manager.process_due() is False
        assert not adapters["nextcloud"].calls
        assert (store.originals / item["id"]).is_file()
        result = manager.capability(item["id"])
        assert result["state"] == ("purging" if case == "fresh_backoff" else "pending")
        with store._connect() as db:
            assert db.execute("SELECT attempts FROM deletion_requests WHERE item_id=?", (item["id"],)).fetchone()[0] == (1 if case == "fresh_backoff" else 0)
