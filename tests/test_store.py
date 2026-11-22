from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from universal_inbox import store as storage
from universal_inbox.store import Store, StoreBusy


def put(store, data, filename="fixture.txt"):
    upload = store.new_upload()
    try:
        upload.append(data)
        return store.receive(upload, filename, None)
    finally:
        upload.close()


def test_concurrent_exact_duplicates_share_one_original(tmp_path):
    data = b"fixture"
    gate = Barrier(8)
    with Store(tmp_path / "data") as store:
        def worker(number):
            gate.wait(timeout=5)
            return put(store, data, f"{number}.txt")

        with ThreadPoolExecutor(max_workers=8) as workers:
            outcomes = list(workers.map(worker, range(8)))
        ids = {item["id"] for item, _duplicate in outcomes}
        assert len(ids) == 1
        assert sum(not duplicate for _item, duplicate in outcomes) == 1
        assert len(list(store.originals.iterdir())) == 1
        assert len(list(store.staging.iterdir())) == 0
        assert (store.originals / ids.pop()).read_bytes() == data


@pytest.mark.parametrize("moved", [False, True])
def test_restart_finishes_reserved_upload_and_discards_abandoned_partial(tmp_path, monkeypatch, moved):
    root = tmp_path / "data"
    data = b"complete fixture"
    promote = storage._promote
    with Store(root) as store:
        with monkeypatch.context() as patch:
            def interrupted(source, target):
                if moved:
                    promote(source, target)
                raise OSError()

            patch.setattr(storage, "_promote", interrupted)
            with pytest.raises(OSError):
                put(store, data)
        pending = list((store.originals if moved else store.staging).iterdir())
        assert len(pending) == 1
        item_id = pending[0].stem
        assert store.get(item_id) is None
        partial = store.new_upload()
        partial.append(b"partial")
        partial._file.close()

    with Store(root) as store:
        item = store.get(item_id)
        assert item is not None
        assert item["status"] == "stored"
        assert (store.originals / item_id).read_bytes() == data
        assert list(store.staging.iterdir()) == []
        assert put(store, data) == (item, True)


def test_lock_and_interrupted_analysis_recovery(tmp_path):
    root = tmp_path / "data"
    with Store(root) as store:
        with pytest.raises(StoreBusy), Store(root):
            pytest.fail("LOCK_NOT_ENFORCED")
        item, _ = put(store, b"fixture")
        with store._connect() as db:
            db.execute("UPDATE items SET status = 'processing' WHERE id = ?", (item["id"],))

    with Store(root) as store:
        recovered = store.get(item["id"])
        assert recovered["status"] == "stored"
        assert recovered["reason_codes"] == ["analysis_interrupted"]
        assert store.analyse(item["id"])["status"] == "ready"


def test_pending_duplicate_recovers_without_restart(tmp_path, monkeypatch):
    data = b"recover by retry"
    with Store(tmp_path / "data") as store:
        with monkeypatch.context() as patch:
            def interrupted(_source, _target):
                raise OSError()

            patch.setattr(storage, "_promote", interrupted)
            with pytest.raises(OSError):
                put(store, data)
        pending = next(store.staging.iterdir()).stem
        item, duplicate = put(store, data, "different.txt")
        assert duplicate
        assert item["id"] == pending
        assert item["filename"] == "fixture.txt"
        assert (store.originals / pending).read_bytes() == data
        assert not list(store.staging.iterdir())


def test_analysis_retries_after_transient_original_access_error(tmp_path, monkeypatch):
    with Store(tmp_path / "data") as store:
        item, _ = put(store, b"retry fixture")
        with monkeypatch.context() as patch:
            def blocked(*_args):
                raise PermissionError()

            patch.setattr(store, "original", blocked)
            failed = store.analyse(item["id"])
            assert failed["status"] == "failed"
            assert failed["reason_codes"] == ["original_read_failed"]
        assert store.analyse(item["id"])["status"] == "ready"


def test_status_queries_preserve_active_analysis(tmp_path, monkeypatch):
    entered = Event()
    release = Event()
    with Store(tmp_path / "data") as store:
        item, _ = put(store, b"retry fixture")
        analyse = store._analyse_item

        def delayed(current):
            entered.set()
            if not release.wait(timeout=8):
                raise TimeoutError()
            return analyse(current)

        monkeypatch.setattr(store, "_analyse_item", delayed)
        with ThreadPoolExecutor(max_workers=1) as worker:
            result = worker.submit(store.analyse, item["id"])
            try:
                assert entered.wait(timeout=3)
                active = store.get(item["id"])
                assert active["status"] == "processing"
                assert store.list("", "failed", 100, 0) == ([], 0)
                assert store.list("", "processing", 100, 0) == ([active], 1)
            finally:
                release.set()
            assert result.result(timeout=5)["status"] == "ready"


def test_close_holds_process_lock_while_catalogue_writer_drains(tmp_path, monkeypatch):
    root = tmp_path / "data"
    entered = Event()
    release = Event()
    promote = storage._promote

    def delayed(source, destination):
        entered.set()
        if not release.wait(timeout=8):
            raise TimeoutError()
        promote(source, destination)

    monkeypatch.setattr(storage, "_promote", delayed)
    store = Store(root).__enter__()
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            upload = workers.submit(put, store, b"drain fixture")
            try:
                assert entered.wait(timeout=3)
                closing = workers.submit(store.__exit__)
                assert store._closing.wait(timeout=3)
                with pytest.raises(StoreBusy), Store(root):
                    pytest.fail("STORE_UNLOCKED_BEFORE_WRITER_DRAINED")
            finally:
                release.set()
            assert upload.result(timeout=5)[0]["status"] == "stored"
            closing.result(timeout=5)
    finally:
        if store._owner is not None:
            store.__exit__()
