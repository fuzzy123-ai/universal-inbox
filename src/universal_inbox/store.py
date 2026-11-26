"""Durable metadata and private, immutable original storage."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from secrets import token_urlsafe
import sqlite3
import stat
from threading import Condition, Event, Lock
import unicodedata
from uuid import uuid4

from .processing import SAMPLE_BYTES, Analysis, analyse_original, classify


ITEM_ID = re.compile(r"[0-9a-f]{32}")
STATUSES = frozenset({"stored", "processing", "ready", "needs_review", "failed"})
DEFAULT_UPLOAD_LIMIT = 2 * 1024**3

SCHEMA = """
CREATE TABLE IF NOT EXISTS mobile_sessions (
    scope TEXT NOT NULL,
    digest BLOB NOT NULL,
    expires REAL NOT NULL,
    PRIMARY KEY (scope, digest)
);

CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    relative_path TEXT,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    family TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'stored',
    reason_codes TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    truncated INTEGER NOT NULL DEFAULT 0,
    published INTEGER NOT NULL DEFAULT 0,
    confirmed_at TEXT,
    intake TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS paperless_imports (
    item_id TEXT PRIMARY KEY REFERENCES items(id),
    state TEXT NOT NULL,
    task_id TEXT,
    document_id INTEGER,
    reason TEXT,
    confirmed_at TEXT
);

CREATE TABLE IF NOT EXISTS android_receipts (
    digest BLOB PRIMARY KEY,
    principal BLOB NOT NULL,
    item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS paperless_automatic (
    item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS nextcloud_transfers (
    item_id TEXT PRIMARY KEY REFERENCES items(id),
    state TEXT NOT NULL DEFAULT 'pending',
    reason TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt REAL NOT NULL DEFAULT 0,
    confirmed_at TEXT
);
CREATE INDEX IF NOT EXISTS nextcloud_due ON nextcloud_transfers (state, next_attempt, item_id);

CREATE TABLE IF NOT EXISTS deletion_requests (
    item_id TEXT PRIMARY KEY REFERENCES items(id),
    request_id TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK(state IN ('pending', 'purging')),
    requested_at REAL NOT NULL,
    delete_after REAL NOT NULL,
    local_state TEXT NOT NULL DEFAULT 'ready',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt REAL NOT NULL DEFAULT 0,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS deletion_bindings (
    item_id TEXT NOT NULL REFERENCES items(id),
    provider TEXT NOT NULL CHECK(provider IN ('nextcloud', 'paperless')),
    binding TEXT NOT NULL,
    PRIMARY KEY(item_id, provider)
);
CREATE TABLE IF NOT EXISTS deletion_targets (
    item_id TEXT NOT NULL REFERENCES deletion_requests(item_id),
    provider TEXT NOT NULL,
    binding TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'ready',
    PRIMARY KEY(item_id, provider)
);

CREATE TABLE IF NOT EXISTS provider_checks (
    item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK (provider IN ('nextcloud', 'paperless')),
    state TEXT NOT NULL,
    checked_at REAL NOT NULL,
    next_check REAL NOT NULL,
    baseline TEXT,
    observed TEXT,
    PRIMARY KEY (item_id, provider)
);

"""


class StoreBusy(Exception):
    pass


class OriginalUnavailable(Exception):
    pass


class UploadTooLarge(Exception):
    pass


def _ordinary(info, mode_check):
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    return mode_check(info.st_mode) and not reparse


def _checked_file(path, *, absent_ok=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if absent_ok:
            return None
        raise OriginalUnavailable() from None
    if not _ordinary(info, stat.S_ISREG):
        raise OriginalUnavailable()
    return info


def _private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not _ordinary(info, stat.S_ISDIR):
        raise OriginalUnavailable()
    if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise OriginalUnavailable()


def _open_private(path, *, exclusive=False):
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    if exclusive:
        flags |= os.O_EXCL
    else:
        _checked_file(path, absent_ok=True)
    return os.fdopen(os.open(path, flags, 0o600), "r+b")


def _lock_file(handle):
    try:
        if os.name == "nt":
            import msvcrt
            # Windows permits byte-range locks extending beyond the end of the file.
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise StoreBusy() from None


def _sync_directory(path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _promote(source, destination):
    if os.name == "nt":
        from ctypes import WinDLL, WinError, wintypes
        move = WinDLL("kernel32", use_last_error=True).MoveFileExW
        move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
        move.restype = wintypes.BOOL
        movefile_write_through = 0x00000008
        if not move(str(source), str(destination), movefile_write_through):
            raise WinError()
    else:
        os.rename(source, destination)


def _clean_display(value, limit):
    visible = (char for char in value[:limit * 4] if unicodedata.category(char) not in {"Cc", "Cf", "Cs"})
    return "".join(visible).strip()[:limit]


def display_filename(value):
    name = _clean_display(re.split(r"[/\\]", value)[-1], 255)
    return name if name and name not in {".", ".."} else "upload"


def display_relative_path(value):
    if value is None:
        return None
    return _clean_display(value.replace("\\", "/"), 1024) or None


class Upload:
    def __init__(self, directory, limit):
        self.id = uuid4().hex
        self.path = directory / f"{self.id}.part"
        self._file = _open_private(self.path, exclusive=True)
        self._limit = limit
        self._digest = hashlib.sha256()
        self.size = 0
        self.sample = bytearray()
        self.reserved = False

    def append(self, chunk):
        if self.size + len(chunk) > self._limit:
            raise UploadTooLarge()
        self._file.write(chunk)
        self._digest.update(chunk)
        self.sample.extend(chunk[:max(0, SAMPLE_BYTES - len(self.sample))])
        self.size += len(chunk)

    def seal(self):
        self._file.flush()
        os.fsync(self._file.fileno())
        self._file.close()
        _sync_directory(self.path.parent)
        return self._digest.hexdigest()

    def close(self):
        try:
            self._file.close()
        finally:
            if not self.reserved:
                self.path.unlink(missing_ok=True)


class Store:
    def __init__(self, root: Path, upload_limit: int = DEFAULT_UPLOAD_LIMIT):
        self.root = root.absolute()
        self.originals = self.root / "originals"
        self.staging = self.root / "staging"
        self.database = self.root / "inbox.sqlite3"
        self.upload_limit = upload_limit
        self._publication_lock = Lock()
        self._analysis_lock = Condition()
        self._analysing = set()
        self._closing = Event()
        self._lifecycle = Condition()
        self._item_admissions = {}
        self._exclusive_items = set()
        self._owner = None

    def __enter__(self):
        _private_directory(self.root)
        owner = _open_private(self.root / ".lock")
        try:
            _lock_file(owner)
            _private_directory(self.originals)
            _private_directory(self.staging)
            with _open_private(self.database):
                pass
            with self._connect() as db:
                db.executescript(SCHEMA)
                if not any(column["name"] == "intake" for column in db.execute("PRAGMA table_info(items)")):
                    db.execute("ALTER TABLE items ADD COLUMN intake TEXT NOT NULL DEFAULT '{}'")
                for table, migration in (
                    ("items", "ALTER TABLE items ADD COLUMN confirmed_at TEXT"),
                    ("paperless_imports", "ALTER TABLE paperless_imports ADD COLUMN confirmed_at TEXT"),
                    ("nextcloud_transfers", "ALTER TABLE nextcloud_transfers ADD COLUMN confirmed_at TEXT"),
                ):
                    if not any(column["name"] == "confirmed_at" for column in db.execute("PRAGMA table_info(" + table + ")")):
                        db.execute(migration)
                db.execute(
                    "UPDATE paperless_imports SET state='review', reason='submission_uncertain' WHERE state='submitting'"
                )
                db.execute("CREATE INDEX IF NOT EXISTS items_newest ON items (published, created_at DESC, id DESC)")
            self._recover()
        except BaseException:
            owner.close()
            raise
        self._owner = owner
        self._closing.clear()
        return self

    def __exit__(self, *exc):
        self._closing.set()
        with self._lifecycle:
            self._lifecycle.wait_for(lambda: not self._item_admissions)
        # An interrupted ASGI request may have left a synchronous worker
        # running. Keep ownership until admitted catalogue writes are done.
        with self._publication_lock, self._analysis_lock:
            self._analysis_lock.wait_for(lambda: not self._analysing)
            self._owner.close()
            self._owner = None

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.database, timeout=10)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous = EXTRA")
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def item_operation(self, item_id, *, exclusive=False, deletion=False):
        """Admit complete item operations, not merely scheduler selection.

        The condition is released before IO. Scheduling uses an exclusive
        admission to prevent work starting between verification and its CAS.
        Store's OS ownership lock excludes other Store processes.
        """
        with self._lifecycle:
            with self._connect() as db:
                held = db.execute("SELECT 1 FROM deletion_requests WHERE item_id=?", (item_id,)).fetchone()
                exists = db.execute("SELECT 1 FROM items WHERE id=? AND published=1", (item_id,)).fetchone()
            admitted = bool(exists) and not self._closing.is_set() and item_id not in self._exclusive_items and (
                deletion or not held
            ) and (not exclusive or not self._item_admissions.get(item_id))
            if admitted:
                self._item_admissions[item_id] = self._item_admissions.get(item_id, 0) + 1
                if exclusive:
                    self._exclusive_items.add(item_id)
        try:
            yield admitted
        finally:
            if admitted:
                with self._lifecycle:
                    self._item_admissions[item_id] -= 1
                    if not self._item_admissions[item_id]:
                        del self._item_admissions[item_id]
                    if exclusive:
                        self._exclusive_items.remove(item_id)
                    self._lifecycle.notify_all()

    def mobile_sessions(self, scope, now):
        with self._connect() as db:
            rows = db.execute(
                "SELECT digest, expires FROM mobile_sessions WHERE scope = ? AND expires > ?",
                (scope, now),
            )
            return {row["digest"]: row["expires"] for row in rows}

    def save_mobile_sessions(self, scope, sessions):
        with self._connect() as db:
            db.execute("DELETE FROM mobile_sessions WHERE scope = ?", (scope,))
            db.executemany("INSERT INTO mobile_sessions (scope, digest, expires) VALUES (?, ?, ?)",
                           ((scope, digest, expires) for digest, expires in sessions.items()))

    def _recover(self):
        with self._connect() as db:
            pending = db.execute("SELECT id, size_bytes FROM items WHERE published = 0").fetchall()
        for row in pending:
            if self._finish_publication(row["id"], row["size_bytes"]):
                continue
            with self._connect() as db:
                self._forget_pending(db, row["id"])
        # Only generated, unreserved upload paths are abandoned here. A missing
        # or inconsistent published original never causes any original to be deleted.
        for path in self.staging.glob("*.part"):
            if ITEM_ID.fullmatch(path.stem):
                _checked_file(path)
                path.unlink()
        with self._connect() as db:
            db.execute(
                "UPDATE items SET status = 'stored', reason_codes = ? WHERE status = 'processing'",
                (json.dumps(["analysis_interrupted"]),),
            )

    def new_upload(self):
        return Upload(self.staging, self.upload_limit)

    def receive(self, upload: Upload, raw_filename: str, raw_relative_path: str | None, *,
                queue_nextcloud=False, paperless_eligibility=None, intake=None):
        digest = upload.seal()
        filename = display_filename(raw_filename)
        relative = display_relative_path(raw_relative_path)
        classification = classify(filename, bytes(upload.sample))
        with self._publication_lock:
            if self._closing.is_set():
                raise StoreBusy()
            with self._connect() as db:
                previous = db.execute(
                    "SELECT id, size_bytes, published FROM items WHERE sha256 = ?", (digest,)
                ).fetchone()
            if previous is not None:
                prior_id = previous["id"]
                with self._lifecycle, self._connect() as db:
                    if prior_id in self._exclusive_items or db.execute(
                        "SELECT 1 FROM deletion_requests WHERE item_id=?", (prior_id,)
                    ).fetchone():
                        raise StoreBusy()
                    # The publication lock prevents another receive, while this
                    # admission fences a deletion until duplicate handling ends.
                    self._item_admissions[prior_id] = self._item_admissions.get(prior_id, 0) + 1
                try:
                    duplicate = self._receive_duplicate(previous, queue_nextcloud)
                    if duplicate is not None:
                        return duplicate
                finally:
                    with self._lifecycle:
                        self._item_admissions[prior_id] -= 1
                        if not self._item_admissions[prior_id]:
                            del self._item_admissions[prior_id]
                        self._lifecycle.notify_all()
            return self._receive_new(upload, filename, relative, classification, digest, queue_nextcloud, paperless_eligibility, intake)

    def _receive_duplicate(self, previous, queue_nextcloud):
        prior_id = previous["id"]
        if previous["published"]:
            self.original(prior_id, previous["size_bytes"])
            if queue_nextcloud:
                with self._connect() as db:
                    self._enqueue_nextcloud(db, prior_id)
            return self.get(prior_id), True
        if self._finish_publication(prior_id, previous["size_bytes"]):
            if queue_nextcloud:
                with self._connect() as db:
                    self._enqueue_nextcloud(db, prior_id)
            return self.get(prior_id), True
        with self._connect() as db:
            self._forget_pending(db, prior_id)
        return None

    def _receive_new(self, upload, filename, relative, classification, digest, queue_nextcloud, paperless_eligibility, intake):
        # Commit a pending reservation before moving the only complete copy.
        # Once reserved, even a failed promotion leaves the bytes for recovery.
        upload.reserved = True
        with self._connect() as db:
            db.execute(
                """INSERT INTO items
                   (id, filename, relative_path, size_bytes, sha256, created_at, family, reason_codes, intake)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (upload.id, filename, relative, upload.size, digest,
                 datetime.now(timezone.utc).isoformat(), classification.family,
                 json.dumps(classification.reasons), json.dumps(intake or {})),
            )
            if queue_nextcloud:
                self._enqueue_nextcloud(db, upload.id)
            if (paperless_eligibility is not None and "type_mismatch" not in classification.reasons
                    and paperless_eligibility({"filename": filename, "family": classification.family,
                                               "size_bytes": upload.size})):
                db.execute("INSERT INTO paperless_automatic (item_id) VALUES (?)", (upload.id,))
        if not self._finish_publication(upload.id, upload.size):
            raise OriginalUnavailable()
        return self.get(upload.id), False

    def _finish_publication(self, item_id, size):
        destination = self._original_path(item_id)
        existing = _checked_file(destination, absent_ok=True)
        if existing is None:
            staged = self.staging / f"{item_id}.part"
            staged_info = _checked_file(staged, absent_ok=True)
            if staged_info is None:
                return False
            if staged_info.st_size != size:
                raise OriginalUnavailable()
            _promote(staged, destination)
        elif existing.st_size != size:
            raise OriginalUnavailable()
        # Repeat the directory flush when a previous attempt moved the original
        # but failed or stopped before it could publish the metadata.
        _sync_directory(self.originals)
        _sync_directory(self.staging)
        with self._connect() as db:
            db.execute("UPDATE items SET published = 1, confirmed_at = COALESCE(confirmed_at, ?) WHERE id = ?",
                       (datetime.now(timezone.utc).isoformat(), item_id))
        return True

    def _original_path(self, item_id):
        if not ITEM_ID.fullmatch(item_id):
            raise OriginalUnavailable()
        return self.originals / item_id

    def original(self, item_id, expected_size):
        path = self._original_path(item_id)
        info = _checked_file(path)
        if info.st_size != expected_size:
            raise OriginalUnavailable()
        return path, info

    def issue_android_receipt(self, item_id, principal):
        with self.item_operation(item_id) as admitted:
            if not admitted:
                raise StoreBusy()
            return self._issue_android_receipt(item_id, principal)

    def _issue_android_receipt(self, item_id, principal):
        token = token_urlsafe(32)
        with self._connect() as db:
            inserted = db.execute("""INSERT INTO android_receipts
                       SELECT ?,?,id FROM items WHERE id=? AND published=1
                       AND NOT EXISTS(SELECT 1 FROM deletion_requests d WHERE d.item_id=items.id)""",
                       (hashlib.sha256(token.encode("ascii")).digest(), principal, item_id)).rowcount
            if not inserted:
                raise StoreBusy()
        return token

    def android_receipt_item(self, token, principal):
        with self._connect() as db:
            return db.execute(
                """SELECT i.id, i.size_bytes FROM android_receipts r JOIN items i ON i.id = r.item_id
                   WHERE r.digest=? AND r.principal=? AND i.published=1
                     AND NOT EXISTS(SELECT 1 FROM deletion_requests d WHERE d.item_id=i.id)""",
                (hashlib.sha256(token.encode("ascii")).digest(), principal),
            ).fetchone()

    @staticmethod
    def _item(row):
        if row is None:
            return None
        item = {key: row[key] for key in (
            "id", "filename", "relative_path", "size_bytes", "sha256", "created_at", "family", "status"
        )}
        item["reason_codes"] = json.loads(row["reason_codes"])
        item["text_available"] = bool(row["text"])
        if row["intake"] != "{}":
            item["intake"] = json.loads(row["intake"])
        return item

    def _row(self, item_id):
        if not ITEM_ID.fullmatch(item_id):
            return None
        self._reconcile_analyses(item_id)
        with self._connect() as db:
            return db.execute("""SELECT * FROM items WHERE id = ? AND published = 1
                              AND NOT EXISTS(SELECT 1 FROM deletion_requests d
                                             WHERE d.item_id=items.id AND d.state='purging')""", (item_id,)).fetchone()

    @staticmethod
    def _forget_pending(db, item_id):
        removed = db.execute("DELETE FROM items WHERE id = ? AND published = 0", (item_id,))
        if removed.rowcount:
            db.execute("DELETE FROM nextcloud_transfers WHERE item_id = ?", (item_id,))
            db.execute("DELETE FROM paperless_automatic WHERE item_id = ?", (item_id,))

    @staticmethod
    def _enqueue_nextcloud(db, item_id):
        db.execute("INSERT OR IGNORE INTO nextcloud_transfers (item_id) VALUES (?)", (item_id,))

    def connection_history(self, name):
        with self._connect() as db:
            if name == "nextcloud":
                return db.execute("SELECT 1 FROM nextcloud_transfers LIMIT 1").fetchone() is not None
            if name == "paperless":
                return any(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None
                           for table in ("paperless_imports", "paperless_automatic"))
        raise ValueError()

    def connection_pending(self, name):
        with self._connect() as db:
            if name == "nextcloud":
                return db.execute("SELECT COUNT(*) FROM nextcloud_transfers WHERE state != 'verified'").fetchone()[0]
            if name == "paperless":
                return db.execute("""
                    SELECT COUNT(*) FROM paperless_automatic AS a
                    LEFT JOIN paperless_imports AS p ON a.item_id=p.item_id
                    WHERE p.state IS NULL OR p.state IN ('submitting', 'queued')
                """).fetchone()[0] + db.execute("""
                    SELECT COUNT(*) FROM paperless_imports AS p
                    WHERE p.state IN ('submitting', 'queued')
                    AND NOT EXISTS (SELECT 1 FROM paperless_automatic AS a WHERE a.item_id=p.item_id)
                """).fetchone()[0]
        raise ValueError()

    def nextcloud_status(self, item_id):
        with self._connect() as db:
            row = db.execute(
                "SELECT state, reason FROM nextcloud_transfers WHERE item_id = ?", (item_id,),
            ).fetchone()
        return dict(row) if row else None

    def nextcloud_due(self, now):
        with self._connect() as db:
            row = db.execute(
                """SELECT items.* FROM nextcloud_transfers JOIN items ON items.id = nextcloud_transfers.item_id
                   WHERE items.published = 1 AND nextcloud_transfers.state = 'pending'
                     AND NOT EXISTS(SELECT 1 FROM deletion_requests d WHERE d.item_id=items.id)
                     AND nextcloud_transfers.next_attempt <= ?
                   ORDER BY nextcloud_transfers.next_attempt, items.created_at, items.id LIMIT 1""",
                (now,),
            ).fetchone()
        return self._item(row)

    def finish_nextcloud(self, item_id, outcome, now):
        with self._connect() as db:
            if outcome == "verified":
                db.execute(
                    "UPDATE nextcloud_transfers SET state='verified', reason=NULL, confirmed_at=? WHERE item_id=? AND state='pending'",
                    (datetime.fromtimestamp(now, timezone.utc).isoformat(), item_id),
                )
            elif outcome in ("content_mismatch", "source_unavailable"):
                db.execute(
                    "UPDATE nextcloud_transfers SET state='review', reason=? WHERE item_id=? AND state='pending'",
                    (outcome, item_id),
                )
            else:
                db.execute(
                    """UPDATE nextcloud_transfers SET reason=?, attempts=min(attempts+1, 6),
                       next_attempt=? + min(300, 5 * (1 << attempts)) WHERE item_id=? AND state='pending'""",
                    (outcome, now, item_id),
                )

    def paperless_scheduled(self, item_id):
        with self._connect() as db:
            return db.execute("SELECT 1 FROM paperless_automatic WHERE item_id = ?", (item_id,)).fetchone() is not None

    def paperless_automatic_items(self, after, limit=4):
        with self._connect() as db:
            rows = db.execute(
                """SELECT i.* FROM paperless_automatic a JOIN items i ON i.id = a.item_id
                   LEFT JOIN paperless_imports p ON p.item_id = i.id
                   WHERE i.published = 1 AND i.id > ? AND (p.state IS NULL OR p.state = 'queued')
                     AND NOT EXISTS(SELECT 1 FROM deletion_requests d WHERE d.item_id=i.id)
                   ORDER BY i.id LIMIT ?""",
                (after, limit),
            ).fetchall()
        return [self._item(row) for row in rows]

    def paperless_job(self, item_id):
        with self._connect() as db:
            row = db.execute(
                "SELECT state, task_id, document_id, reason FROM paperless_imports WHERE item_id = ?", (item_id,)
            ).fetchone()
        return dict(row) if row else None

    def reserve_paperless(self, item_id):
        with self._connect() as db:
            inserted = db.execute(
                """INSERT OR IGNORE INTO paperless_imports (item_id, state)
                   SELECT id, 'submitting' FROM items WHERE id = ? AND published = 1""",
                (item_id,),
            ).rowcount
        return inserted == 1

    def finish_paperless(self, item_id, previous, state, *, task_id=None, document_id=None, reason=None):
        with self._connect() as db:
            db.execute(
                """UPDATE paperless_imports
                   SET state=?, task_id=COALESCE(?, task_id), document_id=?, reason=?, confirmed_at=?
                   WHERE item_id=? AND state=?""",
                (state, task_id, document_id, reason,
                 datetime.now(timezone.utc).isoformat() if state == "archived" else None, item_id, previous),
            )
        return self.paperless_job(item_id)

    def processing_receipts(self, item_ids):
        if not item_ids:
            return {}
        slots = ",".join("?" for _ in item_ids)
        with self._connect() as db:
            rows = db.execute(
                """SELECT i.id, i.confirmed_at, n.state AS nextcloud_state, n.confirmed_at AS nextcloud_at,
                          p.state AS paperless_state, p.confirmed_at AS paperless_at,
                          EXISTS(SELECT 1 FROM paperless_automatic WHERE item_id=i.id) AS paperless_scheduled
                   FROM items i LEFT JOIN nextcloud_transfers n ON n.item_id=i.id
                                LEFT JOIN paperless_imports p ON p.item_id=i.id
                   WHERE i.published=1 AND i.id IN (""" + slots + ")", item_ids,
            ).fetchall()
        return {row["id"]: {
            "inbox": {"state": "confirmed", "at": row["confirmed_at"]},
            "nextcloud": {"state": row["nextcloud_state"], "at": row["nextcloud_at"]}
                if row["nextcloud_state"] else None,
            "paperless": {"state": row["paperless_state"] or "queued", "at": row["paperless_at"]}
                if row["paperless_state"] or row["paperless_scheduled"] else None,
        } for row in rows}

    def provider_due(self, provider, now):
        if provider == "nextcloud":
            candidates = "SELECT item_id FROM nextcloud_transfers WHERE state = 'verified'"
        elif provider == "paperless":
            candidates = """SELECT p.item_id FROM paperless_imports p WHERE p.state = 'archived'
                            OR (p.state = 'queued' AND NOT EXISTS (
                                SELECT 1 FROM paperless_automatic a WHERE a.item_id = p.item_id
                            ))"""
        else:
            raise ValueError("unknown connector")
        with self._connect() as db:
            row = db.execute(
                f"""SELECT i.*, c.baseline AS check_baseline, c.observed AS check_observed
                    FROM ({candidates}) t JOIN items i ON i.id = t.item_id
                    LEFT JOIN provider_checks c ON c.item_id = i.id AND c.provider = ?
                    WHERE i.published = 1 AND COALESCE(c.next_check, 0) <= ?
                      AND NOT EXISTS(SELECT 1 FROM deletion_requests d WHERE d.item_id=i.id)
                    ORDER BY COALESCE(c.next_check, 0), i.id LIMIT 1""",
                (provider, now),
            ).fetchone()
        if row is None:
            return None
        return self._item(row), json.loads(row["check_baseline"] or "null"), json.loads(row["check_observed"] or "null")

    def record_provider_check(self, item_id, provider, state, now, delay, baseline, observed):
        with self._connect() as db:
            db.execute(
                """INSERT INTO provider_checks (item_id, provider, state, checked_at, next_check, baseline, observed)
                   SELECT ?, ?, ?, ?, ?, ?, ? FROM items WHERE id=? AND published=1
                   AND NOT EXISTS(SELECT 1 FROM deletion_requests d WHERE d.item_id=items.id)
                   ON CONFLICT(item_id, provider) DO UPDATE SET
                     state=excluded.state, checked_at=excluded.checked_at, next_check=excluded.next_check,
                     baseline=COALESCE(excluded.baseline, provider_checks.baseline),
                     observed=COALESCE(excluded.observed, provider_checks.observed)""",
                (item_id, provider, state, now, now + delay,
                 json.dumps(baseline) if baseline is not None else None,
                 json.dumps(observed) if observed is not None else None, item_id),
            )

    def provider_statuses(self, item_ids):
        if not item_ids:
            return {}
        slots = ",".join("?" for _ in item_ids)
        with self._connect() as db:
            rows = db.execute(
                """SELECT i.id, n.reason AS nextcloud_reason, p.reason AS paperless_reason,
                          c.provider, c.state, c.checked_at, c.observed
                   FROM items i LEFT JOIN nextcloud_transfers n ON n.item_id=i.id
                                LEFT JOIN paperless_imports p ON p.item_id=i.id
                                LEFT JOIN provider_checks c ON c.item_id=i.id
                   WHERE i.published=1 AND i.id IN (""" + slots + ")", item_ids,
            ).fetchall()
        statuses = {}
        for row in rows:
            status = statuses.setdefault(row["id"], {
                "reasons": {"nextcloud": row["nextcloud_reason"], "paperless": row["paperless_reason"]},
                "checks": {},
            })
            if row["provider"]:
                observed = json.loads(row["observed"] or "{}")
                public_keys = ("name", "renamed", "changed") if row["provider"] == "nextcloud" else (
                    "title", "tags", "tags_unavailable",
                )
                status["checks"][row["provider"]] = {
                    "state": row["state"],
                    "at": datetime.fromtimestamp(row["checked_at"], timezone.utc).isoformat(),
                    "last_seen": {key: observed[key] for key in public_keys if key in observed},
                }
        return statuses

    def connection_activity(self, name):
        if name not in ("nextcloud", "paperless"):
            raise ValueError("unknown connector")
        with self._connect() as db:
            if name == "nextcloud":
                counts = db.execute(
                    """SELECT COUNT(CASE WHEN state='pending' THEN 1 END) AS pending,
                              COUNT(CASE WHEN state='review' THEN 1 END) AS attention,
                              COUNT(CASE WHEN state='verified' THEN 1 END) AS confirmed
                       FROM nextcloud_transfers""",
                ).fetchone()
            else:
                counts = db.execute(
                    """SELECT COUNT(CASE WHEN pipeline.state IS NULL OR pipeline.state IN ('submitting', 'queued')
                                         THEN 1 END) AS pending,
                              COUNT(CASE WHEN pipeline.state IN ('failed', 'review') THEN 1 END) AS attention,
                              COUNT(CASE WHEN pipeline.state='archived' THEN 1 END) AS confirmed
                       FROM (
                         SELECT state FROM paperless_imports
                         UNION ALL SELECT NULL FROM paperless_automatic a
                         WHERE NOT EXISTS (SELECT 1 FROM paperless_imports p WHERE p.item_id=a.item_id)
                       ) AS pipeline""",
                ).fetchone()
        return dict(counts)

    def get(self, item_id):
        return self._item(self._row(item_id))

    def list(self, query, status, limit, offset):
        filters = ["published = 1", "NOT EXISTS(SELECT 1 FROM deletion_requests d WHERE d.item_id=items.id)"]
        values = []
        if query:
            filters.append("(instr(fold(filename), ?) > 0 OR instr(fold(relative_path), ?) > 0 OR instr(fold(text), ?) > 0)")
            values.extend([query.casefold()] * 3)
        if status:
            filters.append("status = ?")
            values.append(status)
        where = " AND ".join(filters)
        self._reconcile_analyses()
        with self._connect() as db:
            db.create_function("fold", 1, lambda value: (value or "").casefold(), deterministic=True)
            db.execute("BEGIN")
            total = db.execute(f"SELECT count(*) FROM items WHERE {where}", values).fetchone()[0]
            rows = db.execute(
                f"""SELECT * FROM items WHERE {where}
                    ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?""",
                (*values, limit, offset),
            ).fetchall()
        return [self._item(row) for row in rows], total

    def _reconcile_analyses(self, item_id=None):
        with self._analysis_lock:
            if self._closing.is_set() or self._owner is None or item_id in self._analysing:
                return
            query = "SELECT id FROM items WHERE published = 1 AND status = 'processing'"
            params = ()
            if item_id is not None:
                query += " AND id = ?"
                params = (item_id,)
            try:
                with self._connect() as db:
                    unowned = [
                        (row["id"],) for row in db.execute(query, params)
                        if row["id"] not in self._analysing
                    ]
                    if unowned:
                        db.executemany(
                            """UPDATE items SET status = 'failed', reason_codes = '["analysis_failed"]',
                               text = '', truncated = 0 WHERE id = ? AND status = 'processing'""",
                            unowned,
                        )
            except (OSError, sqlite3.Error):
                # A read may still succeed while the catalogue cannot be updated.
                # The next read or explicit retry can try recovery again.
                pass

    def preview(self, item_id):
        row = self._row(item_id)
        if row is None:
            return None
        reasons = json.loads(row["reason_codes"])
        return {
            "kind": "text" if row["text"] else "unavailable",
            "text": row["text"],
            "truncated": bool(row["truncated"]),
            "reason": reasons[0] if reasons else (None if row["text"] else "analysis_pending"),
        }

    def analyse(self, item_id):
        with self.item_operation(item_id) as admitted:
            if not admitted:
                if self.get(item_id) is None:
                    return None
                raise StoreBusy()
            return self._analyse(item_id)

    def _analyse(self, item_id):
        item = self.get(item_id)
        if item is None or item["status"] in {"ready", "needs_review"}:
            return item
        with self._analysis_lock:
            if self._closing.is_set():
                raise StoreBusy()
            if item_id in self._analysing:
                return item
            self._analysing.add(item_id)
        started = False
        try:
            with self._connect() as db:
                # A previous catalogue write may have failed after analysis
                # stopped. Only the in-process owner can keep this state busy.
                started = db.execute(
                    """UPDATE items SET status = 'processing' WHERE id = ? AND published = 1
                       AND status IN ('stored', 'failed', 'processing')""",
                    (item_id,),
                ).rowcount > 0
            if started:
                self._complete_analysis(item_id, self._analyse_item(item))
            return self.get(item_id)
        except Exception:
            if started:
                try:
                    self._complete_analysis(item_id, Analysis("failed", ("analysis_failed",)))
                except (OSError, sqlite3.Error):
                    # Once SQLite is writable again, a retry can reclaim this item.
                    pass
            raise
        finally:
            with self._analysis_lock:
                self._analysing.remove(item_id)
                self._analysis_lock.notify_all()

    def _analyse_item(self, item):
        try:
            path, _ = self.original(item["id"], item["size_bytes"])
            return analyse_original(path, item["filename"])
        except (OSError, OriginalUnavailable):
            return Analysis("failed", ("original_read_failed",))

    def _complete_analysis(self, item_id, result):
        with self._connect() as db:
            db.execute(
                """UPDATE items SET status = ?, reason_codes = ?, text = ?, truncated = ?
                   WHERE id = ? AND status = 'processing'""",
                (result.status, json.dumps(result.reasons), result.text, result.truncated, item_id),
            )
