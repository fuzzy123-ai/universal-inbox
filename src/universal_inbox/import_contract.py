"""Immutable metadata and offline planning for import sources."""

from collections import Counter
from dataclasses import dataclass, field
from enum import Enum
import re
from typing import Protocol
from unicodedata import category
from uuid import UUID, uuid4


_MAX_ITEMS = 10_000
_MAX_CATALOGS = 32
_MAX_PAGE_SIZE = 200
_MAX_EXPORTS = 32
_MAX_BYTE_LENGTH = (1 << 63) - 1
_CONTROL_CATEGORIES = {"Cc", "Cf", "Cs", "Zl", "Zp"}
_MEDIA_TYPE = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*")
_RESERVED_STEM = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]")


def _text(value, label, maximum=256):
    if type(value) is not str or not 1 <= len(value) <= maximum or not value.strip():
        raise ValueError(f"invalid {label}")
    if any(category(character) in _CONTROL_CATEGORIES for character in value):
        raise ValueError(f"invalid {label}")


def _integer(value, label, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"invalid {label}")


def _require_type(value, expected, label):
    if type(value) is not expected:
        raise ValueError(f"invalid {label}")


def _sequence(values, maximum, label):
    if type(values) not in (list, tuple):
        raise ValueError(f"invalid {label}")
    snapshot = tuple(values[:maximum + 1])
    if len(snapshot) > maximum:
        raise ValueError(f"invalid {label}")
    return snapshot


def _media_type(value):
    _text(value, "media type", 127)
    if not _MEDIA_TYPE.fullmatch(value):
        raise ValueError("invalid media type")


def _exports(values):
    values = _sequence(values, _MAX_EXPORTS, "export media types")
    for value in values:
        _media_type(value)
    if len(set(values)) != len(values):
        raise ValueError("duplicate export media type")
    return values


def _target_path(value):
    _text(value, "target path", 1024)
    if any(character in value for character in '\\:<>"|?*'):
        raise ValueError("invalid target path")
    for part in value.split("/"):
        if not part or part in (".", "..") or part.endswith((" ", ".")):
            raise ValueError("invalid target path")
        if len(part.encode("utf-8")) > 255:
            raise ValueError("invalid target path")
        if _RESERVED_STEM.fullmatch(part.split(".", 1)[0].rstrip(" ").upper()):
            raise ValueError("invalid target path")


@dataclass(frozen=True, slots=True)
class SourceConnection:
    provider: str
    connection_id: str

    def __post_init__(self):
        _text(self.provider, "provider", 64)
        _text(self.connection_id, "connection ID")


@dataclass(frozen=True, slots=True)
class SourceRevision:
    connection: SourceConnection
    item_id: str
    revision: str

    def __post_init__(self):
        _require_type(self.connection, SourceConnection, "connection")
        _text(self.item_id, "source item ID")
        _text(self.revision, "source revision")


class ChecksumAlgorithm(Enum):
    MD5 = "md5"
    SHA1 = "sha1"
    SHA256 = "sha256"
    DROPBOX_CONTENT_HASH = "dropbox-content-hash"


_DIGEST_LENGTHS = {
    ChecksumAlgorithm.MD5: 32,
    ChecksumAlgorithm.SHA1: 40,
    ChecksumAlgorithm.SHA256: 64,
    ChecksumAlgorithm.DROPBOX_CONTENT_HASH: 64,
}


@dataclass(frozen=True, slots=True)
class ReportedChecksum:
    algorithm: ChecksumAlgorithm
    digest: str
    reported_by: SourceConnection

    def __post_init__(self):
        _require_type(self.algorithm, ChecksumAlgorithm, "checksum algorithm")
        _require_type(self.reported_by, SourceConnection, "checksum provenance")
        _text(self.digest, "checksum digest", 64)
        if len(self.digest) != _DIGEST_LENGTHS[self.algorithm] or not re.fullmatch(
            r"[0-9a-fA-F]+", self.digest
        ):
            raise ValueError("invalid checksum digest")
        object.__setattr__(self, "digest", self.digest.lower())


@dataclass(frozen=True, slots=True)
class SourceCapabilities:
    download_binary: bool = False
    export_media_types: tuple[str, ...] = ()

    def __post_init__(self):
        _require_type(self.download_binary, bool, "binary download capability")
        object.__setattr__(self, "export_media_types", _exports(self.export_media_types))


@dataclass(frozen=True, slots=True)
class BinaryContent:
    byte_length: int | None = None
    checksum: ReportedChecksum | None = None

    def __post_init__(self):
        if self.byte_length is not None:
            _integer(self.byte_length, "byte length", 0, _MAX_BYTE_LENGTH)
        if self.checksum is not None:
            _require_type(self.checksum, ReportedChecksum, "checksum")


@dataclass(frozen=True, slots=True)
class NativeDocument:
    export_media_types: tuple[str, ...] = ()

    def __post_init__(self):
        object.__setattr__(self, "export_media_types", _exports(self.export_media_types))


@dataclass(frozen=True, slots=True)
class SourceItem:
    source: SourceRevision
    name: str
    content: BinaryContent | NativeDocument
    etag: str | None = None

    def __post_init__(self):
        _require_type(self.source, SourceRevision, "source revision")
        _text(self.name, "source name", 1024)
        if self.etag is not None:
            _text(self.etag, "ETag")
        if type(self.content) not in (BinaryContent, NativeDocument):
            raise ValueError("invalid source content")
        if type(self.content) is BinaryContent and self.content.checksum is not None:
            if self.content.checksum.reported_by != self.source.connection:
                raise ValueError("checksum provenance does not match source connection")


@dataclass(frozen=True, slots=True)
class CatalogCursor:
    connection: SourceConnection
    snapshot_id: UUID
    offset: int

    def __post_init__(self):
        _require_type(self.connection, SourceConnection, "cursor connection")
        _require_type(self.snapshot_id, UUID, "cursor snapshot")
        _integer(self.offset, "cursor offset", 1, _MAX_ITEMS - 1)


@dataclass(frozen=True, slots=True)
class CatalogPage:
    items: tuple[SourceItem, ...]
    next_cursor: CatalogCursor | None

    def __post_init__(self):
        items = _sequence(self.items, _MAX_PAGE_SIZE, "page items")
        for item in items:
            _require_type(item, SourceItem, "page item")
        if self.next_cursor is not None:
            _require_type(self.next_cursor, CatalogCursor, "next cursor")
        object.__setattr__(self, "items", items)


@dataclass(frozen=True, slots=True)
class CatalogSnapshot:
    connection: SourceConnection
    capabilities: SourceCapabilities
    items: tuple[SourceItem, ...]
    snapshot_id: UUID = field(default_factory=uuid4, init=False)

    def __post_init__(self):
        _require_type(self.connection, SourceConnection, "catalog connection")
        _require_type(self.capabilities, SourceCapabilities, "source capabilities")
        items = _sequence(self.items, _MAX_ITEMS, "catalog items")
        item_ids = set()
        for item in items:
            _require_type(item, SourceItem, "source item")
            if item.source.connection != self.connection:
                raise ValueError("source item does not match catalog connection")
            if item.source.item_id in item_ids:
                raise ValueError("multiple entries for the same catalog item")
            item_ids.add(item.source.item_id)
        object.__setattr__(self, "items", items)

    def page(self, cursor: CatalogCursor | None = None, *, page_size: int = 50) -> CatalogPage:
        _integer(page_size, "page size", 1, _MAX_PAGE_SIZE)
        offset = 0
        if cursor is not None:
            _require_type(cursor, CatalogCursor, "cursor")
            if cursor.connection != self.connection or cursor.snapshot_id != self.snapshot_id:
                raise ValueError("cursor does not match catalog snapshot")
            if cursor.offset >= len(self.items):
                raise ValueError("cursor exceeds catalog bounds")
            offset = cursor.offset

        end = offset + page_size
        next_cursor = None
        if end < len(self.items):
            next_cursor = CatalogCursor(self.connection, self.snapshot_id, end)
        return CatalogPage(self.items[offset:end], next_cursor)


class CatalogSource(Protocol):
    def open_catalog(self) -> CatalogSnapshot:
        """Return the connection's current normalized catalog."""


class ImportChoice(Enum):
    TAKE = "take"
    SKIP = "skip"
    LATER = "later"


@dataclass(frozen=True, slots=True)
class ImportDecision:
    source: SourceRevision
    choice: ImportChoice
    target_path: str | None = None
    export_media_type: str | None = None

    def __post_init__(self):
        _require_type(self.source, SourceRevision, "decision source revision")
        _require_type(self.choice, ImportChoice, "import choice")
        if self.choice is ImportChoice.TAKE:
            _target_path(self.target_path)
            if self.export_media_type is not None:
                _media_type(self.export_media_type)
        elif self.target_path is not None or self.export_media_type is not None:
            raise ValueError("only take decisions can specify a target or export")


class DuplicateStatus(Enum):
    UNKNOWN = "unknown"
    CANDIDATE = "candidate_duplicate"


@dataclass(frozen=True, slots=True)
class ImportPlanEntry:
    decision: ImportDecision
    duplicate_status: DuplicateStatus

    def __post_init__(self):
        _require_type(self.decision, ImportDecision, "plan decision")
        _require_type(self.duplicate_status, DuplicateStatus, "duplicate status")
        if self.duplicate_status is DuplicateStatus.CANDIDATE:
            if self.decision.choice is not ImportChoice.TAKE or self.decision.export_media_type is not None:
                raise ValueError("duplicate candidates require a take decision for binary content")


def _checksum_key(item):
    content = item.content
    if type(content) is BinaryContent and content.byte_length is not None and content.checksum is not None:
        return content.checksum.algorithm, content.checksum.digest, content.byte_length
    return None


def _require_supported_take(decision, item, capabilities):
    export = decision.export_media_type
    if type(item.content) is BinaryContent:
        if not capabilities.download_binary or export is not None:
            raise ValueError("binary download is unavailable or an export was requested")
    elif export not in item.content.export_media_types or export not in capabilities.export_media_types:
        raise ValueError("unsupported native document export")


def plan_import(
    catalogs: tuple[CatalogSnapshot, ...] | list[CatalogSnapshot],
    decisions: tuple[ImportDecision, ...] | list[ImportDecision],
) -> tuple[ImportPlanEntry, ...]:
    """Validate decisions against current snapshots and surface metadata hints."""
    catalogs = _sequence(catalogs, _MAX_CATALOGS, "catalogs")
    decisions = _sequence(decisions, _MAX_ITEMS, "decisions")
    capabilities = {}
    current_items = {}
    for catalog in catalogs:
        _require_type(catalog, CatalogSnapshot, "catalog snapshot")
        if catalog.connection in capabilities:
            raise ValueError("multiple catalogs for the same connection")
        capabilities[catalog.connection] = catalog.capabilities
        current_items.update((item.source, item) for item in catalog.items)

    checksum_counts = Counter(
        key for item in current_items.values() if (key := _checksum_key(item)) is not None
    )
    entries = []
    seen = set()
    for decision in decisions:
        _require_type(decision, ImportDecision, "import decision")
        item = current_items.get(decision.source)
        if item is None:
            raise ValueError("stale or unknown source revision")
        if decision.source in seen:
            raise ValueError("multiple decisions for the same source revision")
        seen.add(decision.source)

        status = DuplicateStatus.UNKNOWN
        if decision.choice is ImportChoice.TAKE:
            _require_supported_take(decision, item, capabilities[decision.source.connection])
            if checksum_counts[_checksum_key(item)] > 1:
                status = DuplicateStatus.CANDIDATE
        entries.append(ImportPlanEntry(decision, status))
    return tuple(entries)
