"""Durable delayed deletion with explicit, currently unavailable live adapters.

During the grace period no provider file is moved or deleted. Binding an adapter
is an application construction decision; there is no CLI/configuration shortcut
that turns existing upload credentials into destructive authorization.
"""

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from threading import Event, Thread
from time import time
from uuid import uuid4

from .store import OriginalUnavailable, _checked_file, _ordinary, _sync_directory
import stat


class DeletionUnavailable(Exception):
    pass


def _instant(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value < 4102444800:
        raise DeletionUnavailable()
    return float(value)


def _iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def _binding(value, item, provider):
    """Accept only a bounded creation-ownership contract, never a filename."""
    if not isinstance(value, dict) or set(value) != {
        "item_id", "server", "account", "container", "object_id", "revision", "ownership", "sha256", "size_bytes"
    }:
        raise DeletionUnavailable()
    ownership = value["ownership"] == "created_for_item" or (provider == "nextcloud" and value["ownership"] == "managed_for_item")
    if value["item_id"] != item["id"] or not ownership or value["sha256"] != item["sha256"] or type(value["size_bytes"]) is not int or value["size_bytes"] != item["size_bytes"]:
        raise DeletionUnavailable()
    for key in ("server", "account", "container", "object_id", "revision"):
        text = value[key]
        if not isinstance(text, str) or not text or len(text) > 256 or any(ord(c) < 32 or ord(c) == 127 for c in text):
            raise DeletionUnavailable()
    if provider not in ("nextcloud", "paperless"):
        raise DeletionUnavailable()
    return value


class Deletions:
    """Same-Store state machine; adapters must conditionally purge exact entities.

    Adapter protocol:
    check(binding) -> True proves current identity/revision and creation ownership;
    absent(binding, operation_id) -> True proves permanent authoritative absence,
    including trash and lineage, NOT merely a 404 at the old active path;
    purge(binding, operation_id) is idempotent and conditional on the binding.
    These operations are deliberately not implemented by the existing connectors.
    """

    def __init__(self, store, *, adapters=None, clock=time):
        self.store = store
        self.adapters = None if adapters is None else dict(adapters)
        if self.adapters is not None and set(self.adapters) - {"nextcloud", "paperless"}:
            raise ValueError("Unknown deletion adapter")
        self.clock = clock

    def register_binding(self, item_id, provider, binding):
        """Trusted adapter hook; no HTTP/CLI endpoint writes ownership claims."""
        if self.adapters is None or provider not in self.adapters:
            raise DeletionUnavailable()
        with self.store.item_operation(item_id, exclusive=True) as admitted:
            item = self.store.get(item_id)
            if not admitted or item is None:
                raise DeletionUnavailable()
            value = _binding(binding, item, provider)
            if self.adapters[provider].check(value) is not True:
                raise DeletionUnavailable()
            with self.store._connect() as db:
                db.execute("INSERT INTO deletion_bindings VALUES(?,?,?)", (item_id, provider, json.dumps(value, sort_keys=True)))

    def _snapshot(self, item_id):
        with self.store._connect() as db:
            row = db.execute("SELECT * FROM items WHERE id=? AND published=1", (item_id,)).fetchone()
            request = db.execute("SELECT * FROM deletion_requests WHERE item_id=?", (item_id,)).fetchone()
        return self.store._item(row), dict(request) if request else None

    def enroll(self, item_id):
        """Enroll private provider attestations; never replace a saved binding."""
        if self.adapters is None or not any(hasattr(a, "binding_for") for a in self.adapters.values()):
            return
        with self.store.item_operation(item_id, exclusive=True) as admitted:
            if not admitted:
                raise DeletionUnavailable()
            item, request = self._snapshot(item_id)
            if item is None or request is not None:
                raise DeletionUnavailable()
            with self.store._connect() as db:
                nc = db.execute("SELECT state FROM nextcloud_transfers WHERE item_id=?", (item_id,)).fetchone()
                pl = db.execute("SELECT state FROM paperless_imports WHERE item_id=?", (item_id,)).fetchone()
                auto = db.execute("SELECT 1 FROM paperless_automatic WHERE item_id=?", (item_id,)).fetchone()
                existing = {row["provider"]: json.loads(row["binding"]) for row in db.execute("SELECT provider,binding FROM deletion_bindings WHERE item_id=?", (item_id,))}
            if (nc and nc["state"] != "verified") or (pl and pl["state"] != "archived") or (auto and not pl):
                raise DeletionUnavailable()
            required = ({"nextcloud"} if nc else set()) | ({"paperless"} if pl else set())
            new = {}
            for provider in required:
                adapter = self.adapters.get(provider)
                if adapter is None:
                    raise DeletionUnavailable()
                if provider not in existing:
                    if not hasattr(adapter, "binding_for"):
                        raise DeletionUnavailable()
                    new[provider] = _binding(adapter.binding_for(item), item, provider)
            with self.store._connect() as db:
                db.executemany("INSERT INTO deletion_bindings VALUES(?,?,?)", [(item_id, name, json.dumps(binding, sort_keys=True)) for name, binding in new.items()])

    def _required_bindings(self, item):
        with self.store._connect() as db:
            nc = db.execute("SELECT * FROM nextcloud_transfers WHERE item_id=?", (item["id"],)).fetchone()
            pl = db.execute("SELECT * FROM paperless_imports WHERE item_id=?", (item["id"],)).fetchone()
            auto = db.execute("SELECT 1 FROM paperless_automatic WHERE item_id=?", (item["id"],)).fetchone()
            rows = db.execute("SELECT provider,binding FROM deletion_bindings WHERE item_id=?", (item["id"],)).fetchall()
            if nc and nc["state"] != "verified" or pl and pl["state"] != "archived" or auto and not pl:
                raise DeletionUnavailable()
            if pl and db.execute("SELECT 1 FROM paperless_imports WHERE document_id=? AND item_id!=?", (pl["document_id"], item["id"])).fetchone():
                raise DeletionUnavailable()
            required = ({"nextcloud"} if nc else set()) | ({"paperless"} if pl or auto else set())
            bindings = {r["provider"]: _binding(json.loads(r["binding"]), item, r["provider"]) for r in rows}
            if set(bindings) != required or self.adapters is None or required - set(self.adapters):
                raise DeletionUnavailable()
            for provider, binding in bindings.items():
                for other in db.execute("SELECT binding FROM deletion_bindings WHERE provider=? AND item_id!=?", (provider, item["id"])):
                    value = json.loads(other["binding"])
                    if all(value.get(key) == binding[key] for key in ("server", "account", "container", "object_id")):
                        raise DeletionUnavailable()
                if provider == "paperless" and binding["object_id"] != str(pl["document_id"]):
                    raise DeletionUnavailable()
                if provider == "nextcloud":
                    for observed in db.execute("SELECT baseline,observed FROM provider_checks WHERE provider='nextcloud' AND item_id!=?", (item["id"],)):
                        if any(str((json.loads(raw or "null") or {}).get("file_id", "")) == binding["object_id"] for raw in observed):
                            raise DeletionUnavailable()
        return bindings

    def capability(self, item_id):
        item, request = self._snapshot(item_id)
        if item is None:
            return None
        if request is None:
            try:
                self.enroll(item_id)
            except Exception:
                pass  # Provider details never cross the owner API.
        result = deletion_capability(self.store, item_id)
        # Public Store.get hides purging rows; use bounded stored projection here.
        if result is None:
            result = {"retention_hours": 24, "scope": "associated_copies_only", "backup_policy": "existing_retention", "targets": []}
        now = _instant(self.clock())
        result.update(can_schedule=False, can_restore=False, state="active", delete_after=None)
        if request:
            result.update(state=request["state"], delete_after=_iso(request["delete_after"]),
                          can_restore=request["state"] == "pending" and now < request["delete_after"],
                          reason_code="deletion_retry_required" if request["reason"] else None)
            with self.store._connect() as db:
                targets = db.execute("SELECT provider,state FROM deletion_targets WHERE item_id=? ORDER BY provider", (item_id,)).fetchall()
            result["targets"] = [{"provider": "inbox", "state": request["local_state"]}] + [dict(t) for t in targets]
        else:
            try:
                self._required_bindings(item)
                result.update(can_schedule=True, reason_code=None)
            except (DeletionUnavailable, ValueError, TypeError):
                pass
        return result

    def schedule(self, item_id):
        try:
            self.enroll(item_id)
        except Exception:
            raise DeletionUnavailable() from None
        with self.store.item_operation(item_id, exclusive=True) as admitted:
            if not admitted:
                raise DeletionUnavailable()
            item, previous = self._snapshot(item_id)
            if item is None or previous:
                raise DeletionUnavailable()
            bindings = self._required_bindings(item)
            self._verify_original(item)
            for provider, binding in bindings.items():
                try:
                    checked = self.adapters[provider].check(binding)
                except Exception:
                    raise DeletionUnavailable() from None
                if checked is not True:
                    raise DeletionUnavailable()
            now = _instant(self.clock())
            with self.store._connect() as db:
                db.execute("INSERT INTO deletion_requests(item_id,request_id,state,requested_at,delete_after) VALUES(?,?,'pending',?,?)",
                           (item_id, uuid4().hex, now, now + 86400))
                db.executemany("INSERT INTO deletion_targets(item_id,provider,binding) VALUES(?,?,?)",
                               [(item_id, name, json.dumps(binding, sort_keys=True)) for name, binding in bindings.items()])
        return self.capability(item_id)

    def restore(self, item_id):
        with self.store.item_operation(item_id, exclusive=True, deletion=True) as admitted:
            if not admitted:
                raise DeletionUnavailable()
            now = _instant(self.clock())
            with self.store._connect() as db:
                changed = db.execute("DELETE FROM deletion_requests WHERE item_id=? AND state='pending' AND delete_after>?", (item_id, now)).rowcount
                if not changed:
                    raise DeletionUnavailable()
                db.execute("DELETE FROM deletion_targets WHERE item_id=?", (item_id,))
        return self.capability(item_id)

    def list(self, limit=100, offset=0):
        if type(limit) is not int or type(offset) is not int or not 1 <= limit <= 100 or offset < 0:
            raise DeletionUnavailable()
        now = _instant(self.clock())
        with self.store._connect() as db:
            db.execute("BEGIN")
            total = db.execute("SELECT COUNT(*) FROM deletion_requests").fetchone()[0]
            rows = db.execute("""SELECT d.*,i.filename FROM deletion_requests d JOIN items i ON i.id=d.item_id
                                 ORDER BY d.requested_at,d.item_id LIMIT ? OFFSET ?""", (limit, offset)).fetchall()
            target_rows = {row["item_id"]: [dict(t) for t in db.execute("SELECT provider,state FROM deletion_targets WHERE item_id=? ORDER BY provider", (row["item_id"],))] for row in rows}
        return {"total": total, "items": [{"item_id": row["item_id"], "filename": row["filename"],
            "requested_at": _iso(row["requested_at"]), "delete_after": _iso(row["delete_after"]),
            "state": row["state"], "can_restore": row["state"] == "pending" and now < row["delete_after"],
            "reason_code": "deletion_retry_required" if row["reason"] else None,
            "targets": [{"provider": "inbox", "state": row["local_state"]}] + target_rows[row["item_id"]]} for row in rows]}

    def _verify_original(self, item, *, missing_ok=False):
        path = self.store._original_path(item["id"])
        info = _checked_file(path, absent_ok=missing_ok)
        if info is None:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if not _ordinary(opened, stat.S_ISREG) or (opened.st_ino, opened.st_dev) != (info.st_ino, info.st_dev):
                raise OriginalUnavailable()
            digest = hashlib.sha256()
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
            if opened.st_size != item["size_bytes"] or digest.hexdigest() != item["sha256"]:
                raise OriginalUnavailable()
        current = _checked_file(path)
        if (current.st_ino, current.st_dev) != (info.st_ino, info.st_dev):
            raise OriginalUnavailable()
        return path

    def process_due(self):
        if self.adapters is None:
            return False
        now = _instant(self.clock())
        with self.store._connect() as db:
            row = db.execute("SELECT item_id,request_id FROM deletion_requests WHERE delete_after<=? AND next_attempt<=? ORDER BY next_attempt,delete_after,item_id LIMIT 1", (now, now)).fetchone()
        if row is None:
            return False
        item_id = row["item_id"]
        with self.store.item_operation(item_id, exclusive=True, deletion=True) as admitted:
            if not admitted:
                return False
            item, request = self._snapshot(item_id)
            now = _instant(self.clock())
            if (item is None or request is None or request["request_id"] != row["request_id"]
                    or now < request["delete_after"] or now < request["next_attempt"]):
                return False
            if request["state"] == "pending":
                with self.store._connect() as db:
                    claimed = db.execute("""UPDATE deletion_requests SET state='purging'
                                         WHERE item_id=? AND request_id=? AND state='pending'
                                         AND delete_after<=? AND next_attempt<=?""",
                                         (item_id, request["request_id"], now, now)).rowcount
                if claimed != 1:
                    return False
            elif request["state"] != "purging":
                return False
            try:
                self._purge(item, request)
            except Exception:
                # Adapter/provider exceptions are deliberately not serialized.
                with self.store._connect() as db:
                    db.execute("""UPDATE deletion_requests SET reason='deletion_retry_required',
                               next_attempt=?+min(300,5*(1<<min(attempts,6))),attempts=min(attempts+1,6)
                               WHERE item_id=? AND request_id=?""", (now, item_id, request["request_id"]))
            return True

    def _purge(self, item, request):
        item_id = item["id"]
        current_bindings = self._required_bindings(item)
        self._verify_original(item, missing_ok=request["local_state"] == "unlink_intent")
        with self.store._connect() as db:
            targets = [dict(row) for row in db.execute("SELECT * FROM deletion_targets WHERE item_id=? ORDER BY provider", (item_id,))]
        if set(current_bindings) != {target["provider"] for target in targets} or any(
            json.loads(target["binding"]) != current_bindings[target["provider"]] for target in targets
        ):
            raise DeletionUnavailable()
        for target in targets:
            if target["state"] == "confirmed_absent":
                continue
            binding = _binding(json.loads(target["binding"]), item, target["provider"])
            adapter = self.adapters.get(target["provider"])
            if adapter is None:
                raise DeletionUnavailable()
            operation = request["request_id"] + ":" + target["provider"]
            if target["state"] != "purge_intent":
                if adapter.check(binding) is not True:
                    raise DeletionUnavailable()
                with self.store._connect() as db:
                    db.execute("UPDATE deletion_targets SET state='purge_intent' WHERE item_id=? AND provider=?", (item_id, target["provider"]))
            # A crash after purge but before receipt is reconciled before retry.
            if adapter.absent(binding, operation) is not True:
                # A durable intent may already have removed the native row.
                # The adapter's conditional, idempotent purge owns retry safety.
                adapter.purge(binding, operation)
                if adapter.absent(binding, operation) is not True:
                    raise DeletionUnavailable()
            with self.store._connect() as db:
                db.execute("UPDATE deletion_targets SET state='confirmed_absent' WHERE item_id=? AND provider=?", (item_id, target["provider"]))
        # Revalidate no legacy/provider reference was added behind the fence.
        with self.store._connect() as db:
            if db.execute("SELECT 1 FROM deletion_targets WHERE item_id=? AND state!='confirmed_absent'", (item_id,)).fetchone():
                raise DeletionUnavailable()
            state = db.execute("SELECT local_state FROM deletion_requests WHERE item_id=?", (item_id,)).fetchone()[0]
        # A confirmed receipt from a prior attempt is not permission to discard
        # the last original if the authoritative entity has reappeared.
        for target in targets:
            binding = json.loads(target["binding"])
            if self.adapters[target["provider"]].absent(binding, request["request_id"] + ":" + target["provider"]) is not True:
                raise DeletionUnavailable()
        path = self._verify_original(item, missing_ok=state == "unlink_intent")
        if state != "unlink_intent":
            with self.store._connect() as db:
                db.execute("UPDATE deletion_requests SET local_state='unlink_intent' WHERE item_id=?", (item_id,))
        if path is not None:
            path.unlink()
        _sync_directory(self.store.originals)
        with self.store._connect() as db:
            db.execute("PRAGMA secure_delete=ON")
            # FKs intentionally cannot be assumed enabled on legacy databases.
            for table in ("android_receipts", "paperless_automatic", "paperless_imports", "nextcloud_transfers", "provider_checks", "deletion_bindings", "deletion_targets", "deletion_requests"):
                db.execute(f"DELETE FROM {table} WHERE item_id=?", (item_id,))
            db.execute("DELETE FROM items WHERE id=?", (item_id,))

    def start(self):
        if self.adapters is None:
            return lambda: None
        stop = Event()
        def work():
            while not stop.is_set():
                processed = 0
                try:
                    for _ in range(16):
                        if stop.is_set() or not self.process_due():
                            break
                        processed += 1
                except Exception:
                    pass
                # Drain bounded batches without adding 30 seconds per file;
                # yield between full batches and remain interruptible.
                stop.wait(0.1 if processed == 16 else 30)
        worker = Thread(target=work, name="inbox-deletion")
        worker.start()
        def close():
            stop.set()
            worker.join()
        return close


def deletion_capability(store, item_id):
    """Return a bounded owner-facing projection without contacting providers."""
    if store.get(item_id) is None:
        return None
    nextcloud = store.nextcloud_status(item_id)
    paperless = store.paperless_job(item_id)
    nextcloud_state = (
        "associated" if nextcloud and nextcloud["state"] == "verified" else
        "processing" if nextcloud else "not_linked"
    )
    paperless_state = (
        "associated" if paperless and paperless["document_id"] is not None else
        "processing" if paperless or store.paperless_scheduled(item_id) else "not_linked"
    )
    return {
        "can_schedule": False,
        "state": "active",
        "reason_code": "provider_deletion_unavailable",
        "retention_hours": 24,
        "scope": "associated_copies_only",
        "backup_policy": "existing_retention",
        "targets": [
            {"provider": "inbox", "state": "stored"},
            {"provider": "nextcloud", "state": nextcloud_state,
             "reason_code": "authoritative_deletion_unavailable"},
            {"provider": "paperless", "state": paperless_state,
             "reason_code": "authoritative_deletion_unavailable"},
        ],
    }
