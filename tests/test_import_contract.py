from dataclasses import FrozenInstanceError, replace
from uuid import uuid4

import pytest

from universal_inbox.import_contract import (
    BinaryContent,
    CatalogCursor,
    CatalogSnapshot,
    ChecksumAlgorithm,
    DuplicateStatus,
    ImportChoice,
    ImportDecision,
    NativeDocument,
    ReportedChecksum,
    SourceCapabilities,
    SourceConnection,
    SourceItem,
    SourceRevision,
    plan_import,
)


DROPBOX = SourceConnection("fake-dropbox", "fixture")
DRIVE = SourceConnection("fake-drive", "fixture")
DIGEST = "a" * 64
PDF = "application/pdf"
TEXT = "text/plain"


class FakeDropbox:
    def __init__(self):
        self.rows = [
            {"id": "shared", "rev": "r1", "name": "Scan.pdf", "size": 64, "content_hash": DIGEST},
            {"id": "image", "rev": "r1", "name": "Image.png", "size": 128},
        ]

    def open_catalog(self):
        items = []
        for row in self.rows:
            checksum = None
            if "content_hash" in row:
                checksum = ReportedChecksum(
                    ChecksumAlgorithm.DROPBOX_CONTENT_HASH, row["content_hash"], DROPBOX
                )
            items.append(SourceItem(
                SourceRevision(DROPBOX, row["id"], row["rev"]), row["name"],
                BinaryContent(row["size"], checksum), etag="shared-tag",
            ))
        return CatalogSnapshot(DROPBOX, SourceCapabilities(download_binary=True), items)


class FakeDrive:
    def __init__(self):
        self.files = [
            ("shared", "r1", "Scan.pdf", {"size": 64, "sha256": DIGEST}),
            ("notes", "r3", "Notes", {"exports": [PDF, TEXT]}),
        ]

    def open_catalog(self):
        items = []
        for item_id, version, name, metadata in self.files:
            if "exports" in metadata:
                content = NativeDocument(metadata["exports"])
            else:
                checksum = ReportedChecksum(ChecksumAlgorithm.SHA256, metadata["sha256"], DRIVE)
                content = BinaryContent(metadata["size"], checksum)
            items.append(SourceItem(
                SourceRevision(DRIVE, item_id, version), name, content, etag="shared-tag",
            ))
        return CatalogSnapshot(
            DRIVE, SourceCapabilities(download_binary=True, export_media_types=[PDF]), items
        )


def test_two_adapters_share_catalog_and_plan():
    dropbox_adapter, drive_adapter = FakeDropbox(), FakeDrive()
    dropbox, drive = dropbox_adapter.open_catalog(), drive_adapter.open_catalog()
    dropbox_page, drive_page = dropbox.page(page_size=1), drive.page(page_size=1)
    dropbox_file, = dropbox_page.items
    drive_file, = drive_page.items
    assert dropbox_file.source != drive_file.source
    assert dropbox_file.source.item_id == drive_file.source.item_id
    assert dropbox_file.etag == drive_file.etag
    assert dropbox_file.content.checksum.digest == drive_file.content.checksum.digest

    dropbox_last = dropbox.page(dropbox_page.next_cursor, page_size=1)
    drive_last = drive.page(drive_page.next_cursor, page_size=1)
    assert dropbox_last.next_cursor is None
    assert drive_last.next_cursor is None
    decisions = [
        ImportDecision(dropbox_file.source, ImportChoice.TAKE, "scans/original.pdf"),
        ImportDecision(drive_file.source, ImportChoice.SKIP),
        ImportDecision(dropbox_last.items[0].source, ImportChoice.LATER),
        ImportDecision(drive_last.items[0].source, ImportChoice.TAKE, "notes.pdf", PDF),
    ]
    plan = plan_import([dropbox_adapter.open_catalog(), drive_adapter.open_catalog()], decisions)
    assert tuple(entry.decision for entry in plan) == tuple(decisions)
    assert all(entry.duplicate_status is DuplicateStatus.UNKNOWN for entry in plan)


def test_cursor_scope_replay_and_bounds():
    adapter = FakeDropbox()
    first = adapter.open_catalog()
    cursor = first.page(page_size=1).next_cursor
    next_page = first.page(cursor, page_size=2)
    assert next_page == first.page(cursor, page_size=1)
    assert next_page.items[0].source.item_id == "image"

    with pytest.raises(ValueError, match="cursor"):
        adapter.open_catalog().page(cursor)
    with pytest.raises(ValueError, match="cursor"):
        FakeDrive().open_catalog().page(cursor)
    with pytest.raises(ValueError, match="cursor"):
        first.page(replace(cursor, connection=DRIVE))
    with pytest.raises(ValueError, match="cursor"):
        first.page(replace(cursor, offset=2))
    with pytest.raises(ValueError, match="cursor"):
        first.page("1")
    with pytest.raises(ValueError, match="cursor"):
        CatalogCursor(DROPBOX, uuid4(), True)


@pytest.mark.parametrize("choice", list(ImportChoice))
def test_source_revision_changes_invalidate_every_decision(choice):
    adapter = FakeDropbox()
    snapshot = adapter.open_catalog()
    source = snapshot.page(page_size=1).items[0].source
    decision = ImportDecision(source, choice, "scan.pdf" if choice is ImportChoice.TAKE else None)

    adapter.rows[0]["rev"] = "r2"
    assert snapshot.page().items[0].source.revision == "r1"
    with pytest.raises(ValueError, match="stale or unknown"):
        plan_import([adapter.open_catalog(), FakeDrive().open_catalog()], [decision])

    current = adapter.open_catalog()
    updated = replace(decision, source=current.items[0].source)
    assert plan_import([current], [updated])[0].decision == updated
    with pytest.raises(ValueError, match="multiple decisions"):
        plan_import([current], [updated, updated])
    with pytest.raises(ValueError, match="multiple catalogs"):
        plan_import([snapshot, current], [updated])

    del adapter.rows[0]
    with pytest.raises(ValueError, match="stale or unknown"):
        plan_import([adapter.open_catalog()], [updated])


@pytest.mark.parametrize(
    ("algorithm", "digest", "size", "expected"),
    [
        (ChecksumAlgorithm.SHA256, DIGEST.upper(), 64, DuplicateStatus.CANDIDATE),
        (ChecksumAlgorithm.SHA256, "b" * 64, 64, DuplicateStatus.UNKNOWN),
        (ChecksumAlgorithm.SHA256, DIGEST, 63, DuplicateStatus.UNKNOWN),
        (ChecksumAlgorithm.SHA256, DIGEST, None, DuplicateStatus.UNKNOWN),
        (ChecksumAlgorithm.DROPBOX_CONTENT_HASH, DIGEST, 64, DuplicateStatus.UNKNOWN),
    ],
)
def test_duplicate_hints_require_matching_algorithm_digest_and_length(algorithm, digest, size, expected):
    drive = FakeDrive().open_catalog()
    primary = drive.items[0]
    metadata = BinaryContent(size, ReportedChecksum(algorithm, digest, DROPBOX))
    other = SourceItem(
        SourceRevision(DROPBOX, primary.source.item_id, primary.source.revision),
        primary.name, metadata, etag=primary.etag,
    )
    decision = ImportDecision(primary.source, ImportChoice.TAKE, "take.pdf")
    assert plan_import([drive], [decision])[0].duplicate_status is DuplicateStatus.UNKNOWN
    catalogs = [drive, CatalogSnapshot(DROPBOX, SourceCapabilities(), [other])]
    assert plan_import(catalogs, [decision])[0].duplicate_status is expected


def test_export_requires_item_and_connection_support_and_binary_download_capability():
    drive = FakeDrive().open_catalog()
    binary, native = drive.items
    assert isinstance(native.content, NativeDocument)

    def take(snapshot, item, export=None):
        return plan_import([snapshot], [ImportDecision(item.source, ImportChoice.TAKE, "copy", export)])

    assert take(drive, native, PDF)[0].duplicate_status is DuplicateStatus.UNKNOWN
    with pytest.raises(ValueError, match="unsupported native document export"):
        take(drive, native)
    with pytest.raises(ValueError, match="unsupported native document export"):
        take(drive, native, TEXT)
    with pytest.raises(ValueError, match="unsupported native document export"):
        take(replace(drive, items=(replace(native, content=NativeDocument([TEXT])),)), native, PDF)
    with pytest.raises(ValueError, match="binary download"):
        take(drive, binary, PDF)
    with pytest.raises(ValueError, match="binary download"):
        take(replace(drive, capabilities=SourceCapabilities()), binary)
    with pytest.raises(ValueError, match="only take"):
        ImportDecision(native.source, ImportChoice.LATER, export_media_type=PDF)


def test_inputs_are_snapshotted_into_immutable_values():
    exports = [PDF]
    capabilities = SourceCapabilities(export_media_types=exports)
    native = NativeDocument(exports)
    exports.append(TEXT)
    assert capabilities.export_media_types == native.export_media_types == (PDF,)

    item = SourceItem(SourceRevision(DRIVE, "note", "r1"), "Note", native)
    items = [item]
    snapshot = CatalogSnapshot(DRIVE, capabilities, items)
    items.clear()
    assert snapshot.page().items == (item,)
    with pytest.raises(FrozenInstanceError):
        snapshot.items = ()

    decisions = [ImportDecision(item.source, ImportChoice.TAKE, "über/notes.pdf", PDF)]
    result = plan_import([snapshot], decisions)
    decisions.clear()
    assert result[0].decision.target_path == "über/notes.pdf"
    with pytest.raises(FrozenInstanceError):
        result[0].decision = None


@pytest.mark.parametrize(
    "path",
    [
        "../inbox.pdf", "/inbox.pdf", "nested/../inbox.pdf", "./inbox.pdf", "nested//inbox.pdf",
        "nested/", r"\inbox.pdf", r"C:\inbox.pdf", "C:inbox.pdf", "nested/file:stream",
        "folder/NUL.txt", "COM¹.txt", "space /doc", "tail./doc", "control\u202efile",
        "surrogate\ud800", "ä" * 128, True,
    ],
)
def test_unsafe_target_paths_are_rejected(path):
    source = SourceRevision(DRIVE, "doc", "r1")
    with pytest.raises(ValueError, match="target path"):
        ImportDecision(source, ImportChoice.TAKE, path)


def test_malformed_scalar_and_catalog_values_are_rejected():
    snapshot = FakeDrive().open_catalog()
    item = snapshot.items[0]

    class StringSubclass(str):
        pass

    bad_values = [
        lambda: SourceConnection(StringSubclass("fake"), "fixture"),
        lambda: SourceConnection("fake", "x" * 257),
        lambda: SourceRevision(DRIVE, "", "r1"),
        lambda: SourceRevision(DRIVE, "doc", "r1\n"),
        lambda: replace(item, name="line\u0085name"),
        lambda: replace(item, etag="\0"),
        lambda: BinaryContent(True),
        lambda: BinaryContent(-1),
        lambda: BinaryContent(1 << 63),
        lambda: BinaryContent(float("inf")),
        lambda: BinaryContent(float("nan")),
        lambda: SourceCapabilities(download_binary=1),
        lambda: snapshot.page(page_size=True),
        lambda: snapshot.page(page_size=201),
        lambda: NativeDocument("application/pdf"),
        lambda: NativeDocument([PDF, PDF]),
        lambda: NativeDocument(["application/pdf; format=extended"]),
        lambda: ReportedChecksum("sha256", DIGEST, DRIVE),
        lambda: ReportedChecksum(ChecksumAlgorithm.SHA256, DIGEST[:-1], DRIVE),
        lambda: replace(item, content=BinaryContent(64, ReportedChecksum(ChecksumAlgorithm.SHA256, DIGEST, DROPBOX))),
        lambda: CatalogSnapshot(DROPBOX, snapshot.capabilities, [item]),
        lambda: CatalogSnapshot(DRIVE, snapshot.capabilities, [item, replace(item, source=replace(item.source, revision="r2"))]),
        lambda: ImportDecision(item.source, "skip"),
    ]
    for construct in bad_values:
        with pytest.raises(ValueError):
            construct()
