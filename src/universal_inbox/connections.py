"""Opt-in connection setup for the single-owner, loopback Inbox."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
from threading import Event, Lock, Thread
from time import monotonic
from uuid import uuid4
from xml.etree import ElementTree

import httpx

from .nextcloud import FOLDER, Nextcloud
from .paperless import Paperless, PaperlessProtocolError, read_json
from .store import OriginalUnavailable, _ordinary, _private_directory

NAMES = ("nextcloud", "paperless")
ACTIONS = ("test", "write-test", "save", "pause", "resume", "disconnect")
MODES = ("manual", "automatic")
SECRET_LIMIT = 8192
DAV = "{DAV:}"


class ConnectionProblem(Exception):
    def __init__(self, code):
        self.code = code


def _dpapi(data, *, protect):
    from ctypes import POINTER, Structure, WinDLL, byref, cast, c_void_p, create_string_buffer, string_at
    from ctypes import wintypes

    class Blob(Structure):
        _fields_ = [("size", wintypes.DWORD), ("address", c_void_p)]

    crypt = WinDLL("crypt32", use_last_error=True)
    kernel = WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [c_void_p]
    kernel.LocalFree.restype = c_void_p
    fn = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    fn.argtypes = [POINTER(Blob), c_void_p, c_void_p, c_void_p, c_void_p, wintypes.DWORD, POINTER(Blob)]
    fn.restype = wintypes.BOOL
    buf = create_string_buffer(data)
    source = Blob(len(data), cast(buf, c_void_p))
    output = Blob()
    # Current Windows user; never prompt and never use machine scope.
    if not fn(byref(source), None, None, None, None, 1, byref(output)):
        raise OSError()
    try:
        if not 0 < output.size <= SECRET_LIMIT:
            raise OSError()
        return string_at(output.address, output.size)
    finally:
        kernel.LocalFree(output.address)


class ConnectionVault:
    def __init__(self, root):
        self.directory = root / "connection-private"
        _private_directory(self.directory)

    def read(self, name):
        path = self.directory / (name + ".bin")
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if not _ordinary(info, stat.S_ISREG) or not 0 < info.st_size <= SECRET_LIMIT:
            raise OSError()
        if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise OSError()
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as handle:
            data = handle.read(SECRET_LIMIT + 1)
        if len(data) != info.st_size:
            raise OSError()
        if os.name == "nt":
            data = _dpapi(data, protect=False)
        return json.loads(data)

    def write(self, name, record):
        data = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode()
        if os.name == "nt":
            data = _dpapi(data, protect=True)
        with tempfile.NamedTemporaryFile(dir=self.directory, prefix=".settings-", delete=False) as handle:
            path = Path(handle.name)
            try:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            except BaseException:
                handle.close()
                path.unlink(missing_ok=True)
                raise
        try:
            os.replace(path, self.directory / (name + ".bin"))
        finally:
            path.unlink(missing_ok=True)


def folder_name(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 100 or value != value.strip(" .")
            or re.search(r'[<>:"/\\|?*%#\x00-\x1f\x7f]', value)):
        raise ValueError()
    value.encode("utf-8")
    return value


def _bounded(response, limit, deadline=None):
    size = 0
    chunks = []
    for chunk in response.iter_bytes():
        size += len(chunk)
        if size > limit:
            raise ConnectionProblem("service_response")
        if deadline is not None and monotonic() > deadline:
            raise ConnectionProblem("unavailable")
        chunks.append(chunk)
    return b"".join(chunks)


def _plain_response(response):
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise ConnectionProblem("service_response")


def _status(code, good):
    if code in good:
        return
    if code in (401, 403):
        raise ConnectionProblem("access_denied")
    if code == 404:
        raise ConnectionProblem("target_missing")
    if code in (429, 502, 503, 504):
        raise ConnectionProblem("unavailable")
    raise ConnectionProblem("service_response")


def _read_probe(name, service, *, bounded=False):
    options = {"timeout": httpx.Timeout(3, connect=1)} if bounded else {}
    deadline = monotonic() + 6 if bounded else None
    if name == "nextcloud":
        body = b'<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/></d:prop></d:propfind>'
        with service.client.stream("PROPFIND", service.path, content=body,
                                   headers={"Depth": "0", "Content-Type": "application/xml"}, **options) as response:
            _status(response.status_code, {207})
            _plain_response(response)
            xml = _bounded(response, 16384, deadline)
        # Only UTF-8 DAV responses; forbid XML declarations that define entities.
        xml = xml.decode("utf-8")
        if "<!" in xml:
            raise ConnectionProblem("service_response")
        doc = ElementTree.fromstring(xml)
        if doc.tag != DAV + "multistatus":
            raise ConnectionProblem("service_response")
        for prop in doc.findall(f"{DAV}response/{DAV}propstat"):
            status = prop.findtext(DAV + "status", "").split()
            if len(status) >= 2 and status[1] == "200" and prop.find(f"{DAV}prop/{DAV}resourcetype/{DAV}collection") is not None:
                return
        raise ConnectionProblem("target_missing")
    with service.client.stream("GET", "/api/tasks/", params={"task_id": str(uuid4())}, **options) as response:
        _status(response.status_code, {200})
        _plain_response(response)
        if not isinstance(read_json(response, 8192, deadline=deadline), list):
            raise ConnectionProblem("service_response")
    with service.client.stream("GET", "/api/documents/", params={"page_size": 1}, **options) as response:
        _status(response.status_code, {200})
        _plain_response(response)
        result = read_json(response, 65536, deadline=deadline)
        if not isinstance(result, dict) or not isinstance(result.get("results"), list):
            raise ConnectionProblem("service_response")


def check_service_access(name, service, *, bounded=False):
    """Verify reads with the configured service credential."""
    try:
        _read_probe(name, service, bounded=bounded)
    except (httpx.RequestError, OSError):
        raise ConnectionProblem("unavailable") from None
    except (ElementTree.ParseError, UnicodeError, ValueError, PaperlessProtocolError, RecursionError):
        raise ConnectionProblem("service_response") from None


def _write_probe(service):
    name = "Inbox-Verbindungstest-" + uuid4().hex + ".txt"
    path = service.path + name
    body = b"Universal Inbox connection test. Synthetic file.\n"
    with service.client.stream("PUT", path, content=body, headers={
        "If-None-Match": "*", "Content-Type": "text/plain",
    }) as response:
        _status(response.status_code, {200, 201, 204})
    state = service.readback(path, {"size_bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()})
    if state != "verified":
        raise ConnectionProblem(state if state in ("access_denied", "unavailable", "content_mismatch") else "service_response")
    return name


class Connections:
    def __init__(self, store, ports, folders=(FOLDER,), *, transport=None):
        if any(name not in NAMES or type(port) is not int or not 1 <= port <= 65535 for name, port in ports.items()):
            raise ValueError()
        self.store = store
        self.ports = dict(ports)
        self.folders = tuple(dict.fromkeys(folder_name(folder) for folder in folders))
        if not 1 <= len(self.folders) <= 8:
            raise ValueError()
        self.transport = transport or (lambda _name: httpx.HTTPTransport(retries=0, trust_env=False))
        self.vault = ConnectionVault(store.root)
        self._records = {}
        self._broken = set()
        self._state_lock = Lock()
        self._guards = {name: Lock() for name in ports}
        self._stop = Event()
        self._threads = []
        self._checks = {}
        self._identities = {}
        for name in ports:
            try:
                record = self.vault.read(name)
                if record is not None:
                    self._validate_record(name, record)
                    self._records[name] = record
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
                self._broken.add(name)

    @staticmethod
    def _validate_record(name, record):
        if (set(record) != {"binding", "secret", "state", "mode", "checked_at"}
                or record["state"] not in ("active", "paused", "disconnected")
                or record["mode"] not in MODES or not isinstance(record["checked_at"], str)):
            raise ValueError()
        binding = record["binding"]
        if not 1 <= binding["port"] <= 65535 or type(binding["port"]) is not int:
            raise ValueError()
        if name == "nextcloud":
            if set(binding) != {"port", "username", "folder"}:
                raise ValueError()
            folder_name(binding["folder"])
            if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,128}", binding["username"]) or binding["username"] in (".", ".."):
                raise ValueError()
            pattern = r"[A-Za-z0-9-]{15,160}"
        else:
            if set(binding) != {"port"}:
                raise ValueError()
            pattern = r"[a-f0-9]{40}"
        if record["state"] == "disconnected":
            if record["secret"] is not None:
                raise ValueError()
        elif not re.fullmatch(pattern, record["secret"]):
            raise ValueError()

    def _valid_binding(self, name, record):
        return (record["binding"]["port"] == self.ports.get(name)
                and (name != "nextcloud" or record["binding"]["folder"] in self.folders))

    def _snapshot(self, name):
        record = self._records.get(name)
        return record if record and self._valid_binding(name, record) else None

    def identity(self, name, expected=None):
        with self._state_lock:
            record = self._snapshot(name)
            if record is None or record["state"] != "active" or (expected is not None and record is not expected):
                return None
            if name == "nextcloud":
                return record["binding"]["username"]
            cached = self._identities.get(name)
            if cached and cached[0] is record and monotonic() < cached[1]:
                return cached[2]
        try:
            with self.use(name, wait=False) as service:
                username = service.identity() if service is not None else None
        except TimeoutError:
            return None
        with self._state_lock:
            if self._snapshot(name) is not record:
                return None
            self._identities[name] = (record, monotonic() + (60 if username else 10), username)
        return username

    def mode(self, name):
        with self._state_lock:
            record = self._snapshot(name)
            if record and record["state"] == "active":
                return record["mode"]
            return None

    def view(self, name, *, include_identity=False):
        if name not in self.ports:
            return {"state": "unavailable"}
        with self._state_lock:
            record = self._records.get(name)
            state = ("storage_unavailable" if name in self._broken else "unconfigured" if record is None
                     else record["state"] if self._valid_binding(name, record) else "profile_changed")
            result = {"state": state, "port": self.ports[name],
                      "pending": self.store.connection_pending(name)}
            if name == "nextcloud":
                result["folders"] = self.folders
            if record is not None and state != "profile_changed":
                result.update({"mode": record["mode"], "last_success": record["checked_at"],
                               "has_credential": record["secret"] is not None})
                if name == "nextcloud":
                    result.update({key: record["binding"][key] for key in ("folder", "username")})
            result["last_check"] = self._checks.get(name)
        if include_identity and result["state"] == "active":
            result["username"] = self.identity(name, expected=record)
        return result

    @contextmanager
    def _client(self, name, record):
        binding = record["binding"]
        url = f"http://127.0.0.1:{binding['port']}"
        transport = self.transport(name)
        try:
            if name == "nextcloud":
                yield Nextcloud(binding["username"], record["secret"], folder=binding["folder"],
                                base_url=url, transport=transport)
            else:
                yield Paperless(record["secret"], base_url=url, transport=transport)
        finally:
            transport.close()

    @contextmanager
    def use(self, name, *, wait=True):
        guard = self._guards.get(name)
        if guard is None:
            yield None
            return
        if not guard.acquire(blocking=wait):
            raise TimeoutError()
        try:
            with self._state_lock:
                record = self._snapshot(name)
            if record is None or record["state"] != "active":
                yield None
            else:
                with self._client(name, record) as service:
                    yield service
        finally:
            guard.release()

    def receive(self, upload, filename, relative_path, *, intake=None):
        # Commit upload scheduling and settings switches in a defined order.
        with self._state_lock:
            nc = self._snapshot("nextcloud")
            pl = self._snapshot("paperless")
            return self.store.receive(
                upload, filename, relative_path,
                intake=intake,
                queue_nextcloud=nc is not None and nc["state"] in ("active", "paused"),
                paperless_eligibility=Paperless.eligible if pl is not None and pl["state"] == "active"
                and pl["mode"] == "automatic" else None,
            )

    def _assert_binding(self, name, old, proposed):
        if (old is None or old["binding"] != proposed["binding"]) and self.store.connection_history(name):
            raise ConnectionProblem("target_locked")

    def _candidate(self, name, values, old):
        expected = {"secret", "username", "folder"} if name == "nextcloud" else {"secret", "mode"}
        if set(values) != expected or any(not isinstance(value, str) for value in values.values()):
            raise ConnectionProblem("invalid_settings")
        binding = {"port": self.ports[name]}
        mode = "automatic" if name == "nextcloud" else values["mode"]
        if name == "nextcloud":
            if values["folder"] not in self.folders:
                raise ConnectionProblem("invalid_settings")
            binding.update({"folder": values["folder"], "username": values["username"]})
        secret = values["secret"] or (old["secret"] if old and binding == old["binding"] else None)
        record = {"binding": binding, "mode": mode, "secret": secret, "state": "active", "checked_at": ""}
        try:
            self._validate_record(name, record)
        except (ValueError, TypeError):
            raise ConnectionProblem("invalid_settings") from None
        return record

    def _probe(self, name, record, *, write=False):
        try:
            with self._client(name, record) as service:
                check_service_access(name, service)
                return _write_probe(service) if write else None
        except (httpx.RequestError, OSError):
            raise ConnectionProblem("unavailable") from None
        except (ElementTree.ParseError, UnicodeError, ValueError, PaperlessProtocolError, RecursionError):
            raise ConnectionProblem("service_response") from None

    def apply(self, name, action, values):
        if name not in self._guards or action not in ACTIONS or (action == "write-test" and name != "nextcloud"):
            raise ConnectionProblem("connection_unavailable")
        with self._guards[name]:
            with self._state_lock:
                if name in self._broken:
                    raise ConnectionProblem("storage_unavailable")
                old = self._records.get(name)
                if action in ("test", "write-test", "save"):
                    record = self._candidate(name, values, old)
                    if action == "save" and old and old["state"] == "paused":
                        record["state"] = "paused"
                    self._assert_binding(name, old, record)
                else:
                    required = {"pause": ("active",), "resume": ("paused",), "disconnect": ("active", "paused")}
                    if values or old is None or old["state"] not in required[action]:
                        raise ConnectionProblem("invalid_settings")
                    if action == "resume" and not self._valid_binding(name, old):
                        raise ConnectionProblem("target_locked")
                    record = dict(old)
                    record["state"] = {"pause": "paused", "resume": "active", "disconnect": "disconnected"}[action]
                    if action == "disconnect":
                        record["secret"] = None
            filename = None
            if action in ("test", "write-test", "save", "resume"):
                checked = datetime.now(timezone.utc).isoformat(timespec="seconds")
                try:
                    filename = self._probe(name, record, write=action == "write-test")
                except ConnectionProblem as exc:
                    with self._state_lock:
                        self._checks[name] = {"result": exc.code, "at": checked}
                    raise
                record["checked_at"] = checked
                with self._state_lock:
                    self._checks[name] = {"result": "write_verified" if filename else "read_verified", "at": checked}
            if action not in ("test", "write-test"):
                with self._state_lock:
                    if action == "save":
                        self._assert_binding(name, old, record)
                    self.vault.write(name, record)
                    self._records[name] = record
                    self._identities.pop(name, None)
            # Only the generated fixture name is exposed, never an upstream response or credential.
            return {"connection": self.view(name), "fixture": filename}

    def _work(self, name):
        after = ""
        while not self._stop.is_set():
            try:
                with self.use(name) as service:
                    if service is not None and not self._stop.is_set():
                        if name == "nextcloud":
                            service.process_due(self.store)
                        else:
                            # Turning off automatic intake does not abandon previously queued jobs.
                            items = self.store.paperless_automatic_items(after, limit=1)
                            after = items[0]["id"] if items else ""
                            if items:
                                service.process_automatic(self.store, items[0])
            except (OSError, sqlite3.Error, OriginalUnavailable):
                pass
            self._stop.wait(1)

    def start(self):
        for name in self.ports:
            worker = Thread(target=self._work, args=(name,), name=f"connection-{name}", daemon=True)
            worker.start()
            self._threads.append(worker)
        return self.close

    def close(self):
        self._stop.set()
        for worker in self._threads:
            worker.join()
