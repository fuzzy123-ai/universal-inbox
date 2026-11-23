"""Read an independently approved download catalogue using a pinned file handle."""

from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from threading import Lock
from typing import BinaryIO


SHA256 = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")
LATEST_PATH = "/downloads/latest.json"
VERSIONS_PATH = "/downloads/versions/"
MANIFEST = "manifest.json"
SUMS = "SHA256SUMS"
MAX_JSON = 32 * 1024
MAX_ARTIFACT = 2 * 1024**3
CHUNK_BYTES = 1024 * 1024

# Release schema v1. The release contract tests bind these fields to the publisher.
GATES = (
    "privacy", "notices", "python", "desktop", "browser_matrix", "baseline_ui",
    "connections", "android", "app_download", "import_review", "filesystem_review",
    "nextcloud_review", "packaged_electron", "portable_electron", "package_inventory", "source_archive",
)
AUDIT_KEYS = (
    "source_text_files", "source_opaque_files", "source_review_matches",
    "package_text_files", "package_opaque_files", "package_review_matches",
)


class CatalogueUnavailable(Exception):
    """Reject the entire catalogue without a filesystem or other diagnostic detail."""


def require(condition):
    if not condition:
        raise CatalogueUnavailable()


def filenames(version):
    return (f"Universal-Inbox-{version}-win-x64-portable.exe",
            f"Universal-Inbox-{version}-source.zip", SUMS)


def download_path(path):
    if path == LATEST_PATH:
        return True
    if not path.startswith(VERSIONS_PATH):
        return False
    version, _, name = path[len(VERSIONS_PATH):].partition("/")
    return VERSION.fullmatch(version) is not None and name in (MANIFEST, *filenames(version))


def _unique(fields):
    result = dict(fields)
    require(len(result) == len(fields))
    return result


def _reject_number(_):
    raise CatalogueUnavailable()


def _parse(payload):
    return json.loads(payload.decode("utf-8"), object_pairs_hook=_unique,
                      parse_float=_reject_number, parse_constant=_reject_number)


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _schema(value, keys):
    require(type(value) is dict and value.keys() == set(keys))


def _approved_latest(manifest, version, approval):
    _schema(manifest, ("schema_version", "version", "source_commit", "source_sha256", "web_sha256",
                       "privacy_source_sha256", "gates", "audit", "artifacts"))
    require(type(manifest["schema_version"]) is int and manifest["schema_version"] == 1)
    require(manifest["version"] == version and _matches(COMMIT, manifest["source_commit"]))
    require(all(_matches(SHA256, manifest[key]) for key in ("source_sha256", "web_sha256")))
    require(manifest["privacy_source_sha256"] == manifest["source_sha256"])
    _schema(manifest["gates"], GATES)
    require(all(result == "passed" for result in manifest["gates"].values()))
    audit = manifest["audit"]
    _schema(audit, AUDIT_KEYS)
    require(all(type(value) is int and 0 <= value <= 100_000 for value in audit.values()))
    require(audit["source_text_files"] > 0 and audit["package_opaque_files"] > 0)

    records = manifest["artifacts"]
    names = filenames(version)
    require(type(records) is list and len(records) == len(names))
    for record, name in zip(records, names, strict=True):
        _schema(record, ("name", "size", "sha256"))
        require(record["name"] == name and type(record["size"]) is int and 0 < record["size"] <= MAX_ARTIFACT
                and _matches(SHA256, record["sha256"]))

    return {
        "schema_version": 1,
        "version": version,
        "source_commit": manifest["source_commit"],
        "source_sha256": manifest["source_sha256"],
        "web_sha256": manifest["web_sha256"],
        "manifest_sha256": approval,
        "artifacts": [{**record, "url": f"{VERSIONS_PATH}{version}/{record['name']}"} for record in records],
    }


def _windows_open(path, *, directory):
    """Open the entry itself and deny rename, and deny writes to regular files."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    # OPEN_REPARSE_POINT and, for directories, BACKUP_SEMANTICS.
    flags = 0x00200000 | (0x02000000 if directory else 0)
    access = 1 if directory else 0x80000000  # FILE_LIST_DIRECTORY or GENERIC_READ
    sharing = 3 if directory else 1  # READ | WRITE for directories, READ for files
    handle = create(str(path), access, sharing, None, 3, flags, None)
    require(handle != ctypes.c_void_p(-1).value)
    return handle, close


def _identity(info):
    return info.st_dev, info.st_ino


def _fingerprint(info):
    # Windows rehashes the bytes with writes denied. Its stat and fstat can report
    # creation and change times differently and infer mode bits from the suffix.
    return (*_identity(info), stat.S_IFMT(info.st_mode), info.st_nlink, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns if os.name != "nt" else None)


def _state(info, *, directory):
    require(not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    if directory:
        require(stat.S_ISDIR(info.st_mode))
        return _identity(info)
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return _fingerprint(info)


class _CatalogueTree:
    def __init__(self, root, pins):
        self.pins = pins
        self.checks = []
        parent = None
        path = Path(root.anchor)
        for part in (None, *root.parts[1:]):
            if part is not None:
                path = path / part
            parent = self.directory(parent, path)
        self.root = parent

    def current(self, parent, path):
        if os.name == "nt" or parent is None:
            return path.lstat()
        return os.stat(path.name, dir_fd=parent, follow_symlinks=False)

    def directory(self, parent, path, *, exact=False):
        before = _state(self.current(parent, path), directory=True)
        if os.name == "nt":
            if exact:
                self.exact_entry(path)
            handle, close = _windows_open(path, directory=True)
            self.pins.callback(close, handle)
            fd = None
        else:
            fd = os.open(path if parent is None else path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                         dir_fd=parent)
            self.pins.callback(os.close, fd)
            require(_state(os.fstat(fd), directory=True) == before)
        require(_state(self.current(parent, path), directory=True) == before)
        self.checks.append((parent, path, before, True))
        return fd

    @staticmethod
    def exact_entry(path):
        # NTFS also accepts alternate casing and 8.3 aliases.
        with os.scandir(path.parent) as entries:
            require(any(entry.name == path.name for entry in entries))

    def file(self, parent, path):
        before = _state(self.current(parent, path), directory=False)
        if os.name == "nt":
            import msvcrt

            self.exact_entry(path)
            handle, close = _windows_open(path, directory=False)
            try:
                fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
            except BaseException:
                close(handle)
                raise
        else:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            # A buffered POSIX handle could return bytes read before a later write.
            source = os.fdopen(fd, "rb", buffering=-1 if os.name == "nt" else 0)
        except BaseException:
            os.close(fd)
            raise
        self.pins.enter_context(source)
        require(_state(os.fstat(fd), directory=False) == before)
        self.checks.append((parent, path, before, False))
        return source, before

    def verify_paths(self):
        for parent, path, expected, directory in self.checks:
            require(_state(self.current(parent, path), directory=directory) == expected)
        return tuple(entry[2] for entry in self.checks)


def _read(source, limit):
    payload = source.read(limit + 1)
    require(0 < len(payload) <= limit)
    return payload


def _verify_artifact(source, record, block_hashes=None):
    info = os.fstat(source.fileno())
    initial = _state(info, directory=False)
    require(info.st_size == record["size"])
    digest = sha256()
    remaining = record["size"]
    while remaining:
        length = min(CHUNK_BYTES, remaining)
        chunk = source.read(length)
        require(len(chunk) == length)
        digest.update(chunk)
        if block_hashes is not None:
            block_hashes.append(sha256(chunk).digest())
        remaining -= length
    require(digest.hexdigest() == record["sha256"] and _state(os.fstat(source.fileno()), directory=False) == initial)
    source.seek(0)


@dataclass
class Download:
    pins: ExitStack
    size: int
    name: str | None = None
    data: bytes | None = None
    source: BinaryIO | None = None
    fingerprint: tuple | None = None
    block_hashes: tuple[bytes, ...] | None = None

    def chunks(self):
        remaining = self.size
        index = 0
        while remaining:
            try:
                length = min(CHUNK_BYTES, remaining)
                chunk = self.source.read(length)
                require(len(chunk) == length and _state(os.fstat(self.source.fileno()), directory=False) == self.fingerprint)
                if self.block_hashes is not None:
                    require(sha256(chunk).digest() == self.block_hashes[index])
            except (CatalogueUnavailable, OSError):
                raise CatalogueUnavailable() from None
            remaining -= length
            index += 1
            yield chunk


class Downloads:
    def __init__(self, root, approval):
        self.root = Path(root)
        if (not self.root.is_absolute() or len(self.root.parts) < 2 or self.root.anchor.startswith(("\\\\", "//"))
                or any(part in (".", "..") or (os.name == "nt" and (":" in part or part.endswith((" ", "."))))
                       for part in self.root.parts[1:])
                or not _matches(SHA256, approval)):
            raise ValueError("Invalid download catalogue configuration")
        self.approval = approval
        self._lock = Lock()
        self._verified = None

    def open(self, path):
        if not download_path(path):
            return None
        try:
            with self._lock, ExitStack() as pins:
                return self._open(path, pins)
        except (CatalogueUnavailable, OSError, ValueError, RecursionError):
            return None

    def _open(self, path, pins):
        tree = _CatalogueTree(self.root, pins)
        pointer, _ = tree.file(tree.root, self.root / "latest.json")
        latest = _parse(_read(pointer, MAX_JSON))
        require(type(latest) is dict and type(latest.get("schema_version")) is int)
        version = latest.get("version")
        require(_matches(VERSION, version) and latest.get("manifest_sha256") == self.approval)
        prefix = f"{VERSIONS_PATH}{version}/"
        if path != LATEST_PATH and not path.startswith(prefix):
            return None

        versions = tree.directory(tree.root, self.root / "versions", exact=True)
        directory = self.root / "versions" / version
        selected = tree.directory(versions, directory, exact=True)
        manifest_file, _ = tree.file(selected, directory / MANIFEST)
        manifest = _read(manifest_file, MAX_JSON)
        require(sha256(manifest).hexdigest() == self.approval)
        approved = _approved_latest(_parse(manifest), version, self.approval)
        require(latest == approved)
        # Python compares booleans equal to integers. Check the pointer sizes separately.
        require(all(type(record["size"]) is int for record in latest["artifacts"]))
        sources = {record["name"]: tree.file(selected, directory / record["name"]) for record in approved["artifacts"]}
        snapshot = tree.verify_paths()
        require(self._verified is None or self._verified == snapshot)

        # Same-size writes can leave file timestamps unchanged. Verify the full
        # catalogue on each open and authenticate blocks again as POSIX streams them.
        name = path[len(prefix):] if path.startswith(prefix) else None
        block_hashes = [] if os.name != "nt" and name in sources else None
        sums = "".join(f"{record['sha256']}  {record['name']}\n" for record in approved["artifacts"][:-1]).encode("ascii")
        sums_file, _ = sources[SUMS]
        require(_read(sums_file, len(sums)) == sums)
        sums_file.seek(0)
        for record in approved["artifacts"]:
            artifact_name = record["name"]
            source, _ = sources[artifact_name]
            _verify_artifact(source, record, block_hashes if name == artifact_name else None)
        require(tree.verify_paths() == snapshot)
        self._verified = snapshot

        if path == LATEST_PATH:
            data = (json.dumps(approved, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
            return Download(pins.pop_all(), len(data), data=data)
        if name == MANIFEST:
            return Download(pins.pop_all(), len(manifest), name=name, data=manifest)
        source, fingerprint = sources[name]
        size = next(record["size"] for record in approved["artifacts"] if record["name"] == name)
        return Download(pins.pop_all(), size, name=name, source=source, fingerprint=fingerprint,
                        block_hashes=tuple(block_hashes) if block_hashes is not None else None)
