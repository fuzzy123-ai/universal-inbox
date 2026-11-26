"""Private native-provider deletion bridge. No general command or path API."""
from contextlib import contextmanager
import ctypes
import fcntl
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import subprocess
import sys
from time import time
from threading import Event, Lock, Thread
from uuid import uuid4

MAX = 65536
PROVIDERS = {"nextcloud": "nextcloud-app", "paperless": "ui-pilot-paperless-app"}
HEX = re.compile(r"[0-9a-f]{32}\Z")
CATALOG = r'''
import json,sqlite3,sys
from universal_inbox.nextcloud import destination_name
identifier=json.load(sys.stdin)['item_id']
db=sqlite3.connect('file:/data/inbox.sqlite3?mode=ro',uri=True);db.row_factory=sqlite3.Row
try:
 row=db.execute('SELECT id,filename,sha256,size_bytes FROM items WHERE id=? AND published=1',(identifier,)).fetchone()
 if row is None:
  print(json.dumps({'missing':True}));raise SystemExit(0)
 result={'item':dict(row),'target_name':destination_name(dict(row))}
 for provider,table in [('nextcloud','nextcloud_transfers'),('paperless','paperless_imports')]:
  r=db.execute('SELECT * FROM '+table+' WHERE item_id=?',(identifier,)).fetchone()
  result[provider]=dict(r)if r else None
 result['baseline']=None
 if db.execute("SELECT 1 FROM sqlite_master WHERE name='provider_checks'").fetchone():
  r=db.execute("SELECT baseline FROM provider_checks WHERE item_id=? AND provider='nextcloud'",(identifier,)).fetchone()
  result['baseline']=json.loads(r['baseline'])if r and r['baseline'] else None
 result['request']=None;result['targets']=[]
 if db.execute("SELECT 1 FROM sqlite_master WHERE name='deletion_requests'").fetchone():
  r=db.execute('SELECT request_id,state,delete_after FROM deletion_requests WHERE item_id=?',(identifier,)).fetchone()
  result['request']=dict(r)if r else None
  result['targets']=[dict(r)for r in db.execute('SELECT provider,state,binding FROM deletion_targets WHERE item_id=?',(identifier,))]
 if result['paperless']and result['paperless']['document_id']is not None:
  assert not db.execute('SELECT 1 FROM paperless_imports WHERE document_id=? AND item_id!=?',(result['paperless']['document_id'],identifier)).fetchone()
 print(json.dumps(result))
finally:db.close()
'''

class Denied(Exception):
    pass

def require(value):
    if not value:
        raise Denied()

def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result)
        result[key] = value
    return result

def decode(raw):
    require(0 < len(raw) <= MAX)
    return json.loads(raw, object_pairs_hook=unique, parse_constant=lambda _: (_ for _ in ()).throw(Denied()))

def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")

def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:os.fsync(descriptor)
    finally:os.close(descriptor)

def private_read(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as file:
        info = os.fstat(file.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid() and not info.st_mode & 0o077)
        return decode(file.read(MAX + 1))

def save_new(path, value):
    staging = path.parent / ".staging"
    staging.mkdir(mode=0o700, exist_ok=True)
    info = staging.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077)
    temporary = staging / (path.name + "." + uuid4().hex + ".tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as file:
            file.write(encode(value) + b"\n");file.flush();os.fsync(file.fileno())
        # Linux no-replace publication: no torn final file and no overwritten receipt.
        libc = ctypes.CDLL(None, use_errno=True)
        rename = libc.renameat2
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        if rename(-100, os.fsencode(temporary), -100, os.fsencode(path), 1) != 0:
            code = ctypes.get_errno()
            raise OSError(code, "Receipt publication unavailable")
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:os.fsync(descriptor)
        finally:os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)

class Broker:
    def __init__(self, root):
        self.root = Path(root)
        info = self.root.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077)
        self.config = private_read(self.root / "settings.json")
        require(set(self.config) == {"inbox_container", "images", "scopes", "helpers", "peer_uid"})
        require(self.config["inbox_container"] in {"ui-pilot-inbox-app", "ui-pilot-delete-acceptance-inbox"})
        require(set(self.config["scopes"]) == set(PROVIDERS) and set(self.config["helpers"]) == set(PROVIDERS))
        require(type(self.config["peer_uid"]) is int and self.config["peer_uid"] >= 0)
        self.receipts = self.root / "receipts"
        self.receipts.mkdir(mode=0o700, exist_ok=True)
        rinfo = self.receipts.lstat()
        require(stat.S_ISDIR(rinfo.st_mode) and rinfo.st_uid == os.getuid() and not rinfo.st_mode & 0o077)
        self._gc_cursors = {}
        self._gc_guard = Lock()
        self.completed = self.receipts / ".completed"
        self.completed.mkdir(mode=0o700, exist_ok=True)
        cinfo = self.completed.lstat()
        require(stat.S_ISDIR(cinfo.st_mode) and cinfo.st_uid == os.getuid() and not cinfo.st_mode & 0o077)

    def command(self, args, data=None, timeout=150):
        result = subprocess.run(args, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout)
        require(result.returncode == 0 and len(result.stdout) <= MAX)
        return result.stdout

    def pinned_image(self, container, *, timeout=150):
        expected = self.config["images"][container]
        require(type(expected) is str and re.fullmatch(r"[0-9a-f]{64}", expected))
        found = self.command(["/usr/bin/podman", "inspect", "--format", "{{.Image}}", container], timeout=timeout).decode("ascii").strip().removeprefix("sha256:")
        require(found == expected)

    def catalog(self, identifier, *, missing_ok=False, timeout=150):
        container = self.config["inbox_container"]
        self.pinned_image(container, timeout=timeout)
        row = decode(self.command(["/usr/bin/podman", "exec", "-i", container, "python3", "-I", "-c", CATALOG], encode({"item_id": identifier}), timeout=timeout))
        if type(row) is dict and set(row) == {"missing"} and row["missing"] is True:
            require(missing_ok)
            return None
        require(set(row) == {"item", "target_name", "nextcloud", "paperless", "baseline", "request", "targets"})
        require(row["item"]["id"] == identifier)
        return row

    def native(self, provider, payload):
        self.pinned_image(PROVIDERS[provider])
        name = "nextcloud.php" if provider == "nextcloud" else "paperless.py"
        path = self.root / name
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(descriptor, "rb") as file:
            info = os.fstat(file.fileno());source = file.read(131073)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid() and not info.st_mode & 0o077 and len(source) <= 131072)
        require(sha256(source).hexdigest() == self.config["helpers"][provider])
        if provider == "nextcloud":
            require(source.startswith(b"<?php\n"))
            args = ["/usr/bin/podman", "exec", "-i", "--user", "www-data", PROVIDERS[provider], "php", "-r", source[6:].decode("utf-8")]
        else:
            args = ["/usr/bin/podman", "exec", "-i", "--user", "paperless", "--workdir", "/usr/src/paperless/src", PROVIDERS[provider], "python3", "-I", "-c", source.decode("utf-8")]
        result = decode(self.command(args, encode(payload) + b"\n"))
        require(type(result) is dict and result.get("ok") is True)
        operation = payload["op"]
        fields = {"ok", "snapshot"} if operation == "bind" else ({"ok", "purged"} if provider == "nextcloud" and operation == "purge" else {"ok", "matches"} if provider == "nextcloud" else {"ok"} if operation == "check" else {"ok", "absent"})
        require(set(result) == fields)
        if operation == "bind":require(type(result["snapshot"]) is dict)
        elif provider == "nextcloud":require(type(result["purged" if operation == "purge" else "matches"]) is bool)
        elif operation != "check":require(type(result["absent"]) is bool)
        return result

    def payload(self, provider, row, op, snapshot=None):
        payload = {"op": op, "scope": self.config["scopes"][provider], "item": row["item"]}
        if provider == "nextcloud":
            require(row[provider] and row[provider]["state"] == "verified")
            payload["target_name"] = row["target_name"]
        else:
            receipt = row[provider]
            require(receipt and receipt["state"] == "archived" and type(receipt["document_id"]) is int and type(receipt["task_id"]) is str)
            payload["receipt"] = {key: receipt[key] for key in ("task_id", "document_id")}
        if snapshot is not None:payload["snapshot"] = snapshot
        return payload

    def authorize_purge(self, row, provider, binding, operation):
        request = row["request"]
        require(type(request) is dict and request["state"] == "purging" and type(request["delete_after"]) in (float, int) and request["delete_after"] <= time())
        require(operation == request["request_id"] + ":" + provider)
        targets = [target for target in row["targets"] if target["provider"] == provider]
        require(len(targets) == 1 and targets[0]["state"] in {"purge_intent", "confirmed_absent"} and decode(targets[0]["binding"].encode()) == binding)

    @contextmanager
    def item_lock(self, identifier, *, create=True):
        require(type(identifier) is str and HEX.fullmatch(identifier))
        path = self.receipts / (identifier + ".lock")
        descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT if create else 0), 0o600)
        try:
            info = os.fstat(descriptor)
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077 and info.st_nlink == 1)
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            current = path.lstat()
            require((current.st_dev, current.st_ino, current.st_nlink) == (info.st_dev, info.st_ino, 1))
            yield path
        finally:os.close(descriptor)

    def clear_empty_lock(self, identifier, path):
        if not any((self.receipts / (name + "-" + identifier + suffix)).exists()
                   for name in PROVIDERS for suffix in (".json", "-operation.json")) and not any(
            (self.completed / (name + "-" + identifier + ".json")).exists() for name in PROVIDERS):
            path.unlink(missing_ok=True)
            sync_directory(self.receipts)

    def handle(self, action, body):
        require(action in {"bind", "check", "purge", "absent"} and type(body) is dict)
        expected = {"provider", "item_id"} | ({"binding"} if action != "bind" else set()) | ({"operation_id"} if action in {"purge", "absent"} else set())
        require(set(body) == expected and body["provider"] in PROVIDERS and type(body["item_id"]) is str and HEX.fullmatch(body["item_id"]))
        provider, identifier = body["provider"], body["item_id"]
        with self.item_lock(identifier) as lock_path:
            row = self.catalog(identifier, missing_ok=True)
            if row is None:
                self.clear_empty_lock(identifier, lock_path)
                raise Denied()
            receipt_path = self.receipts / (provider + "-" + identifier + ".json")
            if action == "bind" and not receipt_path.exists():
                require(row["request"] is None)
                snapshot = self.native(provider, self.payload(provider, row, "bind"))["snapshot"]
                scope = self.config["scopes"][provider]
                if provider == "nextcloud":
                    baseline = row["baseline"]
                    require(baseline is None or (baseline.get("file_id") == snapshot["file_id"] and baseline.get("etag") == snapshot["etag"] and baseline.get("name") == row["target_name"]))
                binding = {"item_id": identifier, "server": scope["instance"], "account": str(scope["owner"]), "container": scope["folder_id"] + ":" + scope["storage_id"] if provider == "nextcloud" else "documents", "object_id": snapshot["file_id"] if provider == "nextcloud" else str(row[provider]["document_id"]), "revision": sha256(encode(snapshot)).hexdigest(), "ownership": "managed_for_item" if provider == "nextcloud" else "created_for_item", "sha256": row["item"]["sha256"], "size_bytes": row["item"]["size_bytes"]}
                save_new(receipt_path, {"provider": provider, "item": row["item"], "snapshot": snapshot, "binding": binding})
            record = private_read(receipt_path)
            require(set(record) == {"provider", "item", "snapshot", "binding"} and record["provider"] == provider and record["item"] == row["item"])
            binding = record["binding"]
            if action != "bind":require(body["binding"] == binding)
            if action in {"bind", "check"}:
                result = self.native(provider, self.payload(provider, row, "check", record["snapshot"]))
                require(result.get("matches", True) is True)
                return {"binding": binding} if action == "bind" else {"matches": True}
            self.authorize_purge(row, provider, binding, body["operation_id"])
            operation_path = self.receipts / (provider + "-" + identifier + "-operation.json")
            operation = {"operation_id": body["operation_id"], "binding": binding}
            if not operation_path.exists():
                require(action == "purge")
                save_new(operation_path, operation)
            require(private_read(operation_path) == operation)
            sync_directory(self.receipts)
            payload = self.payload(provider, row, "absent", record["snapshot"])
            result = self.native(provider, payload)
            absent = result.get("matches", False) is True if provider == "nextcloud" else result.get("absent", False) is True
            if action == "purge" and not absent:
                self.native(provider, self.payload(provider, row, "purge", record["snapshot"]))
                result = self.native(provider, payload)
                absent = result.get("matches", False) is True if provider == "nextcloud" else result.get("absent", False) is True
            if absent:
                completed = self.completed / (provider + "-" + identifier + ".json")
                if not completed.exists():save_new(completed, operation)
                require(private_read(completed) == operation)
                sync_directory(self.completed)
            return {"matches": absent}

    def gc_entries(self, directory, budget):
        key = str(directory)
        cursor = self._gc_cursors.get(key)
        if cursor is None:
            cursor = os.scandir(directory)
            self._gc_cursors[key] = cursor
        for _ in range(budget):
            try:entry = next(cursor)
            except (StopIteration, OSError):
                cursor.close();self._gc_cursors.pop(key, None);break
            yield Path(entry.path)

    def gc(self, limit=16):
        """Bounded, fair, read-only reconciliation; never block the HTTP worker."""
        if not self._gc_guard.acquire(blocking=False):return 0
        handled = 0
        try:
            for path in self.gc_entries(self.completed, limit):
                match = re.fullmatch(r"(nextcloud|paperless)-([0-9a-f]{32})\.json", path.name)
                if not match:continue
                handled += 1
                provider, identifier = match.groups()
                try:
                    with self.item_lock(identifier) as lock_path:
                        completed = private_read(path)
                        require(set(completed) == {"operation_id", "binding"} and completed["binding"]["item_id"] == identifier)
                        if self.catalog(identifier, missing_ok=True, timeout=2) is not None:continue
                        for suffix in (".json", "-operation.json"):
                            (self.receipts / (provider + "-" + identifier + suffix)).unlink(missing_ok=True)
                        # Raw removals must be durable while the proof still exists.
                        sync_directory(self.receipts)
                        path.unlink()
                        sync_directory(self.completed)
                        self.clear_empty_lock(identifier, lock_path)
                except Exception:pass
            # Recover markerless lock cleanup after interrupted completed GC.
            for path in self.gc_entries(self.receipts, limit):
                match = re.fullmatch(r"([0-9a-f]{32})\.lock", path.name)
                if not match:continue
                try:
                    with self.item_lock(match[1], create=False) as lock_path:
                        self.clear_empty_lock(match[1], lock_path)
                except Exception:pass
            # Never remove an active publisher's temporary file.
            for parent in (self.receipts, self.completed):
                staging = parent / ".staging"
                if not staging.exists():continue
                info = staging.lstat()
                require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077)
                for path in self.gc_entries(staging, limit):
                    match = re.fullmatch(r"(?:nextcloud|paperless)-([0-9a-f]{32})(?:-operation)?\.json\.[0-9a-f]{32}\.tmp", path.name)
                    if not match:continue
                    try:
                        with self.item_lock(match[1]):
                            info = path.lstat()
                            if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                                    and not info.st_mode & 0o077 and time() - info.st_mtime > 3600):
                                path.unlink();sync_directory(staging)
                    except Exception:pass
            return handled
        finally:self._gc_guard.release()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *args):pass
    def do_POST(self):
        try:
            credentials = self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            require(struct.unpack("3i", credentials)[1] == self.server.broker.config["peer_uid"])
            require(self.path in {"/bind", "/check", "/purge", "/absent"} and self.headers.get_all("Content-Type") == ["application/json"] and self.headers.get_all("Transfer-Encoding") is None)
            lengths = self.headers.get_all("Content-Length");require(lengths is not None and len(lengths) == 1 and re.fullmatch(r"[0-9]{1,6}", lengths[0]))
            size = int(lengths[0]);require(0 < size <= MAX)
            self.connection.settimeout(10);raw = self.rfile.read(size);require(len(raw) == size)
            result = self.server.broker.handle(self.path[1:], decode(raw));status = 200
        except Exception:result = {"error": "deletion_unavailable"};status = 409
        body = encode(result)
        self.send_response(status);self.send_header("Content-Type", "application/json");self.send_header("Content-Length", str(len(body)));self.send_header("Cache-Control", "no-store");self.send_header("Connection", "close");self.end_headers();self.wfile.write(body);self.close_connection = True

def main():
    require(len(sys.argv) == 2 and sys.platform == "linux")
    broker = Broker(sys.argv[1])
    require(os.environ.get("LISTEN_PID") == str(os.getpid()) and os.environ.get("LISTEN_FDS") == "1")
    listener = socket.socket(fileno=3)
    require(listener.family == socket.AF_UNIX)
    server = HTTPServer.__new__(HTTPServer)
    server.RequestHandlerClass = Handler;server.server_address = listener.getsockname();server.socket = listener;server.broker = broker
    # BaseServer initializes its private shutdown synchronization fields.
    from socketserver import BaseServer
    BaseServer.__init__(server, listener.getsockname(), Handler)
    stop = Event()
    def collect():
        while not stop.wait(10):
            try:broker.gc()
            except Exception:pass
    collector = Thread(target=collect, name="inbox-delete-receipt-gc", daemon=True)
    collector.start()
    try:server.serve_forever(poll_interval=0.5)
    finally:
        stop.set();collector.join(timeout=5);server.server_close()

if __name__ == "__main__":
    try:main()
    except Exception:raise SystemExit(1)
