"""Validate and publish approved bytes inside an operator-only catalogue."""

from contextlib import ExitStack, contextmanager
import ctypes
from dataclasses import dataclass, field
import errno
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile


class ReleaseError(Exception):
    """A fixed diagnostic code safe to display."""


@dataclass
class Publication:
    committed: bool = False
    warnings: list[str] = field(default_factory=list)


SHA256 = re.compile(r"[0-9a-f]{64}\Z")
COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}\Z")
MANIFEST = "manifest.json"
SUMS = "SHA256SUMS"
MAX_JSON = 32 * 1024
MAX_ARTIFACT = 2 * 1024**3
GATES = (
    "privacy", "notices", "python", "desktop", "browser_matrix", "baseline_ui",
    "connections", "android", "app_download", "import_review", "filesystem_review", "nextcloud_review",
    "packaged_electron", "portable_electron", "package_inventory", "source_archive",
)
AUDIT_KEYS = (
    "source_text_files", "source_opaque_files", "source_review_matches",
    "package_text_files", "package_opaque_files", "package_review_matches",
)
WINDOWS_DEVICES = {
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"COM{n}" for n in "123456789¹²³"), *(f"LPT{n}" for n in "123456789¹²³"),
}


def require(condition, code):
    if not condition:
        raise ReleaseError(code)


def valid_version(value):
    return isinstance(value, str) and VERSION.fullmatch(value) is not None


def valid_hash(value, pattern=SHA256):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def names(version):
    require(valid_version(version), "invalid-version")
    return (f"Universal-Inbox-{version}-win-x64-portable.exe",
            f"Universal-Inbox-{version}-source.zip", SUMS)


def safe_component(name):
    require(
        name not in {"", ".", ".."} and len(name) <= 255 and
        not name.endswith((".", " ")) and
        not any(ord(char) < 32 or char in '<>:"/\\|?*~' for char in name) and
        name.split(".", 1)[0].upper().rstrip() not in WINDOWS_DEVICES,
        "unsafe-path",
    )


def absolute(path):
    path = Path(path)
    require(not path.drive.startswith("\\\\"), "unsafe-path")
    full = path.absolute()
    for part in full.parts[1:]:
        safe_component(part)
    return full


def checked_stat(path, *, directory=False):
    info = path.lstat()
    mode_check = stat.S_ISDIR if directory else stat.S_ISREG
    require(
        mode_check(info.st_mode) and
        not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT and
        (directory or info.st_nlink == 1),
        "unsafe-path",
    )
    return info


@contextmanager
def _windows_handle(path, *, directory):
    # Opening each ancestor without FILE_SHARE_DELETE prevents junction swaps
    # during Windows publication. OPEN_REPARSE_POINT opens the actual entry.
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    flags = 0x00200000 | (0x02000000 if directory else 0)
    access = 1 if directory else 0x80000000  # FILE_LIST_DIRECTORY or GENERIC_READ
    sharing = 3 if directory else 1  # READ | WRITE for directories, READ for files
    handle = create(str(path), access, sharing, None, 3, flags, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield handle
    finally:
        close(handle)


def exact_entry(path):
    """Reject casefold/short-name aliases before opening an expected entry."""
    matches = [item.name for item in path.parent.iterdir() if item.name.casefold() == path.name.casefold()]
    require(matches == [path.name], "unsafe-path")


@contextmanager
def pinned_directory(path):
    """Pin Windows paths, or check POSIX paths in the operator-owned tree."""
    path = absolute(path)
    with ExitStack() as pins:
        for entry in (*reversed(path.parents), path):
            if entry.parent != entry:
                exact_entry(entry)
            before = checked_stat(entry, directory=True)
            if os.name == "nt":
                pins.enter_context(_windows_handle(entry, directory=True))
            require(os.path.samestat(before, checked_stat(entry, directory=True)), "path-changed")
        yield path


@contextmanager
def read_regular(path, *, exact=True):
    if exact:
        exact_entry(path)
    before = checked_stat(path)
    if os.name == "nt":
        # Deny mutation and rename for as long as the checked file is read.
        with _windows_handle(path, directory=False):
            with path.open("rb") as source:
                _check_open_file(path, source, before)
                yield source
                _check_open_file(path, source, before)
    else:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            _check_open_file(path, source, before)
            yield source
            _check_open_file(path, source, before)


def _check_open_file(path, source, before):
    opened = os.fstat(source.fileno())
    current = checked_stat(path)
    require(
        os.path.samestat(before, opened) and os.path.samestat(opened, current) and
        opened.st_nlink == 1 and before.st_size == opened.st_size and
        before.st_mtime_ns == opened.st_mtime_ns,
        "path-changed",
    )


def absent(path):
    try:
        path.lstat()
    except FileNotFoundError:
        # Also reject a differently cased name on case-sensitive test hosts.
        require(not any(x.name.casefold() == path.name.casefold() for x in path.parent.iterdir()),
                "unsafe-path")
        return True
    return False


def read_bytes(path, limit=MAX_JSON):
    with read_regular(path) as source:
        require(os.fstat(source.fileno()).st_size <= limit, "size-limit")
        data = source.read(limit + 1)
    require(len(data) <= limit, "size-limit")
    return data


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def parse_json(data, *, limit=MAX_JSON):
    require(len(data) <= limit, "invalid-json")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "invalid-json")
            result[key] = value
        return result

    def reject_constant(_):
        raise ReleaseError("invalid-json")

    def reject_float(_):
        raise ReleaseError("invalid-json")

    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=unique,
                          parse_constant=reject_constant, parse_float=reject_float)
    except (UnicodeError, ValueError, RecursionError):
        raise ReleaseError("invalid-json") from None


def schema(obj, fields, code="invalid-manifest"):
    require(type(obj) is dict and obj.keys() == set(fields), code)


def artifact_metadata(path, name, *, copy=None):
    digest = sha256()
    size = 0
    with read_regular(path) as source:
        require(0 < os.fstat(source.fileno()).st_size <= MAX_ARTIFACT, "artifact-size")
        while block := source.read(1024 * 1024):
            size += len(block)
            require(size <= MAX_ARTIFACT, "artifact-size")
            digest.update(block)
            if copy is not None:
                copy.write(block)
    return {"name": name, "size": size, "sha256": digest.hexdigest()}


def sums_bytes(records):
    return "".join(f"{r['sha256']}  {r['name']}\n" for r in records).encode("ascii")


def write_new(path, data):
    safe_component(path.name)
    require(absent(path), "destination-exists")
    with path.open("xb") as target:
        target.write(data)
        target.flush()
        os.fsync(target.fileno())


def sync_directory(path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def rename_exclusive(source, destination):
    """Install a sibling atomically without replacing an existing directory."""
    if os.name == "nt":
        try:
            os.rename(source, destination)
        except FileExistsError:
            raise ReleaseError("destination-exists") from None
        return
    require(sys.platform.startswith("linux"), "exclusive-install-unsupported")
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    require(rename is not None, "exclusive-install-unsupported")
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    at_fdcwd, rename_noreplace = -100, 1
    if rename(at_fdcwd, os.fsencode(source), at_fdcwd, os.fsencode(destination), rename_noreplace):
        error = ctypes.get_errno()
        require(error != errno.EEXIST, "destination-exists")
        require(error not in {errno.ENOSYS, errno.ENOTSUP, errno.EINVAL}, "exclusive-install-unsupported")
        raise OSError(error, os.strerror(error))


def validate_artifact(record, name, code):
    require(record["name"] == name and type(record["size"]) is int and
            0 < record["size"] <= MAX_ARTIFACT and valid_hash(record["sha256"]), code)


def validate_manifest(manifest):
    schema(manifest, (
        "schema_version", "version", "source_commit", "source_sha256", "web_sha256",
        "privacy_source_sha256", "gates", "audit", "artifacts",
    ))
    require(type(manifest["schema_version"]) is int and manifest["schema_version"] == 1,
            "invalid-manifest")
    filenames = names(manifest["version"])
    require(valid_hash(manifest["source_commit"], COMMIT), "invalid-manifest")
    require(all(valid_hash(manifest[key]) for key in ("source_sha256", "web_sha256",
                                                     "privacy_source_sha256")), "invalid-manifest")
    require(manifest["privacy_source_sha256"] == manifest["source_sha256"], "privacy-digest")
    schema(manifest["gates"], GATES)
    require(all(result == "passed" for result in manifest["gates"].values()), "unpassed-gate")
    schema(manifest["audit"], AUDIT_KEYS)
    require(all(type(count) is int and 0 <= count <= 100_000 for count in manifest["audit"].values())
            and manifest["audit"]["source_text_files"] > 0
            and manifest["audit"]["package_opaque_files"] > 0, "invalid-manifest")
    require(type(manifest["artifacts"]) is list and len(manifest["artifacts"]) == 3,
            "invalid-manifest")
    for record, name in zip(manifest["artifacts"], filenames, strict=True):
        schema(record, ("name", "size", "sha256"))
        validate_artifact(record, name, "invalid-manifest")


def validate_candidate(candidate, approval):
    # Import here so source-archive audit can reuse file and JSON validation.
    from release_audit import verify_source_zip, verify_pe

    require(valid_hash(approval), "invalid-approval")
    payload = read_bytes(candidate / MANIFEST)
    require(sha256(payload).hexdigest() == approval, "approval-mismatch")
    manifest = parse_json(payload)
    validate_manifest(manifest)
    expected = {*names(manifest["version"]), MANIFEST}
    require({item.name for item in candidate.iterdir()} == expected, "artifact-inventory")
    portable, archive, sums = manifest["artifacts"]
    for record in manifest["artifacts"]:
        require(artifact_metadata(candidate / record["name"], record["name"]) == record,
                "artifact-mismatch")
    require(read_bytes(candidate / SUMS) == sums_bytes([portable, archive]), "checksums-mismatch")
    verify_pe(candidate / portable["name"])
    verify_source_zip(candidate / archive["name"], manifest)
    # Bind content checks to the approved artifact bytes, including if a file
    # was replaced between the first hash and the content check.
    for record in (portable, archive):
        require(artifact_metadata(candidate / record["name"], record["name"]) == record,
                "artifact-mismatch")
    require(read_bytes(candidate / MANIFEST) == payload, "approval-mismatch")
    return manifest


def download_url(version, name):
    return f"/downloads/versions/{version}/{name}"


def latest_record(manifest, approval):
    return {
        "schema_version": 1,
        "version": manifest["version"],
        "source_commit": manifest["source_commit"],
        "source_sha256": manifest["source_sha256"],
        "web_sha256": manifest["web_sha256"],
        "manifest_sha256": approval,
        "artifacts": [
            {**entry, "url": download_url(manifest["version"], entry["name"])}
            for entry in manifest["artifacts"]
        ],
    }


def validate_latest(raw):
    code = "invalid-latest"
    schema(raw, ("schema_version", "version", "source_commit", "source_sha256", "web_sha256",
                 "manifest_sha256", "artifacts"), code)
    require(type(raw["schema_version"]) is int and raw["schema_version"] == 1 and
            valid_version(raw["version"]) and valid_hash(raw["source_commit"], COMMIT) and
            all(valid_hash(raw[key]) for key in ("manifest_sha256", "source_sha256", "web_sha256")),
            code)
    filenames = names(raw["version"])
    require(type(raw["artifacts"]) is list and len(raw["artifacts"]) == len(filenames), code)
    for record, name in zip(raw["artifacts"], filenames, strict=True):
        schema(record, ("name", "size", "sha256", "url"), code)
        validate_artifact(record, name, code)
        require(record["url"] == download_url(raw["version"], name), code)


def read_latest(root, *, allow_damaged=False):
    pointer = root / "latest.json"
    if absent(pointer):
        return None
    try:
        raw = parse_json(read_bytes(pointer))
        validate_latest(raw)
    except ReleaseError as error:
        if allow_damaged and error.args[0] in {"invalid-json", "invalid-latest", "size-limit"}:
            return None
        raise
    return raw


def current_version(root, versions):
    raw = read_latest(root)
    if raw is None:
        return None
    with pinned_directory(versions / raw["version"]) as retained:
        manifest = validate_candidate(retained, raw["manifest_sha256"])
    require(manifest["version"] == raw["version"], "invalid-latest")
    require(raw == latest_record(manifest, raw["manifest_sha256"]), "invalid-latest")
    return raw["version"]


@contextmanager
def publish_lock(root, publication):
    lock = root / ".publish.lock"
    require(absent(lock), "publish-locked")
    try:
        lock.mkdir()
    except FileExistsError:
        raise ReleaseError("publish-locked") from None
    owned = checked_stat(lock, directory=True)
    try:
        yield
    finally:
        try:
            require(os.path.samestat(owned, checked_stat(lock, directory=True)), "path-changed")
            lock.rmdir()
        except (OSError, ReleaseError):
            if not publication.committed:
                raise
            publication.warnings.append("publish-lock-cleanup-failed")


def copy_candidate(source, stage, manifest, approval):
    payload = read_bytes(source / MANIFEST)
    require(sha256(payload).hexdigest() == approval, "approval-mismatch")
    write_new(stage / MANIFEST, payload)
    for record in manifest["artifacts"]:
        name = record["name"]
        require(absent(stage / name), "destination-exists")
        with (stage / name).open("xb") as target:
            require(artifact_metadata(source / name, name, copy=target) == record, "artifact-mismatch")
            target.flush()
            os.fsync(target.fileno())
    validate_candidate(stage, approval)
    sync_directory(stage)


def install_version(source, versions, manifest, approval):
    destination = versions / manifest["version"]
    if not absent(destination):
        return None
    stage = Path(tempfile.mkdtemp(prefix=".publish-", dir=versions))
    identity = checked_stat(stage, directory=True)
    try:
        with pinned_directory(stage) as pinned_stage:
            require(os.path.samestat(identity, checked_stat(pinned_stage, directory=True)), "stage-changed")
            copy_candidate(source, pinned_stage, manifest, approval)
        require(os.path.samestat(identity, checked_stat(stage, directory=True)), "stage-changed")
        rename_exclusive(stage, destination)
        sync_directory(versions)
        return identity
    finally:
        try:
            remaining = stage.lstat()
        except FileNotFoundError:
            remaining = None
        if remaining is not None and os.path.samestat(identity, remaining):
            with pinned_directory(stage) as owned_stage:
                require(os.path.samestat(identity, checked_stat(owned_stage, directory=True)), "stage-changed")
                for name in (*names(manifest["version"]), MANIFEST):
                    child = owned_stage / name
                    if not absent(child):
                        checked_stat(child)
                        child.unlink()
            stage.rmdir()


@contextmanager
def verified_version(versions, version, approval, identity=None):
    with pinned_directory(versions / version) as installed, ExitStack() as pins:
        if identity is not None:
            require(os.path.samestat(identity, checked_stat(installed, directory=True)),
                    "installed-stage-changed")
        if os.name == "nt":
            # Keep Windows artifacts protected from writes and renames until
            # the pointer commits. The catalogue still requires exclusive operators.
            for name in (*names(version), MANIFEST):
                file = installed / name
                exact_entry(file)
                checked_stat(file)
                pins.enter_context(_windows_handle(file, directory=False))
        manifest = validate_candidate(installed, approval)
        require(manifest["version"] == version, "version-conflict")
        yield manifest


def check_pointer_entry(pointer):
    if not absent(pointer):
        exact_entry(pointer)
        checked_stat(pointer)


def update_latest(root, manifest, approval, publication):
    pointer = root / "latest.json"
    check_pointer_entry(pointer)
    fd, temporary = tempfile.mkstemp(prefix=".latest-", dir=root)
    temporary = Path(temporary)
    identity = os.fstat(fd)
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(json_bytes(latest_record(manifest, approval)))
            target.flush()
            os.fsync(target.fileno())
        sync_directory(root)
        check_pointer_entry(pointer)
        require(os.path.samestat(identity, checked_stat(temporary)), "path-changed")
        os.replace(temporary, pointer)
        publication.committed = True
        try:
            sync_directory(root)
        except OSError:
            publication.warnings.append("latest-durability-unconfirmed")
    finally:
        if not publication.committed and not absent(temporary):
            if os.path.samestat(identity, checked_stat(temporary)):
                temporary.unlink()


def promote(candidate, site_root, approval):
    publication = Publication()
    with pinned_directory(site_root) as root, pinned_directory(candidate) as source:
        require(not source.is_relative_to(root) and not root.is_relative_to(source), "overlapping-roots")
        manifest = validate_candidate(source, approval)
        with publish_lock(root, publication):
            versions = root / "versions"
            if absent(versions):
                versions.mkdir()
            with pinned_directory(versions):
                current = current_version(root, versions)
                if current:
                    require(version_tuple(manifest["version"]) >= version_tuple(current), "downgrade")
                version = manifest["version"]
                identity = install_version(source, versions, manifest, approval)
                with verified_version(versions, version, approval, identity) as installed:
                    update_latest(root, installed, approval, publication)
    return manifest, publication.warnings


def version_tuple(version):
    return tuple(int(part) for part in version.split("."))


def rollback(version, site_root, approval):
    require(valid_version(version), "invalid-version")
    publication = Publication()
    with pinned_directory(site_root) as root, publish_lock(root, publication):
        with pinned_directory(root / "versions") as versions:
            latest = read_latest(root, allow_damaged=True)
            if latest is not None:
                require(version_tuple(version) < version_tuple(latest["version"]), "rollback-version")
            with verified_version(versions, version, approval) as retained:
                update_latest(root, retained, approval, publication)
    return retained, publication.warnings
