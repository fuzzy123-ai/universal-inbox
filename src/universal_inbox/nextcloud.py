"""Write-once Nextcloud WebDAV copies for the private Debian Inbox."""
import hashlib
import json
import os
import re
import sqlite3
import stat
from threading import Event, Thread
from time import monotonic, time
from urllib.parse import quote, unquote, urlsplit
from xml.etree import ElementTree

import httpx

from .store import OriginalUnavailable


FOLDER = "Universal Inbox"
DAV = "{DAV:}"
FILE_ID = "{http://owncloud.org/ns}fileid"
DAV_PROPS = b"""<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
<d:prop><d:getetag/><oc:fileid/><d:resourcetype/></d:prop></d:propfind>"""
CHECK_TIMEOUT = httpx.Timeout(4, connect=2)


def destination_name(item):
    filename = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", item["filename"]).strip(" .")
    stem, extension = os.path.splitext(filename)
    extension = extension if re.fullmatch(r"\.[A-Za-z0-9]{1,16}", extension) else ""
    stem = (stem if extension else filename).strip(" .")
    # Leave room for the ID, extension and the Windows synchronization root.
    stem = stem.encode("utf-8", "replace")[:120].decode("utf-8", "ignore").rstrip(" .") or "Datei"
    if re.fullmatch(r"(?i:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])", stem.split(".")[0].rstrip()):
        stem = "_" + stem
    return f"{stem} [{item['id']}]{extension}"


class Nextcloud:
    def __init__(self, username, password, *, transport, folder=FOLDER, base_url="http://127.0.0.1:8080"):
        if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_.@-]{1,128}", username) or username in (".", ".."):
            raise ValueError("invalid Nextcloud account")
        if not isinstance(password, str) or not re.fullmatch(r"[A-Za-z0-9-]{15,160}", password):
            raise ValueError("invalid Nextcloud app password")
        self.username = username
        self.folder = folder
        self.path = f"/remote.php/dav/files/{quote(username, safe='')}/{quote(folder, safe='')}/"
        self.client = httpx.Client(
            base_url=base_url, auth=(username, password),
            headers={"Accept-Encoding": "identity"}, transport=transport,
            trust_env=False, follow_redirects=False, timeout=httpx.Timeout(25, connect=4),
        )
        self.stop = Event()

    @classmethod
    def from_socket(cls, socket, credential_file):
        if not stat.S_ISSOCK(socket.stat().st_mode):
            raise ValueError("Nextcloud socket unavailable")
        fd = os.open(credential_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("Nextcloud credential file permissions")
            credentials = json.loads(handle.read(1025))
        if not isinstance(credentials, dict) or set(credentials) != {"username", "app_password"}:
            raise ValueError("invalid Nextcloud credential file")
        return cls(credentials["username"], credentials["app_password"],
                   transport=httpx.HTTPTransport(uds=str(socket), retries=0, trust_env=False))

    def folder_available(self):
        with self.client.stream("PROPFIND", self.path, headers={"Depth": "0"}) as response:
            return response.status_code == 207

    def copy(self, store, item):
        with store.item_operation(item["id"]) as admitted:
            if not admitted:
                return "deletion_pending"
            return self._copy(store, item)

    def _copy(self, store, item):
        path = self.path + quote(destination_name(item), safe="")
        try:
            original, _ = store.original(item["id"], item["size_bytes"])
            # Reconcile a prior PUT before sending. If two writers race, the
            # HTTP precondition prevents either from overwriting the winner.
            state = self.readback(path, item)
            if state != "missing":
                return state
            with original.open("rb") as source:
                with self.client.stream(
                    "PUT", path, content=self.chunks(source),
                    headers={"If-None-Match": "*", "Content-Length": str(item["size_bytes"]),
                             "Content-Type": "application/octet-stream"},
                ) as response:
                    if response.status_code not in (200, 201, 204, 412):
                        return self.failure(response.status_code)
            state = self.readback(path, item)
            return "unavailable" if state == "missing" else state
        except OriginalUnavailable:
            return "source_unavailable"
        except (httpx.HTTPError, OSError):
            return "unavailable"

    def chunks(self, source):
        while not self.stop.is_set():
            chunk = source.read(64 * 1024)
            if not chunk:
                return
            yield chunk
        raise OSError()

    @staticmethod
    def failure(code):
        if code in (401, 403):
            return "access_denied"
        if code in (404, 409):
            return "folder_unavailable"
        if code in (413, 507):
            return "storage_limit"
        return "unavailable"

    def readback(self, path, item, *, etag=None):
        options = {"headers": {"If-Match": etag}, "timeout": CHECK_TIMEOUT} if etag else {}
        deadline = monotonic() + 15 if etag else None
        with self.client.stream("GET", path, **options) as response:
            if response.status_code == 404:
                return "missing"
            if response.status_code != 200:
                return self.failure(response.status_code)
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                return "unavailable"
            if etag and response.headers.get("etag") not in (None, etag):
                return "unavailable"
            size = 0
            digest = hashlib.sha256()
            for chunk in response.iter_bytes():
                if self.stop.is_set() or (deadline is not None and monotonic() > deadline):
                    raise OSError()
                size += len(chunk)
                if size > item["size_bytes"]:
                    return "content_mismatch"
                digest.update(chunk)
            if size == item["size_bytes"] and digest.hexdigest() == item["sha256"]:
                return "verified"
            return "content_mismatch"

    def dav_properties(self, name=None):
        path = self.path + quote(name, safe="") if name else self.path
        deadline = monotonic() + 5
        with self.client.stream("PROPFIND", path, content=DAV_PROPS, timeout=CHECK_TIMEOUT,
                                headers={"Depth": "0" if name else "1", "Content-Type": "application/xml"}) as response:
            if response.status_code == 404:
                return "missing", []
            if response.status_code in (401, 403):
                return "access_denied", []
            if response.status_code != 207 or response.headers.get("content-encoding", "identity").lower() != "identity":
                return "unavailable", []
            content = bytearray()
            for chunk in response.iter_bytes():
                if len(content) + len(chunk) > 512 * 1024 or monotonic() > deadline or self.stop.is_set():
                    return "unavailable", []
                content.extend(chunk)
        xml = content.decode("utf-8")
        if "<!" in xml:
            return "unavailable", []
        root = ElementTree.fromstring(xml)
        if root.tag != DAV + "multistatus":
            return "unavailable", []
        entries = []
        incomplete = False
        folder = unquote(self.path)
        for row in root.findall(DAV + "response"):
            href = row.findtext(DAV + "href") or ""
            relative = unquote(urlsplit(href).path, errors="strict")
            if not relative.startswith(folder):
                continue
            filename = relative[len(folder):]
            if (not filename or filename in (".", "..") or len(filename) > 255
                    or re.search(r"[/\\\x00-\x1f\x7f]", filename) or (name and filename != name)):
                continue
            props = {}
            for group in row.findall(DAV + "propstat"):
                status = (group.findtext(DAV + "status") or "").split()
                prop = group.find(DAV + "prop")
                if status[1:2] == ["200"] and prop is not None:
                    props.update({child.tag: child for child in prop})
            resource = props.get(DAV + "resourcetype")
            if resource is not None and resource.find(DAV + "collection") is not None:
                continue
            etag_node = props.get(DAV + "getetag")
            etag = etag_node.text if etag_node is not None else None
            file_id = props[FILE_ID].text if FILE_ID in props else None
            if not etag or not re.fullmatch(r'"[!-~]{1,160}"', etag) or '"' in etag[1:-1]:
                incomplete = True
                continue
            if not file_id or not re.fullmatch(r"[0-9]{1,24}", file_id):
                incomplete = True
                continue
            entries.append({"name": filename, "file_id": file_id, "etag": etag})
        return ("incomplete" if incomplete else "current"), entries

    def observe(self, item, baseline, previous):
        original_name = destination_name(item)
        name = (previous or {}).get("name", original_name)
        try:
            state, entries = self.dav_properties(name)
            if state not in ("current", "missing"):
                return "unavailable" if state == "incomplete" else state, None, None
            entry = entries[0] if len(entries) == 1 else None
            if baseline is None:
                if entry is None:
                    return ("missing" if state == "missing" else "unavailable"), None, None
                result = self.readback(self.path + quote(name, safe=""), item, etag=entry["etag"])
                if result != "verified":
                    state = {"content_mismatch": "conflict", "missing": "missing",
                             "access_denied": "access_denied"}.get(result, "unavailable")
                    return state, None, None
                baseline = entry.copy()
            elif entry is None or entry["file_id"] != baseline["file_id"]:
                state, entries = self.dav_properties()
                if state not in ("current", "incomplete"):
                    return state, None, None
                matches = [candidate for candidate in entries if candidate["file_id"] == baseline["file_id"]]
                if len(matches) != 1:
                    if len(matches) > 1:
                        return "conflict", None, None
                    return ("missing" if state == "current" else "unavailable"), None, None
                entry = matches[0]
            observed = {**entry, "changed": entry["etag"] != baseline["etag"], "renamed": entry["name"] != original_name}
            state = "changed" if observed["changed"] else "moved" if observed["renamed"] else "current"
            return state, baseline, observed
        except (httpx.HTTPError, OSError, ValueError, ElementTree.ParseError):
            return "unavailable", None, None

    def verify_existing(self, item):
        """Check a claimed copy now without creating or changing any remote file."""
        path = self.path + quote(destination_name(item), safe="")
        try:
            return self.readback(path, item) == "verified"
        except (httpx.HTTPError, OSError):
            return False

    def process_due(self, store):
        item = store.nextcloud_due(time())
        if item is None:
            return False
        with store.item_operation(item["id"]) as admitted:
            if not admitted:
                return False
            outcome = self.copy(store, item)
            if not self.stop.is_set():
                store.finish_nextcloud(item["id"], outcome, time())
        return True

    def run(self, store):
        while not self.stop.is_set():
            # A temporary database or filesystem error cannot drop a queued
            # item. The next pass reuses its deterministic destination.
            try:
                if self.process_due(store):
                    continue
            except (OSError, sqlite3.Error):
                pass
            self.stop.wait(2)

    def start(self, store):
        worker = Thread(target=self.run, args=(store,), name="nextcloud-transfer")
        worker.start()

        def close():
            self.stop.set()
            worker.join()
            self.client.close()

        return close
