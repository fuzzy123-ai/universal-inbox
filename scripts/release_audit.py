"""Release inventory, source identity, and bounded privacy checks."""

from hashlib import sha256
from ipaddress import IPv4Address, IPv4Network
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile, ZipInfo
import zlib

from release_catalog import (
    ReleaseError, checked_stat, json_bytes, parse_json, read_bytes, read_regular, require,
    safe_component,
)


WEB = "src/universal_inbox/web/"
MAX_FILE = 24 * 1024**2
MAX_SOURCE = 128 * 1024**2
MAX_FILES = 10_000
ZIP_LOCAL = struct.Struct("<4s5H3I2H")
ZIP_CENTRAL = struct.Struct("<4s6H3I5H2I")
ZIP_END = struct.Struct("<4s4H2IH")
ZIP_DATE = (1980, 1, 1, 0, 0, 0)
ZIP_DOS_DATE = 33
ZIP_FILE_VERSION = 20
FORBIDDEN_PARTS = {
    ".git", ".venv", ".work", ".impeccable", ".pytest_cache", "__pycache__",
    ".test-tmp", "node_modules", "dist", "build", "data", "backups", "originals",
    "staging", "test-results", "playwright-report", ".ds_store", "thumbs.db",
    "session.json",
}
FORBIDDEN_SUFFIXES = {
    ".key", ".pem", ".p12", ".pfx", ".sqlite", ".sqlite3", ".db", ".dump",
    ".log", ".zip", ".7z", ".tar", ".gz", ".tgz", ".rar", ".bak", ".part",
}
SOURCE_NOTICES = (
    "LICENSE", "THIRD_PARTY_NOTICES.md", "docs/source-provenance.json",
    "licenses/file-type-icons.txt",
    "licenses/font-barlow.txt", "licenses/font-barlow-condensed.txt", "licenses/font-dm-mono.txt",
    WEB + "vendor/pdfjs/LICENSE", WEB + "vendor/pdfjs/cmaps/LICENSE",
    WEB + "vendor/pdfjs/standard_fonts/LICENSE_FOXIT",
    WEB + "vendor/pdfjs/standard_fonts/LICENSE_LIBERATION",
    WEB + "vendor/pdfjs/wasm/LICENSE_JBIG2", WEB + "vendor/pdfjs/wasm/LICENSE_PDFJS_JBIG2",
    WEB + "vendor/pdfjs/wasm/LICENSE_OPENJPEG", WEB + "vendor/pdfjs/wasm/LICENSE_PDFJS_OPENJPEG",
)
SECRET = re.compile(
    r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----|"
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{30,}|github_pat_[A-Za-z0-9_]{30,}|"
    r"(?:AKIA|ASIA)[A-Z0-9]{16}|xox[baprs]-[A-Za-z0-9-]{15,})\b|"
    r"https?://[^:/\s@]+:[^/\s@]+@",
)
EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,63}\b")
HOME = re.compile(r"(?:[A-Z]:[/\\]Users[/\\]|/home/|/Users/)[A-Za-z0-9._-]+", re.I)
HOST = re.compile(r"https?://(\d{1,3}(?:\.\d{1,3}){3})(?=[:/\s\"']|$)", re.I)
RESERVED_DOMAINS = ("example", "invalid", "localhost", "test", "example.com", "example.net", "example.org")
RESERVED_IPS = tuple(IPv4Network(value) for value in (
    "0.0.0.0/32", "127.0.0.0/8", "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24",
))
KNOWN_BINARY = {".png", ".ico", ".ttf", ".pfb", ".woff2", ".bcmap"}
# This published Tcl module documents URL userinfo in a comment.
# https://github.com/python/cpython-bin-deps/blob/tcltk-8.6.15.2/amd64/lib/tcl8/8.6/http-2.9.8.tm#L826
_TCL_HTTP_MODULE = "resources/backend/_internal/tcl8/8.6/http-2.9.8.tm"
_TCL_HTTP_SHA256 = "15dfdde058b044af94f92f84c4bed13af532ef4c3586769f5719cc49a0e9e16b"
_CERTIFI_CA_BUNDLE = "resources/backend/_internal/certifi/cacert.pem"
# SHA-256 of certifi/cacert.pem from the published wheels at https://pypi.org/project/certifi/.
_CERTIFI_CA_SHA256 = {
    "2ef52ad56b4803e264045c915e55c236cbfa045b84b81efefc218a19eb44bd2b",  # 2026.10.23
    "bb92c6ac31c92f4f553bffd6bf093db02c858c23e111b0b4df9bafa3fdbe00d1",  # 2026.11.20
}


def source_path(name):
    require(isinstance(name, str) and len(name) <= 240 and name.isascii(), "unsafe-source-path")
    parts = name.split("/")
    for part in parts:
        safe_component(part)
    require(PurePosixPath(name).as_posix() == name, "unsafe-source-path")
    for part in parts:
        lower = part.lower()
        require(lower not in FORBIDDEN_PARTS and not lower.startswith(".env") and
                not re.search(r"\.(?:sqlite3?|db)(?:-|$)", lower) and
                PurePosixPath(lower).suffix not in FORBIDDEN_SUFFIXES,
                "private-source-path")
    return parts


def validate_paths(paths):
    # Windows treats case aliases in parent directories as aliases too.
    spellings = {}
    files = set()
    directories = set()
    for name in paths:
        parts = source_path(name)
        for index in range(1, len(parts) + 1):
            original = "/".join(parts[:index])
            folded = original.lower()
            require(spellings.setdefault(folded, original) == original, "source-path-alias")
            if index == len(parts):
                require(folded not in files and folded not in directories, "source-path-alias")
                files.add(folded)
            else:
                require(folded not in files, "source-path-alias")
                directories.add(folded)
    require(0 < len(files) <= MAX_FILES, "source-file-count")


def record(name, mode, data):
    require(mode in (0o100644, 0o100755), "source-file-mode")
    return [name, mode, len(data), sha256(data).hexdigest()]


def digests(records):
    ordered = sorted(records, key=lambda entry: entry[0])
    web = [entry for entry in ordered if entry[0].startswith(WEB)]
    require(web and any(entry[0] == WEB + "index.html" for entry in web), "missing-web")
    return sha256(json_bytes(ordered)).hexdigest(), sha256(json_bytes(web)).hexdigest()


def text_findings(text, name):
    require(SECRET.search(text) is None, "credential-pattern")
    return _review_findings(text, name)


def _review_findings(text, name):
    addresses = 0
    for match in EMAIL.finditer(text):
        domain = match.group().rsplit("@", 1)[1].lower()
        if any(domain == suffix or domain.endswith("." + suffix) for suffix in RESERVED_DOMAINS):
            continue
        # Copyright and license attribution are expected in these documented notices.
        if name in SOURCE_NOTICES:
            line = text[text.rfind("\n", 0, match.start()) + 1:match.start()]
            if "copyright" in line.lower() or "author" in line.lower():
                continue
        addresses += 1
    hosts = 0
    # Source-level escapes must not hide deployment addresses from review.
    for raw in HOST.findall(text.replace(chr(92), "")):
        try:
            host = IPv4Address(raw)
        except ValueError:
            continue
        hosts += not any(host in network for network in RESERVED_IPS)
    return addresses + len(HOME.findall(text)) + hosts


def audit_bytes(name, data):
    if Path(name).suffix.lower() in KNOWN_BINARY or b"\x00" in data:
        return False, 0
    try:
        text = data.decode("utf-8-sig")
    except UnicodeError:
        return False, 0
    return True, text_findings(text, name)


def audit_source(files):
    validate_paths(files)
    require(all(name in files and files[name][1].strip() for name in SOURCE_NOTICES),
            "missing-notices")
    provenance = parse_json(files["docs/source-provenance.json"][1])
    require(type(provenance) is dict and type(provenance.get("bundled_fonts")) is list,
            "invalid-provenance")
    for font in provenance["bundled_fonts"]:
        require(type(font) is dict and isinstance(font.get("destination_path"), str) and
                isinstance(font.get("license_path"), str), "invalid-provenance")
        filename, license_name = font["destination_path"], font["license_path"]
        require(filename in files and license_name in SOURCE_NOTICES and
                sha256(files[filename][1]).hexdigest() == font.get("sha256"), "font-provenance")
    counts = {"source_text_files": 0, "source_opaque_files": 0, "source_review_matches": 0}
    for name, (_, data) in files.items():
        is_text, findings = audit_bytes(name, data)
        counts["source_text_files" if is_text else "source_opaque_files"] += 1
        counts["source_review_matches"] += findings
    return counts


def write_source_zip(path, files):
    validate_paths(files)
    with ZipFile(path, "x", compression=ZIP_DEFLATED) as archive:
        for name, (mode, data) in sorted(files.items()):
            entry = ZipInfo(name, date_time=ZIP_DATE)
            entry.create_system = 3
            entry.external_attr = mode << 16
            entry.compress_type = ZIP_DEFLATED
            archive.writestr(entry, data)


def read_at(source, offset, count):
    source.seek(offset)
    data = source.read(count)
    require(len(data) == count, "invalid-source-archive")
    return data


def zip_end(source):
    size = os.fstat(source.fileno()).st_size
    require(ZIP_END.size <= size <= MAX_SOURCE + MAX_FILES * 1024, "invalid-source-archive")
    end = size - ZIP_END.size
    signature, disk, central_disk, disk_count, count, central_size, central, comment_size = (
        ZIP_END.unpack(read_at(source, end, ZIP_END.size))
    )
    require(signature == b"PK\x05\x06" and not any((disk, central_disk, comment_size)) and
            disk_count == count and 0 < count <= MAX_FILES and
            0 < central < end and central + central_size == end, "invalid-source-archive")
    return central, end, count


def zip_member(source, entry, local_at, central_at, central_start, central_end):
    # Match the writer's header layout. Compressed bytes can vary across zlib
    # versions, but they must contain exactly one complete DEFLATE stream.
    code = "invalid-source-archive"
    mode = entry.external_attr >> 16
    name = entry.filename.encode("ascii")
    require(entry.header_offset == local_at and entry.orig_filename == entry.filename and
            mode in (0o100644, 0o100755) and entry.file_size <= MAX_FILE and
            0 < entry.compress_size <= MAX_FILE + 64 * 1024, code)
    fields = (0, ZIP_DEFLATED, 0, ZIP_DOS_DATE, entry.CRC, entry.compress_size,
              entry.file_size, len(name), 0)
    local = ZIP_LOCAL.pack(b"PK\x03\x04", ZIP_FILE_VERSION, *fields) + name
    central = ZIP_CENTRAL.pack(b"PK\x01\x02", (3 << 8) | ZIP_FILE_VERSION, ZIP_FILE_VERSION,
                               *fields, 0, 0, 0, mode << 16, local_at) + name
    payload = local_at + len(local)
    local_next, central_next = payload + entry.compress_size, central_at + len(central)
    require(local_next <= central_start and central_next <= central_end and
            read_at(source, local_at, len(local)) == local and
            read_at(source, central_at, len(central)) == central, code)
    decoder = zlib.decompressobj(-zlib.MAX_WBITS)
    data = decoder.decompress(read_at(source, payload, entry.compress_size), entry.file_size + 1)
    require(len(data) == entry.file_size and decoder.eof and not decoder.unused_data and
            not decoder.unconsumed_tail and zlib.crc32(data) == entry.CRC, code)
    return mode, data, local_next, central_next


def verify_source_zip(path, manifest):
    try:
        with read_regular(path) as source:
            central_start, end, count = zip_end(source)
            with ZipFile(source) as archive:
                entries = archive.infolist()
            names = [entry.filename for entry in entries]
            require(len(entries) == count and names == sorted(names), "invalid-source-archive")
            validate_paths(names)
            require(sum(entry.file_size for entry in entries) <= MAX_SOURCE, "source-size")
            files = {}
            local_at, central_at = 0, central_start
            for entry in entries:
                mode, data, local_at, central_at = zip_member(
                    source, entry, local_at, central_at, central_start, end,
                )
                files[entry.filename] = (mode, data)
            require(local_at == central_start and central_at == end, "invalid-source-archive")
    except (BadZipFile, RuntimeError, NotImplementedError, EOFError, OSError, struct.error, zlib.error) as error:
        raise ReleaseError("invalid-source-archive") from error
    records = [record(name, mode, data) for name, (mode, data) in files.items()]
    require(digests(records) == (manifest["source_sha256"], manifest["web_sha256"]),
            "source-archive-digest")
    counts = audit_source(files)
    require(all(manifest["audit"][key] == count for key, count in counts.items()), "source-archive-audit")


def verify_pe(path):
    with read_regular(path) as source:
        header = source.read(64)
        require(len(header) == 64 and header[:2] == b"MZ", "invalid-portable")
        offset = int.from_bytes(header[60:64], "little")
        require(64 <= offset <= 1024**2, "invalid-portable")
        source.seek(offset)
        # The portable launcher may be x86 even with an x64 Electron payload.
        require(source.read(4) == b"PE\x00\x00", "invalid-portable")


def inspect_asar(path, required, files):
    """Read the Electron ASAR member index and compare tracked members."""
    with read_regular(path) as source:
        prefix = source.read(16)
        require(len(prefix) == 16, "invalid-asar")
        marker, header_size, _, length = struct.unpack("<4I", prefix)
        require(marker == 4 and 0 < length <= header_size - 8 <= MAX_FILE, "invalid-asar")
        header = parse_json(source.read(length), limit=MAX_FILE)
        root = header.get("files") if type(header) is dict else None
        require(type(root) is dict, "invalid-asar")
        queue = [("", root)]
        members = {}
        while queue:
            prefix, entries = queue.pop()
            for item, value in entries.items():
                safe_component(item)
                require(type(value) is dict, "invalid-asar")
                name = prefix + item
                if "files" in value:
                    require(set(value) == {"files"} and type(value["files"]) is dict,
                            "invalid-asar")
                    queue.append((name + "/", value["files"]))
                    continue
                require(name in required and name not in members, "asar-inventory")
                size, offset = value.get("size"), value.get("offset")
                require(type(size) is int and 0 < size <= MAX_FILE and
                        isinstance(offset, str) and offset.isascii() and offset.isdecimal() and
                        len(offset) <= 10 and not {"link", "unpacked"} & value.keys(), "invalid-asar")
                members[name] = (size, int(offset))
        require(set(members) == required, "asar-inventory")
        metadata_findings = 0
        for name, (size, offset) in members.items():
            source.seek(8 + header_size + offset)
            data = source.read(size)
            require(len(data) == size, "invalid-asar")
            if name == "package.json":
                package = parse_json(data, limit=MAX_FILE)
                tracked = parse_json(files[name][1], limit=MAX_FILE)
                require(type(package) is dict and
                        all(package.get(key) == tracked[key] for key in ("name", "version", "main")),
                        "asar-package")
                metadata_findings = text_findings(data.decode("utf-8"), name)
            else:
                require(data == files[name][1], "asar-file-digest")
        return metadata_findings


def audit_package(bundle, files, portable=None):
    required = {
        "package.json", "LICENSE", "THIRD_PARTY_NOTICES.md",
        *(name for name in files if re.fullmatch(r"desktop/(?:[^/]+\.cjs|inbox\.ico)", name)),
        *(name for name in SOURCE_NOTICES if name.startswith("licenses/")),
    }
    checked_stat(bundle, directory=True)
    seen = set()
    counts = {"package_text_files": 0, "package_opaque_files": 0, "package_review_matches": 0}
    pending = [bundle]
    backend = "resources/backend/"
    runtime = backend + "_internal/"
    python_library = runtime + "base_library.zip"
    while pending:
        directory = pending.pop()
        for path in directory.iterdir():
            name = path.relative_to(bundle).as_posix()
            safe_component(path.name)
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                checked_stat(path, directory=True)
                require(path.name.lower() not in FORBIDDEN_PARTS, "private-package-path")
                pending.append(path)
                continue
            info = checked_stat(path)
            certifi_bundle = name == _CERTIFI_CA_BUNDLE
            require(path.name.lower() not in FORBIDDEN_PARTS and not path.name.lower().startswith(".env")
                    and (path.suffix.lower() not in FORBIDDEN_SUFFIXES or name == python_library
                         or (certifi_bundle and info.st_size <= MAX_FILE)),
                    "private-package-path")
            seen.add(name)
            if name == _TCL_HTTP_MODULE:
                require(info.st_size <= MAX_FILE, "unrecognized-tcl-module")
            if info.st_size <= MAX_FILE:
                data = read_bytes(path, MAX_FILE)
                if certifi_bundle:
                    require(sha256(data).hexdigest() in _CERTIFI_CA_SHA256, "private-package-path")
                if name == _TCL_HTTP_MODULE and sha256(data).hexdigest() == _TCL_HTTP_SHA256:
                    is_text, findings = True, _review_findings(data.decode("utf-8-sig"), name)
                else:
                    is_text, findings = audit_bytes(name, data)
                    require(name != _TCL_HTTP_MODULE or is_text, "unrecognized-tcl-module")
            else:
                is_text, findings = False, 0
            counts["package_text_files" if is_text else "package_opaque_files"] += 1
            counts["package_review_matches"] += findings
            require(len(seen) <= MAX_FILES, "package-file-count")
    require({
        "Universal Inbox.exe", "LICENSE.electron.txt", "LICENSES.chromium.html", "resources/app.asar",
        backend + "universal-inbox-backend.exe", runtime + "runtime-notices/LICENSE.txt",
        python_library,
    } <= seen, "package-inventory")
    with read_regular(bundle / python_library) as stream, ZipFile(stream) as library:
        validate_paths(entry.filename for entry in library.infolist())
        require(all(entry.filename.endswith(".pyc") and not entry.flag_bits & 1 and
                    not stat.S_ISLNK(entry.external_attr >> 16) for entry in library.infolist()),
                "package-library-inventory")
    for prefix in ("fastapi-", "uvicorn-", "httpx-"):
        require(any(name.startswith(runtime + prefix) and ".dist-info/" in name and
                    "licen" in Path(name).name.lower() for name in seen), "runtime-notices")
    for subpath in (WEB, "src/universal_inbox/config/"):
        expected = {name.removeprefix("src/"): data for name, (_, data) in files.items()
                    if name.startswith(subpath)}
        require(expected, "package-inventory")
        package_names = {name.removeprefix(runtime) for name in seen
                         if name.startswith(runtime + subpath.removeprefix("src/"))}
        require(package_names == expected.keys(), "package-inventory")
        require(all(read_bytes(bundle / runtime / name, MAX_FILE) == data
                    for name, data in expected.items()), "package-file-digest")
    counts["package_review_matches"] += inspect_asar(bundle / "resources/app.asar", required, files)
    if portable is not None:
        verify_pe(portable)
        counts["package_opaque_files"] += 1
    return counts
