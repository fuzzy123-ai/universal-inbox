"""An opt-in, local Paperless copy connector with durable import reconciliation."""

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
from threading import Event, Thread
from time import monotonic
from uuid import UUID

import httpx

from .store import OriginalUnavailable


MAX_DOCUMENT_BYTES = 50 * 1024**2
MAX_ARCHIVE_PREVIEW_BYTES = 64 * 1024**2
SUFFIXES = frozenset({
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp",
    ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".txt",
})


class PaperlessProtocolError(Exception):
    pass


def _identity_encoding(response):
    return response.headers.get("content-encoding", "identity").lower() == "identity"


def read_json(response, limit=65536, *, deadline=None):
    if not _identity_encoding(response):
        raise PaperlessProtocolError()
    data = bytearray()
    for chunk in response.iter_bytes():
        if len(data) + len(chunk) > limit or (deadline is not None and monotonic() > deadline):
            raise PaperlessProtocolError()
        data.extend(chunk)
    try:
        return json.loads(data)
    except (ValueError, RecursionError) as exc:
        raise PaperlessProtocolError() from exc


def bound_account(token, filename):
    """Optional private operator binding, invalidated when the service token changes."""
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                return None
            raw = handle.read(1025)
        if len(raw) > 1024:
            return None
        data = json.loads(raw)
        if (type(data) is not dict or set(data) != {"username", "token_sha256"}
                or not isinstance(data["username"], str) or not re.fullmatch(r"[\w.@+ -]{1,150}", data["username"])
                or not isinstance(data["token_sha256"], str) or not re.fullmatch("[a-f0-9]{64}", data["token_sha256"])):
            return None
        if not secrets.compare_digest(data["token_sha256"], hashlib.sha256(token.encode("ascii")).hexdigest()):
            return None
        return data["username"]
    except (OSError, ValueError, TypeError, RecursionError):
        return None


class Paperless:
    def __init__(self, token, *, transport, base_url="http://127.0.0.1:18766", account_identity=None):
        if not re.fullmatch("[a-f0-9]{40}", token):
            raise ValueError("invalid Paperless token")
        self._identity = (0, None)
        self._bound_identity = account_identity
        self.client = httpx.Client(
            base_url=base_url,
            headers={
                "Authorization": "Token " + token,
                "Accept": "application/json; version=9",
                "Accept-Encoding": "identity",
            },
            transport=transport, trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(45, connect=4),
        )

    @classmethod
    def from_socket(cls, socket, token_file):
        if not stat.S_ISSOCK(socket.stat().st_mode):
            raise ValueError("Paperless socket unavailable")
        fd = os.open(token_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("Paperless token file permissions")
            token = handle.read(81).strip().decode("ascii")
        return cls(token, transport=httpx.HTTPTransport(uds=str(socket), retries=0, trust_env=False),
                   account_identity=bound_account(token, socket.parent / "account-identity.json"))

    def identity(self):
        """Project only the authenticated token owner's username; never a user list."""
        until, username = self._identity
        if monotonic() < until:
            return username
        username = None
        try:
            with self.client.stream("GET", "/api/ui_settings/", timeout=httpx.Timeout(2, connect=1)) as response:
                if response.status_code == 200:
                    data = read_json(response, limit=16384, deadline=monotonic() + 2)
                    value = data["user"].get("username") if isinstance(data, dict) and isinstance(data.get("user"), dict) else None
                    if isinstance(value, str) and re.fullmatch(r"[\w.@+ -]{1,150}", value):
                        username = value
                elif response.status_code == 403:
                    # No additional API rights: a local token-owner binding may supply the name.
                    username = self._bound_identity
        except (httpx.RequestError, OSError, ValueError, PaperlessProtocolError, RecursionError):
            pass
        self._identity = (monotonic() + (60 if username else 10), username)
        return username

    def close(self):
        self.client.close()

    @staticmethod
    def eligible(item):
        return (
            item["family"] != "dangerous"
            and 0 < item["size_bytes"] <= MAX_DOCUMENT_BYTES
            and Path(item["filename"]).suffix.lower() in SUFFIXES
        )

    def tag_catalog(self, ids=None):
        """Return bounded names and IDs within the import account's permissions."""
        params = {"page_size": 100, "fields": "id,name", "ordering": "name"}
        if ids:
            params["id__in"] = ",".join(map(str, ids))
        tags = {}
        try:
            for page in range(1, 6):
                with self.client.stream("GET", "/api/tags/", params={**params, "page": page},
                                        timeout=httpx.Timeout(3, connect=1)) as response:
                    if response.status_code != 200:
                        return {"state": "denied" if response.status_code in (401, 403) else "unavailable", "tags": []}
                    data = read_json(response)
                rows = data.get("results") if isinstance(data, dict) else data
                if not isinstance(rows, list):
                    raise PaperlessProtocolError()
                for row in rows[:100]:
                    if not isinstance(row, dict) or type(row.get("id")) is not int or not 0 < row["id"] < 2**31:
                        continue
                    name = row.get("name")
                    if isinstance(name, str) and (label := " ".join(name.split())) and len(label) <= 80:
                        tags[row["id"]] = label
                more = isinstance(data, dict) and bool(data.get("next"))
                if not more:
                    break
            return {"state": "partial" if more else "ready", "tags": [{"id": key, "name": name} for key, name in tags.items()]}
        except (httpx.HTTPError, OSError, ValueError, PaperlessProtocolError):
            return {"state": "unavailable", "tags": []}

    def submit(self, store, item):
        with store.item_operation(item["id"]) as admitted:
            if not admitted:
                return store.paperless_job(item["id"])
            return self._submit(store, item)

    def _submit(self, store, item):
        item_id = item["id"]
        existing = store.paperless_job(item_id)
        if existing:
            return existing
        selected = item.get("intake", {}).get("paperless_tags", [])
        visible = self.tag_catalog([tag["id"] for tag in selected])["tags"] if selected else []
        original, _ = store.original(item_id, item["size_bytes"])
        # Open before reserving the only submission. A lost response after the
        # reservation is ambiguous and must never trigger another upload.
        with original.open("rb") as source:
            if not store.reserve_paperless(item_id):
                return store.paperless_job(item_id)
            try:
                with self.client.stream(
                    "POST", "/api/documents/post_document/",
                    files=[("document", (item["filename"], source, "application/octet-stream")),
                           *(("tags", (None, str(tag["id"]))) for tag in selected if tag in visible)],
                ) as response:
                    if response.status_code in (400, 401, 403, 413, 415):
                        return store.finish_paperless(item_id, "submitting", "failed", reason="upload_rejected")
                    if response.status_code != 200:
                        raise PaperlessProtocolError()
                    raw_id = read_json(response, limit=512)
                    if not isinstance(raw_id, str):
                        raise PaperlessProtocolError()
                    task_id = str(UUID(raw_id))
                return store.finish_paperless(item_id, "submitting", "queued", task_id=task_id)
            except (httpx.HTTPError, OSError, ValueError, PaperlessProtocolError):
                return store.finish_paperless(item_id, "submitting", "review", reason="submission_uncertain")

    def status(self, store, item, *, bounded=False):
        with store.item_operation(item["id"]) as admitted:
            if not admitted:
                return store.paperless_job(item["id"])
            return self._status(store, item, bounded=bounded)

    def _status(self, store, item, *, bounded=False):
        item_id = item["id"]
        job = store.paperless_job(item_id)
        if job is None or job["state"] != "queued":
            return job
        options = {"timeout": httpx.Timeout(4, connect=2)} if bounded else {}
        try:
            deadline = monotonic() + 5 if bounded else None
            with self.client.stream("GET", "/api/tasks/", params={"task_id": job["task_id"]}, **options) as response:
                if response.status_code != 200:
                    reason = "access_denied" if response.status_code in (401, 403) else "unavailable"
                    return store.finish_paperless(item_id, "queued", "queued", reason=reason)
                tasks = read_json(response, deadline=deadline)
            if isinstance(tasks, dict):
                tasks = tasks.get("results")
            if not isinstance(tasks, list):
                return store.finish_paperless(item_id, "queued", "queued", reason="unavailable")
            matching = [task for task in tasks if isinstance(task, dict) and task.get("task_id") == job["task_id"]]
            if len(matching) != 1:
                return store.finish_paperless(item_id, "queued", "queued", reason="task_unknown")
            task = matching[0]
            if task.get("status") in ("FAILURE", "REVOKED"):
                return store.finish_paperless(item_id, "queued", "failed", reason="import_failed")
            document_id = task.get("related_document")
            if task.get("status") != "SUCCESS" or type(document_id) is not int or document_id < 1:
                reason = "task_unknown" if task.get("status") == "SUCCESS" else None
                return store.finish_paperless(item_id, "queued", "queued", reason=reason) if job["reason"] != reason else job
            matches = self.verify_original(document_id, item["size_bytes"], item["sha256"], bounded=bounded)
            if matches is None:
                return store.finish_paperless(item_id, "queued", "queued", reason="verification_unavailable")
            if not matches:
                return store.finish_paperless(
                    item_id, "queued", "review", document_id=document_id, reason="original_mismatch",
                )
            return store.finish_paperless(item_id, "queued", "archived", document_id=document_id)
        except (httpx.HTTPError, OSError, ValueError, PaperlessProtocolError):
            return store.finish_paperless(item_id, "queued", "queued", reason="unavailable")

    def document_summary(self, document_id):
        return self.observe_document(document_id)[1]

    def observe_document(self, document_id):
        if type(document_id) is not int or document_id < 1:
            return "unavailable", None

        def label(value, limit):
            if not isinstance(value, str):
                return ""
            return " ".join(value.split())[:limit]

        timeout = httpx.Timeout(4, connect=2)
        try:
            deadline = monotonic() + 5
            with self.client.stream("GET", f"/api/documents/{document_id}/",
                                    params={"fields": "id,title,tags"}, timeout=timeout) as response:
                if response.status_code != 200:
                    states = {401: "access_denied", 403: "access_denied", 404: "missing"}
                    return states.get(response.status_code, "unavailable"), None
                document = read_json(response, limit=1024 * 1024, deadline=deadline)
            if not isinstance(document, dict) or document.get("id") != document_id:
                return "unavailable", None
            title = label(document.get("title"), 240)
            raw_tags = document.get("tags")
            ids = list(dict.fromkeys(tag for tag in raw_tags[:24] if type(tag) is int and 0 < tag < 2**31)
                       ) if isinstance(raw_tags, list) else []
        except (httpx.HTTPError, OSError, ValueError, PaperlessProtocolError):
            return "unavailable", None
        tags = {}
        if ids:
            try:
                deadline = monotonic() + 5
                with self.client.stream("GET", "/api/tags/", params={"id__in": ",".join(map(str, ids)),
                                        "page_size": len(ids)}, timeout=timeout) as response:
                    if response.status_code == 200:
                        data = read_json(response, deadline=deadline)
                        rows = data.get("results", []) if isinstance(data, dict) else data
                        if isinstance(rows, list):
                            tags = {tag["id"]: name for tag in rows[:100] if isinstance(tag, dict)
                                    and type(tag.get("id")) is int and tag["id"] in ids
                                    and (name := label(tag.get("name"), 80))}
            except (httpx.HTTPError, OSError, ValueError, PaperlessProtocolError):
                pass
        summary = {"title": title, "tags": [tags[tag_id] for tag_id in ids if tag_id in tags]}
        if len(tags) < len(ids):
            summary["tags_unavailable"] = True
        return "current", summary

    def archive_pdf(self, document_id, expected_size, expected_digest):
        if type(document_id) is not int or document_id < 1:
            return None
        try:
            with self.client.stream(
                "GET", f"/api/documents/{document_id}/download/",
                params={"original": "false", "version": document_id},
            ) as response:
                if response.status_code != 200 or not _identity_encoding(response):
                    return None
                data = bytearray()
                for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    if len(data) + len(chunk) > MAX_ARCHIVE_PREVIEW_BYTES:
                        return None
                    data.extend(chunk)
                    if len(data) >= 5 and not data.startswith(b"%PDF-"):
                        return None
            if data.startswith(b"%PDF-") and self.verify_original(document_id, expected_size, expected_digest) is True:
                return bytes(data)
            return None
        except (httpx.HTTPError, OSError):
            return None

    def process_automatic(self, store, item):
        item_id = item["id"]
        if store.paperless_job(item_id) is None:
            self.submit(store, item)
        else:
            self.status(store, item)

    def start_automatic(self, store):
        stop = Event()

        def process():
            after = ""
            while not stop.is_set():
                try:
                    items = store.paperless_automatic_items(after)
                    if not items:
                        after = ""
                    for item in items:
                        if stop.is_set():
                            break
                        after = item["id"]
                        try:
                            self.process_automatic(store, item)
                        except (OSError, sqlite3.Error, OriginalUnavailable):
                            continue
                except (OSError, sqlite3.Error):
                    after = ""
                stop.wait(2)

        thread = Thread(target=process, name="paperless-automatic", daemon=True)
        thread.start()

        def close():
            stop.set()
            thread.join()

        return close

    def verify_original(self, document_id, expected_size, expected_digest, *, bounded=False):
        digest = hashlib.sha256()
        size = 0
        options = {"timeout": httpx.Timeout(4, connect=2)} if bounded else {}
        deadline = monotonic() + 15 if bounded else None
        with self.client.stream(
            "GET", f"/api/documents/{document_id}/download/", params={"original": "true", "version": document_id},
            **options,
        ) as response:
            if response.status_code != 200 or not _identity_encoding(response):
                return None
            for chunk in response.iter_bytes():
                if deadline is not None and monotonic() > deadline:
                    return None
                size += len(chunk)
                if size > expected_size:
                    return False
                digest.update(chunk)
        return size == expected_size and digest.hexdigest() == expected_digest
