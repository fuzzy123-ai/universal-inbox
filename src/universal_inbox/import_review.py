"""Owner-only import review for local folders, filesystem sources, and Nextcloud."""

from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
from struct import pack
from threading import BoundedSemaphore, Lock, RLock
from unicodedata import normalize
from uuid import uuid4
import zlib

from anyio.from_thread import run as run_async
from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.responses import Response

from .import_catalog import CatalogStatus, ImportCatalog
from .import_contract import (
    BinaryContent, CatalogSnapshot, ImportChoice, ImportDecision, NativeDocument,
    SourceCapabilities, SourceConnection, SourceItem, SourceRevision, _target_path,
)
from .import_filesystem import EXCLUSIONS, FILESYSTEM, FilesystemProblem, Folder, can_preview as can_preview_file
from .import_nextcloud import NEXTCLOUD, NextcloudImport, NextcloudProblem, can_preview
from .store import _private_directory


MAX_FILES = 1500
PAGED_KINDS = (NEXTCLOUD, FILESYSTEM)
PAGE_SIZE = 200
MAX_PAGES = 50
MAX_LOGIN_JSON_BYTES = 4096
NEXTCLOUD_STATUS = {
    "import_nextcloud_access_denied": CatalogStatus.ACCESS_DENIED,
    "import_nextcloud_incomplete": CatalogStatus.INCOMPLETE,
}
NEXTCLOUD_ERRORS = {
    CatalogStatus.ACCESS_DENIED: ("import_nextcloud_access_denied", 403),
    CatalogStatus.INCOMPLETE: ("import_nextcloud_incomplete", 502),
    CatalogStatus.UNAVAILABLE: ("import_nextcloud_unavailable", 502),
}
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_SAFE_INTEGER = (1 << 53) - 1
LOCAL = "local_folder"
FILES = SourceConnection("review-test-files", "26c7605338684b6eb182a170305c4bff")
DOCUMENTS = SourceConnection("review-test-documents", "75c1ce1928064a55a059ad8823cef542")
TEST_LABELS = {FILES: "Testdateien", DOCUMENTS: "Testdokumente"}
BINARY = SourceCapabilities(download_binary=True)
EMPTY = SourceCapabilities()
SOURCE_ID = re.compile(r"[0-9a-f]{32}")
FINGERPRINT = re.compile(r"[0-9a-f]{64}")


class ReviewProblem(Exception):
    def __init__(self, code="invalid_request", status=400):
        self.code = code
        self.status = status


def _fields(value, required, optional=()):
    if type(value) is not dict or not set(required) <= value.keys() <= set(required) | set(optional):
        raise ReviewProblem()


def _matches(value, pattern):
    return type(value) is str and pattern.fullmatch(value) is not None


def _number(value):
    if type(value) is not int or not 0 <= value <= MAX_SAFE_INTEGER:
        raise ReviewProblem()
    return value


def _path(value):
    try:
        _target_path(value)
    except ValueError:
        raise ReviewProblem() from None
    return value


def _rows(value):
    if type(value) is not list or not 1 <= len(value) <= MAX_FILES:
        raise ReviewProblem()
    return value


def _page_index(value):
    if type(value) is str and re.fullmatch(r"0|[1-9][0-9]?", value):
        value = int(value)
    if type(value) is not int or not 0 <= value < MAX_PAGES:
        raise ReviewProblem()
    return value


def _slice_page(items, index):
    total = len(items)
    count = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    if index >= count:
        raise ReviewProblem("import_conflict", 409)
    start = index * PAGE_SIZE
    return items[start:start + PAGE_SIZE], {"index": index, "count": count, "total": total, "size": PAGE_SIZE}


def _project_page(state, index):
    if state["source"]["kind"] not in PAGED_KINDS:
        if index is not None:
            raise ReviewProblem()
        return state
    items, page = _slice_page(state["items"], 0 if index is None else _page_index(index))
    return {**state, "items": items, "page": page}


class _RemotePreviewResponse(Response):
    def __init__(self, data, slot):
        super().__init__(data, media_type="application/octet-stream", headers={"Content-Disposition": "attachment"})
        self._slot = slot

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._slot.release()


def _digest(value):
    return sha256(value.encode("utf-8")).hexdigest()


def _target_key(path):
    return normalize("NFC", normalize("NFC", path).casefold())


def _demo_pdf():
    drawing = (b"0.08 0.16 0.24 rg 0 330 540 230 re f\n"
               b"1 1 1 rg BT /F1 28 Tf 42 435 Td (Universal Inbox) Tj ET\n"
               b"0.62 0.81 1 rg BT /F1 15 Tf 42 396 Td (Lokale Importsichtung) Tj ET\n"
               b"0.1 0.16 0.22 rg BT /F1 18 Tf 42 275 Td (Synthetisches Testdokument) Tj\n"
               b"/F1 12 Tf 0 -38 Td (Quelle: Testdokumente / Belege) Tj\n"
               b"0 -22 Td (Dieses Dokument dient ausschliesslich als Vorschau.) Tj ET\n")
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 540 560] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(drawing) + drawing + b"endstream",
    )
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, data in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(b"%d 0 obj\n%s\nendobj\n" % (number, data))
    end = len(pdf)
    pdf.extend(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    pdf.extend(b"".join(b"%010d 00000 n \n" % offset for offset in offsets))
    pdf.extend(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, end))
    return bytes(pdf)


def _demo_png():
    width, height = 320, 180
    canvas = bytearray(b"\x13\x23\x35" * width * height)
    bars = (54, 92, 77, 119, 103, 128)
    for index, bar in enumerate(bars):
        x = 40 + index * 42
        color = b"\x7c\xbf\xfa" if index % 2 == 0 else b"\x4a\x90\xd2"
        for y in range(150 - bar, 150):
            offset = (y * width + x) * 3
            canvas[offset:offset + 24 * 3] = color * 24
    scanlines = b"".join(b"\x00" + canvas[offset:offset + width * 3]
                         for offset in range(0, len(canvas), width * 3))

    def chunk(kind, data):
        payload = kind + data
        return pack(">I", len(data)) + payload + pack(">I", zlib.crc32(payload))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", pack(">2I5B", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(scanlines)) + chunk(b"IEND", b""))


def _demo_sources():
    return {
        FILES: (
            ("Projekt/Bilder/Monatsuebersicht.png", "image/png", _demo_png()),
            ("Projekt/Notizen/Lesen.txt", "text/plain",
             "Synthetische Projektnotiz\n\nMusterdatei für die lokale Importsichtung.\n".encode("utf-8")),
            ("Projekt/Notizen/Checkliste.txt", "text/plain",
             b"Sichtung\n1. Vorschau ansehen\n2. Auswahl festhalten\n"),
        ),
        DOCUMENTS: (
            ("Belege/Musterbeleg.pdf", "application/pdf", _demo_pdf()),
            ("Belege/Vermerk.txt", "text/plain", b"Synthetischer Vermerk zum Musterbeleg.\n"),
            ("Mitschriften/Besprechungsnotiz", None, None),
        ),
    }


class ImportReview:
    def __init__(self, directory, *, demo=False, nextcloud_host=None, nextcloud_transport=None, filesystem=None):
        directory = Path(directory)
        _private_directory(directory)
        self.demo = demo
        self._catalog = ImportCatalog(directory)
        self._lock = RLock()
        self._previews = {}
        self._nextcloud = NextcloudImport(nextcloud_host, transport=nextcloud_transport) if nextcloud_host is not None else None
        self._dav_slot = Lock()
        self._preview_slot = BoundedSemaphore(1)
        self._remote_paths = {}
        self._remote_publications = {}
        self._navigation = None
        self._folder_paths = {}
        self._filesystem = filesystem
        self._filesystem_slot = Lock()
        self._filesystem_nav = None
        self._filesystem_handles = {}
        self._filesystem_scopes = {}
        if self._nextcloud is not None:
            self._invalidate_all_remote()
        if self.demo:
            existing = self._catalog.connections()
            for connection, fixtures in _demo_sources().items():
                items = []
                for path, media_type, data in fixtures:
                    item_id = _digest(path)
                    revision = sha256(data).hexdigest() if data is not None else _digest("native:" + path)
                    source = SourceRevision(connection, item_id, revision)
                    content = BinaryContent(len(data)) if data is not None else NativeDocument()
                    if data is not None:
                        self._previews[source] = (media_type, data)
                    items.append(SourceItem(source, path, content))
                if connection not in existing:
                    self._catalog.publish(CatalogSnapshot(connection, BINARY, items))

    def _connections(self):
        return {connection.connection_id: connection for connection in self._catalog.connections()
                if (connection.provider == LOCAL and SOURCE_ID.fullmatch(connection.connection_id))
                or (self.demo and connection in TEST_LABELS)
                or connection in self._filesystem_scopes
                or (connection.provider == NEXTCLOUD and self._nextcloud is not None
                    and (not self._nextcloud.connected or connection in self._remote_paths))}

    def _invalidate_all_remote(self):
        for connection in self._catalog.connections():
            if connection.provider == NEXTCLOUD:
                self._catalog.record_unavailable(connection, CatalogStatus.UNAVAILABLE)

    def _forget_nextcloud(self):
        self._nextcloud.close()
        self._remote_paths.clear()
        self._remote_publications.clear()
        self._navigation = None
        self._folder_paths.clear()

    def close(self):
        if self._nextcloud is not None:
            with self._dav_slot, self._lock:
                self._forget_nextcloud()
                self._invalidate_all_remote()

    @contextmanager
    def _dav(self, *, require_session=True):
        if self._nextcloud is None:
            raise ReviewProblem("not_found", 404)
        if not self._dav_slot.acquire(blocking=False):
            raise ReviewProblem("import_nextcloud_busy", 409)
        try:
            if require_session and not self._nextcloud.connected:
                raise ReviewProblem("import_nextcloud_disconnected", 409)
            yield self._nextcloud
        except NextcloudProblem as problem:
            if problem.code == "import_nextcloud_disconnected":
                with self._lock:
                    self._forget_nextcloud()
                    self._invalidate_all_remote()
            raise
        finally:
            self._dav_slot.release()

    def nextcloud_connect(self, data):
        _fields(data, ("username", "app_password"))
        with self._dav(require_session=False) as provider:
            with self._lock:
                self._forget_nextcloud()
                self._invalidate_all_remote()
            run_async(provider.connect, data["username"], data["app_password"])
            return {"connected": True}

    def nextcloud_disconnect(self, data):
        _fields(data, ())
        with self._dav(require_session=False), self._lock:
            self._forget_nextcloud()
            self._invalidate_all_remote()
            return {"connected": False}

    def _folder(self, folder_id):
        if folder_id is None:
            return ()
        if not _matches(folder_id, SOURCE_ID):
            raise ReviewProblem()
        if folder_id not in self._folder_paths:
            raise ReviewProblem("not_found", 404)
        return self._folder_paths[folder_id]

    def _set_navigation(self, path, listing):
        ancestors = [path[:index] for index in range(len(path) + 1)]
        prior = {parts: folder_id for folder_id, parts in self._folder_paths.items()}
        entries = {
            parts: {"id": prior.get(parts) or uuid4().hex, "name": parts[-1] if parts else "Nextcloud"}
            for parts in (*ancestors, *listing.folders)
        }
        self._folder_paths = {entry["id"]: parts for parts, entry in entries.items()}
        self._navigation = (path, listing, entries[path], [entries[parts] for parts in ancestors],
                            [entries[parts] for parts in listing.folders])

    def _invalidate_remote(self, connection, status):
        self._remote_publications.pop(connection, None)
        if self._navigation is not None:
            listing = self._navigation[1]
            if listing.snapshot is not None and listing.snapshot.connection == connection:
                # An explicit reopen must fetch metadata before this scope can be published again.
                self._navigation = None
        self._catalog.record_unavailable(connection, status)

    def _invalidate_descendants(self, path, listing):
        depth = len(path)
        visible_children = set(listing.folders)
        for connection, reviewed_path in self._remote_paths.items():
            if (connection not in self._remote_publications or len(reviewed_path) <= depth
                    or reviewed_path[:depth] != path):
                continue
            if listing.status is CatalogStatus.AVAILABLE and reviewed_path[:depth + 1] in visible_children:
                continue
            self._invalidate_remote(connection, CatalogStatus.UNAVAILABLE)

    def nextcloud_folder(self, folder_id=None, page=None):
        index = 0 if page is None else _page_index(page)
        with self._dav() as provider:
            path = self._folder(folder_id)
            if page is None:
                listing = run_async(provider.list_folder, path)
                connection = provider.connection(path)
                with self._lock:
                    if connection in self._catalog.connections():
                        self._remote_paths[connection] = path
                        _, previous = self._catalog.snapshot(connection)
                        if listing.status is not CatalogStatus.AVAILABLE:
                            self._invalidate_remote(connection, listing.status)
                        elif previous is not None and previous.items != listing.snapshot.items:
                            self._invalidate_remote(connection, CatalogStatus.UNAVAILABLE)
                    self._invalidate_descendants(path, listing)
                    self._set_navigation(path, listing)
            if self._navigation is None or self._navigation[0] != path:
                raise ReviewProblem("import_conflict", 409)
            _, listing, current, breadcrumbs, children = self._navigation
            folders, paging = _slice_page(children, index)
            return {"folder": current, "breadcrumbs": breadcrumbs, "folders": folders,
                    "status": listing.status.value, "file_count": listing.file_count, "page": paging}

    def nextcloud_review(self, data):
        _fields(data, ("folder",))
        if not _matches(data["folder"], SOURCE_ID):
            raise ReviewProblem()
        with self._dav(), self._lock:
            path = self._folder(data["folder"])
            if self._navigation is None or self._navigation[0] != path:
                raise ReviewProblem("import_conflict", 409)
            _, listing, _, _, _ = self._navigation
            if listing.snapshot is None:
                raise ReviewProblem(*NEXTCLOUD_ERRORS[listing.status])
            connection = listing.snapshot.connection
            try:
                publication = self._catalog.publish(listing.snapshot)
            except ValueError:
                raise ReviewProblem("import_nextcloud_limit", 422) from None
            self._remote_publications[connection] = publication
            self._remote_paths[connection] = path
            return _project_page(self._state(connection), None)

    @contextmanager
    def _filesystem_action(self):
        if self._filesystem is None:
            raise ReviewProblem("not_found", 404)
        if not self._filesystem_slot.acquire(blocking=False):
            raise ReviewProblem("import_filesystem_busy", 409)
        try:
            yield
        finally:
            self._filesystem_slot.release()

    def _filesystem_folder_ref(self, folder_id):
        if folder_id is None:
            return self._filesystem.root_folder
        if not _matches(folder_id, SOURCE_ID):
            raise ReviewProblem()
        folder = self._filesystem_handles.get(folder_id)
        if folder is None:
            raise ReviewProblem("not_found", 404)
        return folder

    def _set_filesystem_navigation(self, folder, listing):
        ancestors = [Folder(folder.parts[:i], folder.identities[:i]) for i in range(len(folder.parts) + 1)]
        old = {scope: folder_id for folder_id, scope in self._filesystem_handles.items()}
        entries = {
            scope: {"id": old.get(scope) or uuid4().hex,
                    "name": scope.parts[-1] if scope.parts else self._filesystem.label}
            for scope in (*ancestors, *listing.folders)
        }
        self._filesystem_handles = {entry["id"]: scope for scope, entry in entries.items()}
        self._filesystem_nav = (folder, listing, entries[folder], [entries[scope] for scope in ancestors],
                                [entries[scope] for scope in listing.folders])

    def _invalidate_filesystem_failure(self, failure):
        prefix = failure.scope
        for connection, folder in self._filesystem_scopes.items():
            if folder.parts[:len(prefix)] == prefix:
                self._catalog.record_unavailable(connection, failure.catalog_status)
        if self._filesystem_nav is not None and self._filesystem_nav[0].parts[:len(prefix)] == prefix:
            self._filesystem_nav = None

    def _observe_filesystem(self, folder, listing):
        partial = listing.unreadable and listing.directory_facts is not None
        if listing.failure is not None and not partial:
            self._invalidate_filesystem_failure(listing.failure)
            return
        depth = len(folder.parts)
        children = {child.parts: child.identities for child in listing.folders}
        for connection, reviewed in self._filesystem_scopes.items():
            if reviewed.parts == folder.parts:
                if partial:
                    self._catalog.record_unavailable(connection, CatalogStatus.INCOMPLETE)
                    continue
                status, previous = self._catalog.snapshot(connection)
                if status is CatalogStatus.AVAILABLE and (
                    reviewed != folder or previous is None or previous.items != listing.snapshot.items
                ):
                    self._catalog.record_unavailable(connection, CatalogStatus.UNAVAILABLE)
            elif reviewed.parts[:depth] == folder.parts and (
                children.get(reviewed.parts[:depth + 1]) != reviewed.identities[:depth + 1]
            ):
                self._catalog.record_unavailable(connection, CatalogStatus.UNAVAILABLE)

    def filesystem_folder(self, folder_id=None, page=None):
        index = 0 if page is None else _page_index(page)
        with self._filesystem_action():
            folder = self._filesystem_folder_ref(folder_id)
            if page is None:
                listing = self._filesystem.list_folder(folder)
                with self._lock:
                    self._observe_filesystem(folder, listing)
                    self._set_filesystem_navigation(folder, listing)
            if self._filesystem_nav is None or self._filesystem_nav[0] != folder:
                raise ReviewProblem("import_conflict", 409)
            _, listing, current, breadcrumbs, children = self._filesystem_nav
            folders, paging = _slice_page(children, index)
            result = {"folder": current, "breadcrumbs": breadcrumbs, "folders": folders,
                      "status": listing.status.value, "page": paging,
                      "file_count": len(listing.snapshot.items) if listing.snapshot else 0,
                      "excluded": dict(zip(EXCLUSIONS, listing.excluded))}
            if listing.failure is not None:
                result["error_code"] = listing.failure.code
            if listing.unreadable:
                result["unreadable"] = listing.unreadable
            return result

    def filesystem_review(self, data):
        _fields(data, ("folder",))
        if not _matches(data["folder"], SOURCE_ID):
            raise ReviewProblem()
        with self._filesystem_action():
            folder = self._filesystem_folder_ref(data["folder"])
            if self._filesystem_nav is None or self._filesystem_nav[0] != folder:
                raise ReviewProblem("import_conflict", 409)
            listing = self._filesystem_nav[1]
            if listing.failure is not None:
                raise listing.failure
            try:
                self._filesystem.validate_listing(folder, listing)
            except FilesystemProblem as failure:
                with self._lock:
                    self._invalidate_filesystem_failure(failure)
                raise
            with self._lock:
                try:
                    self._catalog.publish(listing.snapshot)
                except ValueError:
                    raise ReviewProblem("import_filesystem_limit", 422) from None
                connection = listing.snapshot.connection
                self._filesystem_scopes[connection] = folder
                return _project_page(self._state(connection), None)

    def _find(self, source_id):
        if not _matches(source_id, SOURCE_ID):
            raise ReviewProblem()
        connection = self._connections().get(source_id)
        if connection is None:
            raise ReviewProblem("not_found", 404)
        return connection

    def _read(self, connection):
        status, snapshot = self._catalog.snapshot(connection)
        items = snapshot.items if snapshot is not None else ()
        local = connection.provider == LOCAL
        remote = connection.provider == NEXTCLOUD
        filesystem = connection.provider == FILESYSTEM
        if len(items) > MAX_FILES and connection.provider not in PAGED_KINDS:
            raise ReviewProblem("storage_unavailable", 503)
        if local:
            label = items[0].name.partition("/")[0] if items else "Ordnerimport"
        elif remote:
            current = self._remote_publications.get(connection)
            if status is CatalogStatus.AVAILABLE and (
                not self._nextcloud.connected or snapshot is None or snapshot.snapshot_id != current
            ):
                status = CatalogStatus.UNAVAILABLE
            if connection in self._remote_paths:
                folder = "/".join(self._remote_paths[connection])
            else:
                folder = items[0].name.rpartition("/")[0] if items else ""
            label = "Nextcloud / " + folder if folder else "Nextcloud"
        elif filesystem:
            folder = self._filesystem_scopes[connection]
            label = " / ".join((self._filesystem.label, *folder.parts))
        else:
            label = TEST_LABELS[connection]
        source = {
            "id": connection.connection_id, "label": label,
            "kind": "test" if connection in TEST_LABELS else connection.provider,
            "status": status.value, "publication": snapshot.snapshot_id.hex if snapshot is not None else None,
            "count": len(items),
        }
        return source, items, snapshot.capabilities if snapshot is not None else EMPTY

    def local_sources(self):
        with self._lock:
            return {"sources": [self._read(connection)[0] for connection in self._connections().values()
                                if connection.provider == LOCAL]}

    def sources(self):
        with self._lock:
            result = {"sources": [self._read(connection)[0] for connection in self._connections().values()]}
            if self._nextcloud is not None:
                result["nextcloud"] = {"configured": True, "connected": self._nextcloud.connected,
                                       "origin": self._nextcloud.origin}
            if self._filesystem is not None:
                result["filesystem"] = {"configured": True, "label": self._filesystem.label}
            return result

    def catalog(self, source_id, page=None):
        with self._lock:
            return _project_page(self._state(self._find(source_id)), page)

    def _state(self, connection):
        source, items, capabilities = self._read(connection)
        saved = self._catalog.decisions(connection)
        current = {row.decision.source: row.decision for row in saved if not row.stale}
        targets = Counter(_target_key(decision.target_path) for decision in current.values()
                          if decision.choice is ImportChoice.TAKE)
        available = source["status"] == CatalogStatus.AVAILABLE.value
        local = source["kind"] == LOCAL
        rows = []
        for item in items:
            decision = current.get(item.source)
            target = decision.target_path if decision else None
            native = type(item.content) is NativeDocument
            if native or not available:
                preview = "unavailable"
            elif local:
                preview = "local"
            elif source["kind"] == NEXTCLOUD:
                preview = "server" if can_preview(item) else "unavailable"
            elif source["kind"] == FILESYSTEM:
                preview = "server" if can_preview_file(item) else "unavailable"
            else:
                preview = "server" if item.source in self._previews else "unavailable"
            path = item.name.partition("/")[2] if local else item.name
            conflict = "native_unavailable" if native else None
            if target is not None and targets[_target_key(target)] > 1:
                conflict = "target_collision"
            rows.append({
                "id": item.source.item_id, "revision": item.source.revision, "path": path,
                "name": path.rsplit("/", 1)[-1], "size_bytes": None if native else item.content.byte_length,
                "preview": preview, "choice": decision.choice.value if decision else None,
                "target_path": target, "conflict": conflict,
            })
        counts = Counter(row["choice"] for row in rows)
        known_sizes = [row for row in rows if row["size_bytes"] is not None]
        fingerprint = [source["publication"], source["status"], [
            [row.decision.source.item_id, row.decision.source.revision, row.decision.choice.value,
             row.decision.target_path, row.decision.export_media_type, row.stale] for row in saved
        ]]
        return {
            "source": source, "publication": source["publication"],
            "selection_etag": _digest(json.dumps(fingerprint, separators=(",", ":"))),
            "items": rows,
            "summary": {
                "files": len(rows), "total_bytes": sum(row["size_bytes"] for row in known_sizes),
                "selected": counts["take"],
                "selected_bytes": sum(row["size_bytes"] for row in known_sizes if row["choice"] == "take"),
                "undecided": counts[None], "later": counts["later"], "skipped": counts["skip"],
                "conflicts": sum(row["conflict"] is not None for row in rows),
            },
            "stale_decisions": [{"id": row.decision.source.item_id, "revision": row.decision.source.revision,
                                 "choice": row.decision.choice.value} for row in saved if row.stale],
            "capabilities": {"download_binary": capabilities.download_binary,
                             "export_media_types": list(capabilities.export_media_types)},
        }

    def stage_folder(self, data):
        _fields(data, ("name", "files"), ("source",))
        label = _path("Ordnerimport" if data["name"] == "" else data["name"])
        if "/" in label:
            raise ReviewProblem()
        files = _rows(data["files"])
        seen = set()
        metadata = []
        total = 0
        for row in files:
            _fields(row, ("path", "size_bytes", "last_modified"))
            path = _path(row["path"])
            stored_path = _path(label + "/" + path)
            size = _number(row["size_bytes"])
            modified = _number(row["last_modified"])
            total += size
            if path in seen or total > MAX_SAFE_INTEGER:
                raise ReviewProblem()
            seen.add(path)
            metadata.append((_digest(path), _digest(f"{size}:{modified}"), stored_path, size))

        with self._lock:
            if "source" in data:
                connection = self._find(data["source"])
                if connection.provider != LOCAL:
                    raise ReviewProblem()
                previous, _, _ = self._read(connection)
                if previous["publication"] is not None and previous["label"] != label:
                    raise ReviewProblem("import_conflict", 409)
            else:
                connection = SourceConnection(LOCAL, uuid4().hex)
            items = [SourceItem(SourceRevision(connection, item_id, revision), path, BinaryContent(size))
                     for item_id, revision, path, size in metadata]
            try:
                self._catalog.publish(CatalogSnapshot(connection, BINARY, items))
            except ValueError:
                raise ReviewProblem("storage_unavailable", 503) from None
            return self._state(connection)

    def save_decisions(self, data):
        _fields(data, ("source", "publication", "selection_etag", "decisions"), ("page",))
        page = _page_index(data["page"]) if "page" in data else None
        if not _matches(data["publication"], SOURCE_ID) or not _matches(data["selection_etag"], FINGERPRINT):
            raise ReviewProblem()
        changes = _rows(data["decisions"])
        with self._lock:
            connection = self._find(data["source"])
            state = self._state(connection)
            _project_page(state, page)
            if (state["source"]["status"] != CatalogStatus.AVAILABLE.value
                    or state["publication"] != data["publication"]
                    or state["selection_etag"] != data["selection_etag"]):
                raise ReviewProblem("import_conflict", 409)
            rows = {item["id"]: item for item in state["items"]}
            seen = set()
            updates, clears = [], []
            for change in changes:
                _fields(change, ("id", "revision", "choice"), ("target_path",))
                item_id, revision, choice = change["id"], change["revision"], change["choice"]
                if not _matches(item_id, FINGERPRINT) or not _matches(revision, FINGERPRINT) or item_id in seen:
                    raise ReviewProblem()
                if choice is not None and (type(choice) is not str or choice not in ("take", "skip", "later")):
                    raise ReviewProblem()
                if choice != "take" and "target_path" in change:
                    raise ReviewProblem()
                seen.add(item_id)
                item = rows.get(item_id)
                if item is None or item["revision"] != revision:
                    raise ReviewProblem("import_conflict", 409)
                source = SourceRevision(connection, item_id, revision)
                if choice is None:
                    clears.append(source)
                else:
                    target = None
                    if choice == "take":
                        if item["conflict"] == "native_unavailable" or not state["capabilities"]["download_binary"]:
                            raise ReviewProblem("import_take_unavailable", 422)
                        target = _path(change.get("target_path", item["path"]))
                    updates.append(ImportDecision(source, ImportChoice(choice), target))
            try:
                self._catalog.save_decisions(updates, clear_sources=clears)
            except ValueError:
                raise ReviewProblem("storage_unavailable", 503) from None
            return _project_page(self._state(connection), page)

    def preview(self, source_id, item_id, publication):
        if not _matches(item_id, FINGERPRINT) or not _matches(publication, SOURCE_ID):
            raise ReviewProblem()
        with self._lock:
            connection = self._find(source_id)
            source, items, _ = self._read(connection)
            if source["status"] != CatalogStatus.AVAILABLE.value or source["publication"] != publication:
                raise ReviewProblem("import_conflict", 409)
            if source["kind"] == "test":
                for item in items:
                    if item.source.item_id == item_id and item.source in self._previews:
                        media_type, data = self._previews[item.source]
                        return Response(data, media_type=media_type)
            if connection.provider not in PAGED_KINDS:
                raise ReviewProblem("not_found", 404)
        if connection.provider == FILESYSTEM:
            return self._filesystem_preview(connection, item_id, publication)
        if not self._preview_slot.acquire(blocking=False):
            raise ReviewProblem("import_nextcloud_busy", 409)
        try:
            with self._dav() as provider:
                with self._lock:
                    current, items, _ = self._read(self._find(source_id))
                    if current["publication"] != publication or current["status"] != CatalogStatus.AVAILABLE.value:
                        raise ReviewProblem("import_conflict", 409)
                    item = next((item for item in items if item.source.item_id == item_id), None)
                    if item is None or not can_preview(item):
                        raise ReviewProblem("not_found", 404)
                try:
                    data = run_async(provider.preview, item)
                except NextcloudProblem as problem:
                    if problem.code != "import_nextcloud_disconnected":
                        with self._lock:
                            self._invalidate_remote(connection, NEXTCLOUD_STATUS.get(problem.code, CatalogStatus.UNAVAILABLE))
                    raise
                return _RemotePreviewResponse(data, self._preview_slot)
        except BaseException:
            self._preview_slot.release()
            raise

    def _filesystem_preview(self, connection, item_id, publication):
        if not self._preview_slot.acquire(blocking=False):
            raise ReviewProblem("import_filesystem_busy", 409)
        try:
            with self._filesystem_action():
                with self._lock:
                    current, items, _ = self._read(connection)
                    if current["publication"] != publication or current["status"] != CatalogStatus.AVAILABLE.value:
                        raise ReviewProblem("import_conflict", 409)
                    item = next((item for item in items if item.source.item_id == item_id), None)
                    if item is None or not can_preview_file(item):
                        raise ReviewProblem("not_found", 404)
                    folder = self._filesystem_scopes[connection]
                try:
                    data = self._filesystem.preview(folder, item)
                except FilesystemProblem as failure:
                    with self._lock:
                        self._invalidate_filesystem_failure(failure)
                    raise
                return _RemotePreviewResponse(data, self._preview_slot)
        except BaseException:
            self._preview_slot.release()
            raise


def _unique_fields(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError()
    return values


def _reject_constant(_value):
    raise ValueError()


def add_import_review_routes(api, review, origin, error):
    def handle(operation, *args, local_only=False):
        try:
            if local_only:
                with review._lock:
                    if operation == review.sources:
                        return review.local_sources()
                    source = (args[0].get("source") if args and isinstance(args[0], dict)
                              else args[0] if args else None)
                    if source is not None and review._find(source).provider != LOCAL:
                        raise ReviewProblem("not_found", 404)
                    return operation(*args)
            return operation(*args)
        except (ReviewProblem, NextcloudProblem, FilesystemProblem) as problem:
            return error(problem.code, problem.status)

    def read(request, operation, fields=(), optional=()):
        params = request.query_params
        if (len(params.multi_items()) != len(params)
                or not set(fields) <= set(params) <= set(fields) | set(optional)):
            return error("invalid_request", 400)
        return handle(operation, *(params.get(field) for field in (*fields, *optional)),
                      local_only=bool(request.scope.get("inbox_remote_owner")))

    def decode(operation, body, local_only=False):
        try:
            data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            return error("invalid_request", 400)
        return handle(operation, data, local_only=local_only)

    async def write(request, operation, max_bytes=MAX_JSON_BYTES):
        if request.headers.getlist("origin") != [request.scope["inbox_intranet_origin"] if request.scope.get("inbox_remote_owner") else origin]:
            return error("invalid_origin", 403)
        if request.query_params or request.headers.getlist("content-type") != ["application/json"]:
            return error("invalid_request", 400)
        lengths = request.headers.getlist("content-length")
        declared = None
        if lengths:
            if len(lengths) != 1 or re.fullmatch(r"[0-9]{1,19}", lengths[0]) is None:
                return error("invalid_request", 400)
            declared = int(lengths[0])
            if declared > max_bytes:
                return error("import_request_too_large", 413)
        body = bytearray()
        try:
            async for chunk in request.stream():
                if len(body) + len(chunk) > max_bytes:
                    return error("import_request_too_large", 413)
                body.extend(chunk)
        except ClientDisconnect:
            return error("invalid_request", 400)
        if declared is not None and len(body) != declared:
            return error("invalid_request", 400)
        return await run_in_threadpool(decode, operation, body, bool(request.scope.get("inbox_remote_owner")))

    @api.get("/api/import/sources")
    def sources(request: Request):
        return read(request, review.sources)

    @api.get("/api/import/catalog")
    def catalog(request: Request):
        return read(request, review.catalog, ("source",), ("page",))

    @api.post("/api/import/folders")
    async def folders(request: Request):
        return await write(request, review.stage_folder)

    @api.post("/api/import/decisions")
    async def decisions(request: Request):
        return await write(request, review.save_decisions)

    @api.get("/api/import/preview")
    def preview(request: Request):
        return read(request, review.preview, ("source", "item", "publication"))

    @api.post("/api/import/nextcloud/connect")
    async def nextcloud_connect(request: Request):
        return await write(request, review.nextcloud_connect, MAX_LOGIN_JSON_BYTES)

    @api.post("/api/import/nextcloud/disconnect")
    async def nextcloud_disconnect(request: Request):
        return await write(request, review.nextcloud_disconnect, MAX_LOGIN_JSON_BYTES)

    @api.get("/api/import/nextcloud/folder")
    def nextcloud_folder(request: Request):
        return read(request, review.nextcloud_folder, optional=("folder", "page"))

    @api.post("/api/import/nextcloud/review")
    async def nextcloud_review(request: Request):
        return await write(request, review.nextcloud_review, MAX_LOGIN_JSON_BYTES)

    @api.get("/api/import/filesystem/folder")
    def filesystem_folder(request: Request):
        return read(request, review.filesystem_folder, optional=("folder", "page"))

    @api.post("/api/import/filesystem/review")
    async def filesystem_review(request: Request):
        return await write(request, review.filesystem_review, MAX_LOGIN_JSON_BYTES)
