import json
import sqlite3

import pytest

from universal_inbox import import_catalog
from universal_inbox.import_catalog import CatalogStatus, ImportCatalog, SavedDecision
from universal_inbox.import_contract import (
    BinaryContent,
    CatalogSnapshot,
    ChecksumAlgorithm,
    ImportChoice,
    ImportDecision,
    NativeDocument,
    ReportedChecksum,
    SourceCapabilities,
    SourceConnection,
    SourceItem,
    SourceRevision,
)


FILES = SourceConnection("synthetic-files", "fixture")
DOCS = SourceConnection("synthetic-docs", "fixture")
PDF = "application/pdf"
DB_NAME = "import-catalog.sqlite3"


class SyntheticFiles:
    def open_catalog(self, revision="r1"):
        checksum = ReportedChecksum(ChecksumAlgorithm.SHA256, "a" * 64, FILES)
        return CatalogSnapshot(FILES, SourceCapabilities(True), [
            SourceItem(SourceRevision(FILES, "shared", revision), "Scan.pdf", BinaryContent(8, checksum), "tag"),
            SourceItem(SourceRevision(FILES, "next", "r1"), "Next.pdf", BinaryContent()),
        ])


class SyntheticDocs:
    def open_catalog(self):
        return CatalogSnapshot(DOCS, SourceCapabilities(export_media_types=[PDF]), [
            SourceItem(SourceRevision(DOCS, "shared", "r1"), "Notes", NativeDocument([PDF])),
        ])


def test_two_providers_keep_cursor_and_choices_across_reopen(tmp_path):
    files = SyntheticFiles().open_catalog()
    docs = SyntheticDocs().open_catalog()
    store = ImportCatalog(tmp_path)
    publication = store.publish(files)
    store.publish(docs)
    first = store.browse(FILES, page_size=1)
    assert first.status is CatalogStatus.AVAILABLE
    assert first.publication == publication
    assert first.page.items == files.items[:1]
    assert first.capabilities == files.capabilities
    cursor = first.page.next_cursor

    take = ImportDecision(files.items[0].source, ImportChoice.TAKE, "inbox/scan.pdf")
    skip = ImportDecision(files.items[1].source, ImportChoice.SKIP)
    later = ImportDecision(docs.items[0].source, ImportChoice.LATER)
    store.save_decisions([take, skip, later])

    reopened = ImportCatalog(tmp_path)
    assert reopened.connections() == (DOCS, FILES)
    assert reopened.snapshot(FILES)[1].items == files.items
    continuation = reopened.browse(FILES, cursor)
    assert continuation.page.items == files.items[1:]
    assert continuation == reopened.browse(FILES, cursor)
    assert reopened.browse(DOCS).page.items == docs.items
    assert set(reopened.decisions(FILES)) == {SavedDecision(take, False), SavedDecision(skip, False)}
    assert reopened.decisions(DOCS) == (SavedDecision(later, False),)
    with pytest.raises(ValueError, match="cursor"):
        reopened.browse(DOCS, cursor)
    with pytest.raises(ValueError, match="page size"):
        reopened.browse(FILES, page_size=True)
    with pytest.raises(ValueError, match="page size"):
        reopened.browse(FILES, page_size=201)

    export = ImportDecision(docs.items[0].source, ImportChoice.TAKE, "inbox/notes.pdf", PDF)
    reopened.save_decisions([export])
    manifest = reopened.selection_manifest([take.source, skip.source, export.source])
    assert tuple(entry.decision for entry in manifest) == (take, skip, export)


def test_complete_refresh_marks_previous_revision_stale(tmp_path):
    provider = SyntheticFiles()
    store = ImportCatalog(tmp_path)
    old = provider.open_catalog()
    store.publish(old)
    cursor = store.browse(FILES, page_size=1).page.next_cursor
    decision = ImportDecision(old.items[0].source, ImportChoice.SKIP)
    unchanged = ImportDecision(old.items[1].source, ImportChoice.LATER)
    store.save_decisions([decision, unchanged])

    changed = provider.open_catalog("r2")
    store.publish(changed)
    assert store.browse(FILES).page.items == changed.items
    with pytest.raises(ValueError, match="cursor"):
        store.browse(FILES, cursor)
    with pytest.raises(ValueError, match="stale"):
        store.save_decisions([decision])
    with pytest.raises(ValueError, match="stale"):
        store.selection_manifest([decision.source])

    latest = ImportDecision(changed.items[0].source, ImportChoice.TAKE, "scan.pdf")
    store.save_decisions([latest])
    assert set(store.decisions(FILES)) == {
        SavedDecision(decision, True), SavedDecision(unchanged, False), SavedDecision(latest, False),
    }
    assert store.selection_manifest([latest.source])[0].decision == latest

    # A previously observed revision cannot silently reactivate a stale choice.
    store.publish(old)
    assert store.browse(FILES).publication != cursor.snapshot_id
    with pytest.raises(ValueError, match="stale"):
        store.selection_manifest([decision.source])


def test_exact_batch_clear_rolls_back_with_failed_upserts(tmp_path, monkeypatch):
    files = SyntheticFiles().open_catalog()
    store = ImportCatalog(tmp_path)
    store.publish(files)
    first, second = (item.source for item in files.items)
    take = ImportDecision(first, ImportChoice.TAKE, "scan.pdf")
    later = ImportDecision(second, ImportChoice.LATER)
    store.save_decisions([take])
    with pytest.raises(ValueError, match="multiple"):
        store.save_decisions([take], clear_sources=[first])
    with monkeypatch.context() as patch:
        patch.setattr(import_catalog, "_MAX_DECISIONS", 0)
        with pytest.raises(ValueError, match="decision count"):
            store.save_decisions([later], clear_sources=[first])
    assert store.decisions(FILES) == (SavedDecision(take, False),)

    store.save_decisions([later], clear_sources=[first])
    assert store.decisions(FILES) == (SavedDecision(later, False),)
    store.save_decisions([], clear_sources=[second])
    assert store.decisions(FILES) == ()


@pytest.mark.parametrize("status", [CatalogStatus.UNAVAILABLE, CatalogStatus.INCOMPLETE, CatalogStatus.ACCESS_DENIED])
def test_failure_state_preserves_last_publication_and_blocks_planning(tmp_path, status):
    store = ImportCatalog(tmp_path)
    store.record_unavailable(FILES, status)
    never_published = store.browse(FILES)
    assert never_published.status is status
    assert never_published.page is None
    assert never_published.publication is None

    files = SyntheticFiles().open_catalog()
    store.publish(files)
    first = store.browse(FILES, page_size=1)
    decision = ImportDecision(files.items[0].source, ImportChoice.LATER)
    store.save_decisions([decision])
    store.record_unavailable(FILES, status)
    reopened = ImportCatalog(tmp_path)
    stale_view = reopened.browse(FILES, first.page.next_cursor)
    assert stale_view.status is status
    assert stale_view.publication == first.publication
    assert stale_view.page.items == files.items[1:]
    with pytest.raises(ValueError, match="not available"):
        reopened.selection_manifest([decision.source])
    with pytest.raises(ValueError, match="not available"):
        reopened.save_decisions([decision])

    store.publish(CatalogSnapshot(FILES, files.capabilities, ()))
    fresh_empty = reopened.browse(FILES)
    assert fresh_empty.status is CatalogStatus.AVAILABLE
    assert fresh_empty.page.items == ()
    assert reopened.decisions(FILES) == (SavedDecision(decision, True),)


def test_size_limit_rolls_back_refresh_and_choice_batch(tmp_path, monkeypatch):
    store = ImportCatalog(tmp_path)
    files = SyntheticFiles().open_catalog()
    store.publish(files)
    original = store.browse(FILES)
    original_choice = ImportDecision(files.items[0].source, ImportChoice.LATER)
    store.save_decisions([original_choice])

    monkeypatch.setattr(import_catalog, "_MAX_CATALOG_BYTES", 1)
    with pytest.raises(ValueError, match="metadata bytes"):
        store.publish(CatalogSnapshot(FILES, files.capabilities, ()))
    assert store.browse(FILES) == original
    assert store.decisions(FILES) == (SavedDecision(original_choice, False),)

    monkeypatch.setattr(import_catalog, "_MAX_DECISIONS", 1)
    replacement = ImportDecision(files.items[0].source, ImportChoice.SKIP)
    additional = ImportDecision(files.items[1].source, ImportChoice.LATER)
    with pytest.raises(ValueError, match="decision count"):
        store.save_decisions([replacement, additional])
    assert store.decisions(FILES) == (SavedDecision(original_choice, False),)


@pytest.mark.parametrize(
    ("statement", "values", "method", "message"),
    [
        ("UPDATE catalog SET status=?", ("failed",), "browse", "CatalogStatus"),
        ("UPDATE catalog SET payload=?", (json.dumps([[1, []], []]).encode(),), "browse", "capability"),
        ("UPDATE catalog SET payload=?", (b"[null,null]",), "browse", "metadata row"),
        ("UPDATE choice SET target=?", ("../escape.pdf",), "decisions", "target path"),
        ("UPDATE choice SET stale=?", (0.5,), "decisions", "stale flag"),
    ],
)
def test_malformed_stored_rows_fail_closed(tmp_path, statement, values, method, message):
    files = SyntheticFiles().open_catalog()
    store = ImportCatalog(tmp_path)
    store.publish(files)
    store.save_decisions([ImportDecision(files.items[0].source, ImportChoice.TAKE, "scan.pdf")])
    with sqlite3.connect(tmp_path / DB_NAME, autocommit=True) as db:
        db.execute(statement, values)
    db.close()
    with pytest.raises(ValueError, match=message):
        getattr(store, method)(FILES)


def test_foreign_database_and_substituted_path_are_preserved(tmp_path):
    path = tmp_path / DB_NAME
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE foreign_data (value TEXT)")
        db.execute("INSERT INTO foreign_data VALUES ('preserve')")
    db.close()
    before = path.read_bytes()
    with pytest.raises(ValueError, match="unsupported"):
        ImportCatalog(tmp_path)
    assert path.read_bytes() == before

    foreign = path.rename(tmp_path / "foreign.sqlite3")
    store = ImportCatalog(tmp_path)
    path.rename(tmp_path / "original-catalog.sqlite3")
    foreign.rename(path)
    with pytest.raises(ValueError, match="file changed"):
        store.record_unavailable(FILES, CatalogStatus.INCOMPLETE)
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "prefix", [bytes(8), bytes.fromhex("d9d505f920a163d7")], ids=["zero-prefix", "journal-magic"]
)
def test_preexisting_regular_journal_blocks_open_and_write(tmp_path, monkeypatch, prefix):
    store = ImportCatalog(tmp_path)
    database = tmp_path / DB_NAME
    before = database.read_bytes()
    journal = tmp_path / (DB_NAME + "-journal")
    payload = prefix + b"unrelated data"
    journal.write_bytes(payload)

    def unexpected_open(*args, **kwargs):
        pytest.fail("SQLite opened a catalog with a preexisting journal")

    monkeypatch.setattr(import_catalog.sqlite3, "connect", unexpected_open)
    with pytest.raises(ValueError, match="unexpected import catalog sidecar"):
        ImportCatalog(tmp_path)
    with pytest.raises(ValueError, match="unexpected import catalog sidecar"):
        store.record_unavailable(FILES, CatalogStatus.INCOMPLETE)
    assert database.read_bytes() == before
    assert journal.read_bytes() == payload


def test_hardlinked_database_is_refused(tmp_path):
    target = tmp_path / "target"
    target.write_bytes(b"foreign")
    try:
        (tmp_path / DB_NAME).hardlink_to(target)
    except OSError:
        pytest.skip("hard links unavailable")
    with pytest.raises(ValueError, match="unsafe import catalog path"):
        ImportCatalog(tmp_path)
    assert target.read_bytes() == b"foreign"


def test_symlink_database_and_journal_are_refused(tmp_path):
    target = tmp_path / "target"
    target.write_bytes(b"foreign")
    database = tmp_path / DB_NAME
    try:
        database.symlink_to(target)
    except OSError:
        pytest.skip("symbolic links unavailable")
    with pytest.raises(ValueError, match="unsafe import catalog path"):
        ImportCatalog(tmp_path)

    database.unlink()
    store = ImportCatalog(tmp_path)
    journal = tmp_path / (DB_NAME + "-journal")
    journal.symlink_to(target)
    with pytest.raises(ValueError, match="unsafe import catalog path"):
        store.record_unavailable(FILES, CatalogStatus.INCOMPLETE)
    assert target.read_bytes() == b"foreign"
