"""Bounded read-only access to a configured Nextcloud WebDAV origin."""

from asyncio import timeout
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from urllib.parse import quote, unquote, urlsplit
import xml.etree.ElementTree as ET

import httpx

from .import_catalog import CatalogStatus
from .import_contract import (
    BinaryContent, CatalogSnapshot, SourceCapabilities, SourceConnection, SourceItem, SourceRevision, _text,
)


NEXTCLOUD = "nextcloud"
MAX_ENTRIES = 10_000
MAX_XML_BYTES = 16 * 1024 * 1024
MAX_PREVIEW_BYTES = 8 * 1024 * 1024
MAX_TEXT_PREVIEW_BYTES = 128 * 1024
MAX_SAFE_INTEGER = (1 << 53) - 1
REQUEST_DEADLINE = 15
_ORIGIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.IGNORECASE | re.ASCII)
_ENCODED = re.compile(r"%[0-9a-fA-F]{2}")
_BAD_PERCENT = re.compile(r"%(?![0-9a-fA-F]{2})")
_HTTP_STATUS = re.compile(r"HTTP/[0-9.]+ ([1-5][0-9]{2})(?: [^\r\n]*)?")
_ETAG = re.compile(r'"[!#-~]{0,254}"')
_DAV = "{DAV:}"
_DAV_PREFIX = ("remote.php", "dav")
_PRINCIPAL_PREFIX = (*_DAV_PREFIX, "principals", "users")
_FILES_PREFIX = (*_DAV_PREFIX, "files")
_FILE_ID = "{http://owncloud.org/ns}fileid"
_PRINCIPAL_BODY = b'<d:propfind xmlns:d="DAV:"><d:prop><d:current-user-principal/></d:prop></d:propfind>'
_LIST_BODY = (
    b'<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:prop><d:resourcetype/>'
    b'<d:getcontentlength/><d:getetag/><d:getlastmodified/><d:getcontenttype/><oc:fileid/>'
    b'</d:prop></d:propfind>'
)
_BINARY = SourceCapabilities(download_binary=True)
_TEXT_SUFFIXES = frozenset("txt md markdown csv tsv json xml eml ics vcf".split())
_BINARY_SUFFIXES = frozenset("pdf png jpg jpeg gif webp bmp avif".split())


class NextcloudProblem(Exception):
    """A fixed, safe error with no details from the provider."""

    def __init__(self, code, status):
        self.code = code
        self.status = status


def _incomplete():
    return NextcloudProblem("import_nextcloud_incomplete", 502)


def validate_host(host):
    """Accept an ASCII DNS host and no other URL or authority inputs."""
    if type(host) is not str or not 1 <= len(host) <= 253:
        raise ValueError("invalid Nextcloud host")
    labels = host.split(".")
    if len(labels) < 2 or not all(_ORIGIN_LABEL.fullmatch(label) for label in labels) or not labels[-1][0].isalpha():
        raise ValueError("invalid Nextcloud host")
    return host.lower()


def valid_credentials(username, password):
    try:
        _text(username, "username")
        _text(password, "app password", 512)
        return ":" not in username
    except ValueError:
        return False


def _digest(*parts):
    payload = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return sha256(payload).hexdigest()


def _component(text):
    _text(text, "DAV path component")
    if text in (".", "..") or "/" in text or "\\" in text or _ENCODED.search(text):
        raise ValueError("invalid DAV component")
    if len(text.encode("utf-8")) > 255:
        raise ValueError("DAV component limit")
    return text


def _href(text, host):
    if not text or len(text) > 8192 or any(not 33 <= ord(c) <= 126 for c in text) or "\\" in text:
        raise ValueError("invalid DAV href")
    parts = urlsplit(text)
    authority = parts.netloc.lower()
    if parts.scheme or authority:
        if parts.scheme != "https" or authority not in (host, host + ":443"):
            raise ValueError("DAV href outside the configured origin")
    if "?" in text or "#" in text or not parts.path.startswith("/") or _BAD_PERCENT.search(parts.path):
        raise ValueError("invalid DAV href")
    segments = parts.path[1:].removesuffix("/").split("/")
    return tuple(_component(unquote(segment, encoding="utf-8", errors="strict")) for segment in segments)


def _uri(parts, *, collection=False):
    return "/" + "/".join(quote(part, safe="") for part in parts) + ("/" if collection else "")


class _BoundedXML(ET.TreeBuilder):
    def __init__(self):
        super().__init__()
        self.depth = self.nodes = 0

    def start(self, tag, attrs):
        self.depth += 1
        self.nodes += 1
        if self.depth > 16 or self.nodes > 18 * (MAX_ENTRIES + 1):
            raise ValueError("WebDAV XML limit")
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)

    def doctype(self, _name, _public, _system):
        raise ValueError("WebDAV document type is prohibited")


def _responses(body):
    try:
        tree = ET.fromstring(body, parser=ET.XMLParser(target=_BoundedXML()))
    except LookupError:
        raise ValueError("unrecognized DAV XML encoding") from None
    if tree.tag != _DAV + "multistatus" or any(
        child.tag not in (_DAV + "response", _DAV + "responsedescription") for child in tree
    ):
        raise ValueError("invalid DAV multistatus")
    rows = tree.findall(_DAV + "response")
    if not 1 <= len(rows) <= MAX_ENTRIES + 1:
        raise ValueError("WebDAV entry limit")
    return rows


def _one(parent, tag, *, optional=False):
    nodes = parent.findall(tag)
    if not nodes and optional:
        return None
    if len(nodes) != 1:
        raise ValueError("invalid DAV element")
    return nodes[0]


def _leaf(node):
    if len(node):
        raise ValueError("invalid DAV value")
    return node.text or ""


def _status(node):
    match = _HTTP_STATUS.fullmatch(_leaf(node))
    if match is None:
        raise ValueError("invalid DAV status")
    return int(match[1])


def _props(row):
    direct_status = _one(row, _DAV + "status", optional=True)
    propstats = row.findall(_DAV + "propstat")
    if direct_status is not None:
        if propstats:
            raise ValueError("conflicting DAV status")
        return _status(direct_status), {}
    if not propstats:
        raise ValueError("missing WebDAV properties")
    successes = {}
    for propstat in propstats:
        properties = _one(propstat, _DAV + "prop")
        if _status(_one(propstat, _DAV + "status")) == 200:
            for node in properties:
                if node.tag in successes:
                    raise ValueError("duplicate WebDAV property")
                successes[node.tag] = node
    return 200, successes


def _is_collection(properties):
    node = properties.get(_DAV + "resourcetype")
    if node is None or (node.text or "").strip():
        raise ValueError("missing DAV resource type")
    if len(node) and [child.tag for child in node] != [_DAV + "collection"]:
        raise ValueError("unknown DAV resource type")
    return bool(len(node))


def _optional_text(properties, tag):
    if tag not in properties:
        return None
    value = _leaf(properties[tag])
    _text(value, "DAV metadata")
    return value


def _item(connection, parts, properties):
    etag = _optional_text(properties, _DAV + "getetag")
    if etag is None or not _ETAG.fullmatch(etag):
        raise ValueError("missing strong ETag")
    length = _optional_text(properties, _DAV + "getcontentlength")
    if length is None or not re.fullmatch(r"[0-9]{1,16}", length):
        raise ValueError("missing DAV size")
    length = int(length)
    if length > MAX_SAFE_INTEGER:
        raise ValueError("DAV size limit")
    name = "/".join(parts)
    source = SourceRevision(connection, _digest(parts), _digest(
        parts, etag, length, _optional_text(properties, _DAV + "getlastmodified"),
        _optional_text(properties, _DAV + "getcontenttype"), _optional_text(properties, _FILE_ID),
    ))
    return SourceItem(source, name, BinaryContent(length), etag)


def preview_limit(item):
    suffix = item.name.rpartition(".")[2].lower()
    if suffix in _TEXT_SUFFIXES:
        return MAX_TEXT_PREVIEW_BYTES
    return MAX_PREVIEW_BYTES if suffix in _BINARY_SUFFIXES else 0


def can_preview(item):
    return bool(type(item.content) is BinaryContent and item.etag and _ETAG.fullmatch(item.etag) and item.content.byte_length is not None
                and 0 < item.content.byte_length <= preview_limit(item))


@dataclass(frozen=True, slots=True)
class FolderListing:
    status: CatalogStatus
    folders: tuple[tuple[str, ...], ...] = ()
    snapshot: CatalogSnapshot | None = None
    file_count: int = 0


class NextcloudImport:
    def __init__(self, host, *, transport=None):
        self.host = validate_host(host)
        self._origin = "https://" + self.host
        self._transport = transport
        self._auth = None
        self._account = None

    @property
    def origin(self):
        return self._origin

    @property
    def connected(self):
        return self._account is not None

    def close(self):
        self._account = self._auth = None

    async def _request(self, auth, method, parts, *, collection, limit, headers, content=None, expected_item=None):
        if method not in ("PROPFIND", "GET"):
            raise ValueError("disallowed WebDAV method")
        url = self._origin + _uri(parts, collection=collection)
        try:
            async with timeout(REQUEST_DEADLINE), httpx.AsyncClient(
                auth=auth, trust_env=False, follow_redirects=False, timeout=5.0,
                transport=self._transport, headers={"Accept-Encoding": "identity"},
                limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
            ) as client:
                async with client.stream(method, url, headers=headers, content=content) as response:
                    if response.status_code == 401 and self.connected:
                        self.close()
                        raise NextcloudProblem("import_nextcloud_disconnected", 409)
                    if response.status_code in (401, 403):
                        raise NextcloudProblem("import_nextcloud_access_denied", 403)
                    if expected_item is not None and response.status_code in (404, 410, 412):
                        raise NextcloudProblem("import_conflict", 409)
                    if response.status_code != (207 if method == "PROPFIND" else 200):
                        raise NextcloudProblem("import_nextcloud_unavailable", 502)
                    if response.headers.get_list("content-encoding") not in ([], ["identity"]):
                        raise _incomplete()
                    declared = response.headers.get_list("content-length")
                    if declared and (len(declared) != 1 or not re.fullmatch(r"[0-9]{1,16}", declared[0])):
                        raise _incomplete()
                    length = int(declared[0]) if declared else None
                    if length is not None and length > limit:
                        raise _incomplete()
                    if expected_item is not None:
                        if response.headers.get_list("etag") != [expected_item.etag]:
                            raise NextcloudProblem("import_conflict", 409)
                        if length is not None and length != expected_item.content.byte_length:
                            raise NextcloudProblem("import_conflict", 409)
                    data = bytearray()
                    async for packet in response.aiter_raw():
                        if len(data) + len(packet) > limit:
                            raise _incomplete()
                        data.extend(packet)
                    if length is not None and len(data) != length:
                        raise _incomplete()
                    if expected_item is not None and len(data) != expected_item.content.byte_length:
                        raise NextcloudProblem("import_conflict", 409)
                    return bytes(data)
        except (TimeoutError, httpx.HTTPError, OSError, ValueError):
            raise NextcloudProblem("import_nextcloud_unavailable", 502) from None

    async def connect(self, username, password):
        if not valid_credentials(username, password):
            raise NextcloudProblem("invalid_request", 400)
        self.close()
        auth = httpx.BasicAuth(username, password)
        body = await self._request(
            auth, "PROPFIND", _DAV_PREFIX, collection=True, limit=64 * 1024,
            headers={"Content-Type": "application/xml; charset=utf-8", "Depth": "0"}, content=_PRINCIPAL_BODY,
        )
        try:
            (row,) = _responses(body)
            if _href(_leaf(_one(row, _DAV + "href")), self.host) != _DAV_PREFIX:
                raise ValueError("unexpected principal response scope")
            code, props = _props(row)
            principal = props.get(_DAV + "current-user-principal")
            if code != 200 or principal is None:
                raise ValueError("missing authenticated principal")
            account = _href(_leaf(_one(principal, _DAV + "href")), self.host)
            if len(account) != len(_PRINCIPAL_PREFIX) + 1 or account[:-1] != _PRINCIPAL_PREFIX:
                raise ValueError("unexpected principal namespace")
        except (ValueError, ET.ParseError):
            raise _incomplete() from None
        self._account, self._auth = account[-1], auth

    def connection(self, path):
        if not self.connected:
            raise NextcloudProblem("import_nextcloud_disconnected", 409)
        return SourceConnection(NEXTCLOUD, _digest(self._origin, self._account, path)[:32])

    async def list_folder(self, path):
        connection = self.connection(path)
        root = (*_FILES_PREFIX, self._account)
        requested = (*root, *path)
        try:
            body = await self._request(
                self._auth, "PROPFIND", requested, collection=True, limit=MAX_XML_BYTES,
                headers={"Content-Type": "application/xml; charset=utf-8", "Depth": "1"}, content=_LIST_BODY,
            )
            rows = _responses(body)
            seen = set()
            folders, items = [], []
            status = CatalogStatus.AVAILABLE
            file_count = 0
            total_bytes = 0
            for row in rows:
                text = _leaf(_one(row, _DAV + "href"))
                href = _href(text, self.host)
                if href in seen or href[:len(requested)] != requested or len(href) > len(requested) + 1:
                    raise ValueError("WebDAV result outside its requested scope")
                seen.add(href)
                code, properties = _props(row)
                if href == requested:
                    if code in (401, 403):
                        return FolderListing(CatalogStatus.ACCESS_DENIED)
                    if code != 200 or not _is_collection(properties):
                        raise ValueError("WebDAV collection not confirmed")
                    continue
                relative = href[len(root):]
                if code in (401, 403) and text.endswith("/"):
                    folders.append(relative)
                    status = CatalogStatus.INCOMPLETE
                    continue
                try:
                    if code != 200:
                        raise ValueError("WebDAV child properties unavailable")
                    if _is_collection(properties):
                        folders.append(relative)
                    else:
                        file_count += 1
                        item = _item(connection, relative, properties)
                        total_bytes += item.content.byte_length
                        if total_bytes > MAX_SAFE_INTEGER:
                            raise ValueError("DAV aggregate size limit")
                        items.append(item)
                except ValueError:
                    status = CatalogStatus.INCOMPLETE
            if requested not in seen:
                raise ValueError("missing WebDAV collection")
            folders.sort(key=lambda value: (value[-1].casefold(), value[-1]))
            items.sort(key=lambda value: (value.name.casefold(), value.name))
            snapshot = CatalogSnapshot(connection, _BINARY, items) if status is CatalogStatus.AVAILABLE else None
            return FolderListing(status, tuple(folders), snapshot, file_count)
        except NextcloudProblem as problem:
            if problem.code == "import_nextcloud_disconnected":
                raise
            status = {
                "import_nextcloud_access_denied": CatalogStatus.ACCESS_DENIED,
                "import_nextcloud_incomplete": CatalogStatus.INCOMPLETE,
            }.get(problem.code, CatalogStatus.UNAVAILABLE)
            return FolderListing(status)
        except (ValueError, ET.ParseError):
            return FolderListing(CatalogStatus.INCOMPLETE)

    async def preview(self, item):
        parts = tuple(_component(part) for part in item.name.split("/"))
        if self.connection(parts[:-1]) != item.source.connection or not can_preview(item):
            raise NextcloudProblem("not_found", 404)
        return await self._request(
            self._auth, "GET", (*_FILES_PREFIX, self._account, *parts), collection=False,
            limit=item.content.byte_length, headers={"If-Match": item.etag}, expected_item=item,
        )
