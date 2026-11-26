"""Local, durable storage for normalized import metadata and choices."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from enum import Enum
import json
import os
from pathlib import Path
import sqlite3
import stat
from uuid import UUID, uuid4

from .import_contract import (
    BinaryContent,
    CatalogCursor,
    CatalogPage,
    CatalogSnapshot,
    ChecksumAlgorithm,
    ImportChoice,
    ImportDecision,
    ImportPlanEntry,
    NativeDocument,
    ReportedChecksum,
    SourceCapabilities,
    SourceConnection,
    SourceItem,
    SourceRevision,
    _MAX_CATALOGS,
    _MAX_ITEMS,
    _MAX_PAGE_SIZE,
    _integer,
    _require_type,
    _sequence,
    plan_import,
)


_DB_NAME = "import-catalog.sqlite3"
_APPLICATION_ID = 0x55494341
_VERSION = 1
_MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
_MAX_CATALOG_BYTES = 32 * 1024 * 1024
_MAX_DECISIONS = _MAX_ITEMS
_SCHEMA = {
    "catalog": """CREATE TABLE catalog (
        provider TEXT NOT NULL,
        connection_id TEXT NOT NULL,
        status TEXT NOT NULL,
        publication TEXT,
        payload BLOB,
        PRIMARY KEY (provider, connection_id)
    )""",
    "choice": """CREATE TABLE choice (
        provider TEXT NOT NULL,
        connection_id TEXT NOT NULL,
        item_id TEXT NOT NULL,
        revision TEXT NOT NULL,
        choice TEXT NOT NULL,
        target TEXT,
        export TEXT,
        stale INTEGER NOT NULL,
        PRIMARY KEY (provider, connection_id, item_id, revision),
        FOREIGN KEY (provider, connection_id) REFERENCES catalog (provider, connection_id)
    )""",
}
_CHOICE_FIELDS = "item_id, revision, choice, target, export, stale"


class CatalogStatus(Enum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    INCOMPLETE = "incomplete"
    ACCESS_DENIED = "access_denied"


@dataclass(frozen=True, slots=True)
class CatalogView:
    status: CatalogStatus
    publication: UUID | None
    capabilities: SourceCapabilities | None
    page: CatalogPage | None


@dataclass(frozen=True, slots=True)
class SavedDecision:
    decision: ImportDecision
    stale: bool


def _identity(info):
    return info.st_dev, info.st_ino


def _check_path(path, *, directory=False, missing=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing:
            return None
        raise
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if not expected(info.st_mode) or reparse or (not directory and info.st_nlink != 1):
        raise ValueError("unsafe import catalog path")
    return _identity(info)


def _directory_identity(path):
    for parent in reversed(path.parents):
        _check_path(parent, directory=True)
    return _check_path(path, directory=True)


def _connection_key(connection):
    _require_type(connection, SourceConnection, "source connection")
    return connection.provider, connection.connection_id


def _source_key(source):
    _require_type(source, SourceRevision, "source revision")
    return (*_connection_key(source.connection), source.item_id, source.revision)


def _pack(snapshot):
    caps = snapshot.capabilities
    rows = []
    for item in snapshot.items:
        content = item.content
        if type(content) is NativeDocument:
            metadata = ["native", content.export_media_types]
        else:
            checksum = content.checksum
            reported = [checksum.algorithm.value, checksum.digest] if checksum is not None else None
            metadata = ["binary", [content.byte_length, reported]]
        rows.append([item.source.item_id, item.source.revision, item.name, item.etag, metadata])
    payload = json.dumps(
        [[caps.download_binary, caps.export_media_types], rows],
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")
    if len(payload) > _MAX_SNAPSHOT_BYTES:
        raise ValueError("import catalog snapshot exceeds metadata limit")
    return payload


def _array(value, size):
    if type(value) is not list or len(value) != size:
        raise ValueError("invalid catalog metadata row")
    return value


def _decode_item(connection, row):
    item_id, revision, name, etag, metadata = _array(row, 5)
    source = SourceRevision(connection, item_id, revision)
    kind, value = _array(metadata, 2)
    if kind == "native":
        return SourceItem(source, name, NativeDocument(value), etag)
    if kind != "binary":
        raise ValueError("invalid catalog item kind")
    length, reported = _array(value, 2)
    checksum = None
    if reported is not None:
        algorithm, digest = _array(reported, 2)
        checksum = ReportedChecksum(ChecksumAlgorithm(algorithm), digest, connection)
    return SourceItem(source, name, BinaryContent(length, checksum), etag)


def _unpack(connection, publication, payload):
    if type(publication) is not str or len(publication) != 32:
        raise ValueError("invalid catalog publication")
    snapshot_id = UUID(hex=publication)
    if snapshot_id.version != 4 or snapshot_id.hex != publication:
        raise ValueError("invalid catalog publication")
    if type(payload) is not bytes or not 1 <= len(payload) <= _MAX_SNAPSHOT_BYTES:
        raise ValueError("invalid catalog payload size")
    try:
        capabilities, rows = _array(json.loads(payload.decode("utf-8")), 2)
    except (ValueError, RecursionError) as error:
        raise ValueError("invalid catalog metadata") from error
    binary, exports = _array(capabilities, 2)
    caps = SourceCapabilities(binary, exports)
    rows = _sequence(rows, _MAX_ITEMS, "catalog items")
    snapshot = CatalogSnapshot(connection, caps, tuple(_decode_item(connection, row) for row in rows))
    object.__setattr__(snapshot, "snapshot_id", snapshot_id)
    return snapshot


def _read_catalog(db, connection):
    row = db.execute(
        "SELECT status, publication, payload FROM catalog WHERE provider=? AND connection_id=?",
        _connection_key(connection),
    ).fetchone()
    if row is None:
        raise ValueError("unknown source connection")
    status, publication, payload = row
    status = CatalogStatus(status)
    if publication is None and payload is None and status is not CatalogStatus.AVAILABLE:
        return status, None
    return status, _unpack(connection, publication, payload)


def _decode_choice(connection, row):
    item_id, revision, choice, target, export, stale = row
    _integer(stale, "saved decision stale flag", 0, 1)
    source = SourceRevision(connection, item_id, revision)
    return SavedDecision(ImportDecision(source, ImportChoice(choice), target, export), bool(stale))


def _read_decisions(db, connection):
    rows = db.execute(
        f"""SELECT {_CHOICE_FIELDS} FROM choice WHERE provider=? AND connection_id=?
        ORDER BY item_id, revision LIMIT ?""",
        (*_connection_key(connection), _MAX_DECISIONS + 1),
    ).fetchall()
    _integer(len(rows), "saved decision count", 0, _MAX_DECISIONS)
    return tuple(_decode_choice(connection, row) for row in rows)


def _available(db, connections):
    scope = dict.fromkeys(connections)
    _integer(len(scope), "catalog connection count", 0, _MAX_CATALOGS)
    snapshots = []
    for connection in scope:
        status, snapshot = _read_catalog(db, connection)
        if status is not CatalogStatus.AVAILABLE:
            raise ValueError("catalog is not available for import planning")
        snapshots.append(snapshot)
    return snapshots


class ImportCatalog:
    """Use an existing private directory controlled exclusively by the trusted caller."""

    def __init__(self, directory: str | os.PathLike[str]):
        directory = Path(directory).absolute()
        if ".." in directory.parts:
            raise ValueError("unsafe import catalog directory")
        self._directory_id = _directory_identity(directory)
        self._path = directory / _DB_NAME
        identity = self._paths()
        created = False
        if identity is None:
            try:
                fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                identity = self._paths()
            else:
                try:
                    identity = _identity(os.fstat(fd))
                finally:
                    os.close(fd)
                created = True
        self._database_id = identity
        with self._transaction(write=created, create=created):
            pass

    def _paths(self):
        if _directory_identity(self._path.parent) != self._directory_id:
            raise ValueError("import catalog directory changed")
        identity = _check_path(self._path, missing=True)
        for suffix in ("-journal", "-wal", "-shm"):
            if _check_path(self._path.with_name(_DB_NAME + suffix), missing=True) is not None:
                raise ValueError("unexpected import catalog sidecar")
        return identity

    def _validate_header(self):
        with self._path.open("rb") as reader:
            header = reader.read(100)
            if _identity(os.fstat(reader.fileno())) != self._database_id:
                raise ValueError("import catalog file changed")
        if (
            len(header) != 100
            or header[:16] != b"SQLite format 3\x00"
            or header[18:20] != b"\x01\x01"
            or int.from_bytes(header[60:64], "big") != _VERSION
            or int.from_bytes(header[68:72], "big") != _APPLICATION_ID
        ):
            raise ValueError("unsupported import catalog database")

    @contextmanager
    def _transaction(self, *, write=False, create=False):
        identity = self._paths()
        if identity is None or identity != self._database_id:
            raise ValueError("import catalog file changed")
        if not create:
            self._validate_header()
        with closing(sqlite3.connect(self._path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_SNAPSHOT_BYTES + 65536)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if create:
                for statement in _SCHEMA.values():
                    db.execute(statement)
                db.execute(f"PRAGMA application_id={_APPLICATION_ID}")
                db.execute(f"PRAGMA user_version={_VERSION}")
            if (
                db.execute("PRAGMA application_id").fetchone() != (_APPLICATION_ID,)
                or db.execute("PRAGMA user_version").fetchone() != (_VERSION,)
                or dict(db.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL")) != _SCHEMA
            ):
                raise ValueError("unsupported import catalog schema")
            yield db

    @staticmethod
    def _reserve(db, key):
        db.execute(
            "INSERT INTO catalog VALUES (?, ?, ?, NULL, NULL) ON CONFLICT DO NOTHING",
            (*key, CatalogStatus.UNAVAILABLE.value),
        )
        count, = db.execute("SELECT COUNT(*) FROM catalog").fetchone()
        _integer(count, "catalog connection count", 0, _MAX_CATALOGS)

    def publish(self, snapshot: CatalogSnapshot) -> UUID:
        """Replace the last publication with a caller-supplied complete snapshot."""
        _require_type(snapshot, CatalogSnapshot, "catalog snapshot")
        key = _connection_key(snapshot.connection)
        payload = _pack(snapshot)
        current = {item.source for item in snapshot.items}
        publication = uuid4()
        with self._transaction(write=True) as db:
            self._reserve(db, key)
            db.execute(
                "UPDATE catalog SET status=?, publication=?, payload=? WHERE provider=? AND connection_id=?",
                (CatalogStatus.AVAILABLE.value, publication.hex, payload, *key),
            )
            size, = db.execute("SELECT COALESCE(SUM(length(payload)), 0) FROM catalog").fetchone()
            _integer(size, "catalog metadata bytes", 0, _MAX_CATALOG_BYTES)
            db.executemany(
                """UPDATE choice SET stale=1
                WHERE provider=? AND connection_id=? AND item_id=? AND revision=?""",
                (_source_key(saved.decision.source) for saved in _read_decisions(db, snapshot.connection)
                 if not saved.stale and saved.decision.source not in current),
            )
        return publication

    def record_unavailable(self, connection: SourceConnection, status: CatalogStatus) -> None:
        """Record a failed refresh while retaining the last successful publication."""
        _require_type(status, CatalogStatus, "catalog status")
        if status is CatalogStatus.AVAILABLE:
            raise ValueError("availability requires a complete publication")
        key = _connection_key(connection)
        with self._transaction(write=True) as db:
            self._reserve(db, key)
            db.execute("UPDATE catalog SET status=? WHERE provider=? AND connection_id=?", (status.value, *key))

    def browse(
        self, connection: SourceConnection, cursor: CatalogCursor | None = None, *, page_size: int = 50
    ) -> CatalogView:
        _integer(page_size, "page size", 1, _MAX_PAGE_SIZE)
        status, snapshot = self.snapshot(connection)
        if snapshot is None:
            if cursor is not None:
                raise ValueError("cursor has no catalog publication")
            return CatalogView(status, None, None, None)
        return CatalogView(
            status, snapshot.snapshot_id, snapshot.capabilities, snapshot.page(cursor, page_size=page_size)
        )

    def connections(self) -> tuple[SourceConnection, ...]:
        """List the bounded set of connections already recorded in the catalog."""
        with self._transaction() as db:
            rows = db.execute(
                "SELECT provider, connection_id FROM catalog ORDER BY provider, connection_id LIMIT ?",
                (_MAX_CATALOGS + 1,),
            ).fetchall()
            _integer(len(rows), "catalog connection count", 0, _MAX_CATALOGS)
            return tuple(SourceConnection(*row) for row in rows)

    def snapshot(self, connection: SourceConnection) -> tuple[CatalogStatus, CatalogSnapshot | None]:
        """Read the status and the last complete publication as one view."""
        with self._transaction() as db:
            return _read_catalog(db, connection)

    def decisions(self, connection: SourceConnection) -> tuple[SavedDecision, ...]:
        with self._transaction() as db:
            _read_catalog(db, connection)
            return _read_decisions(db, connection)

    def save_decisions(
        self, decisions: tuple[ImportDecision, ...] | list[ImportDecision], *,
        clear_sources: tuple[SourceRevision, ...] | list[SourceRevision] = (),
    ) -> None:
        """Validate, clear, and save an exact-revision batch in one transaction."""
        decisions = _sequence(decisions, _MAX_ITEMS, "import decisions")
        for decision in decisions:
            _require_type(decision, ImportDecision, "import decision")
        clear_sources = _sequence(clear_sources, _MAX_ITEMS - len(decisions), "clear revisions")
        clear_keys = tuple(_source_key(source) for source in clear_sources)
        # A skip has no content capability requirements. Planning with a skip
        # for each clear validates membership and catches duplicate mutations.
        batch = decisions + tuple(ImportDecision(source, ImportChoice.SKIP) for source in clear_sources)
        with self._transaction(write=True) as db:
            plan_import(_available(db, (decision.source.connection for decision in batch)), batch)
            db.executemany(
                "DELETE FROM choice WHERE provider=? AND connection_id=? AND item_id=? AND revision=?", clear_keys,
            )
            db.executemany(
                """INSERT INTO choice VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(provider, connection_id, item_id, revision) DO UPDATE SET
                choice=excluded.choice, target=excluded.target, export=excluded.export, stale=0""",
                ((*_source_key(decision.source), decision.choice.value, decision.target_path,
                  decision.export_media_type) for decision in decisions),
            )
            count, = db.execute("SELECT COUNT(*) FROM choice").fetchone()
            _integer(count, "saved decision count", 0, _MAX_DECISIONS)

    def selection_manifest(
        self, sources: tuple[SourceRevision, ...] | list[SourceRevision]
    ) -> tuple[ImportPlanEntry, ...]:
        """Plan an explicit selection of saved, current choices using metadata only."""
        sources = _sequence(sources, _MAX_ITEMS, "selected revisions")
        keys = tuple(_source_key(source) for source in sources)
        with self._transaction() as db:
            snapshots = _available(db, (source.connection for source in sources))
            decisions = []
            for source, key in zip(sources, keys):
                row = db.execute(
                    f"""SELECT {_CHOICE_FIELDS} FROM choice
                    WHERE provider=? AND connection_id=? AND item_id=? AND revision=?""", key,
                ).fetchone()
                if row is None:
                    raise ValueError("selected revision has no saved decision")
                saved = _decode_choice(source.connection, row)
                if saved.stale:
                    raise ValueError("selected decision is stale")
                decisions.append(saved.decision)
            return plan_import(snapshots, decisions)
