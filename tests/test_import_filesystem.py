"""Synthetic metadata and platform boundary regressions."""

from contextlib import ExitStack, contextmanager
import os
import subprocess

import pytest

from universal_inbox import import_filesystem as module
from universal_inbox.import_catalog import CatalogStatus
from universal_inbox.import_filesystem import FilesystemImport, FilesystemProblem


def test_local_listing_is_direct_and_excludes_sync_and_hardlinks(tmp_path, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    child = root / "child"
    child.mkdir()
    (child / "deep.txt").write_bytes(b"nested sample")
    plaintext = root / "note.txt"
    plaintext.write_bytes(b"visible sample")
    linked = root / "linked.txt"
    linked.write_bytes(b"linked sample")
    os.link(linked, root / "alias.txt")
    (root / ".sync_example.db").write_bytes(b"operational metadata")
    (root / ".sync_example.db-shm").write_bytes(b"operational metadata")
    (root / "desktop.ini").write_bytes(b"operational metadata")
    source = FilesystemImport(root, tmp_path / "target")
    seen = []
    native_stat = module._NATIVE.stat

    def measured(directory, name):
        seen.append(name)
        return native_stat(directory, name)

    monkeypatch.setattr(module._NATIVE, "stat", staticmethod(measured))
    before = plaintext.stat()
    listing = source.list_folder(source.root_folder)
    assert listing.status is CatalogStatus.AVAILABLE
    assert listing.excluded == (2, 3, 0)
    assert set(seen) == {"note.txt", "linked.txt", "alias.txt", "child"}
    assert [folder.parts for folder in listing.folders] == [("child",)]
    item, = listing.snapshot.items
    assert item.name == "note.txt" and item.content.checksum is None
    assert plaintext.stat().st_mtime_ns == before.st_mtime_ns
    assert source.preview(source.root_folder, item) == b"visible sample"
    assert plaintext.stat().st_mtime_ns == before.st_mtime_ns
    plaintext.write_bytes(b"changed sample")
    with pytest.raises(FilesystemProblem) as rejected:
        source.preview(source.root_folder, item)
    assert rejected.value.code == "import_conflict"


def test_reject_overlapping_launch_paths_before_any_store_exists(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    for target in (root, root / "new-inbox", tmp_path):
        with pytest.raises(ValueError, match="overlapping"):
            FilesystemImport(root, target)
    with pytest.raises(ValueError, match="overlapping"):
        FilesystemImport(root, tmp_path / "target", launch_file=root / "launcher.json")
    assert list(root.iterdir()) == []


def test_handle_canonicalization_rejects_aliases_into_the_source(tmp_path, monkeypatch):
    root = tmp_path / "source"
    nested = root / "nested"
    nested.mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.mkdir()
    canonical = module._NATIVE.canonical

    def simulate_alias(directory):
        if directory.path == alias:
            return canonical_root / nested.name
        return canonical(directory)

    with ExitStack() as stack:
        unaliased = FilesystemImport(root, tmp_path / "safe")
        directories = unaliased._walk(unaliased.root_folder, stack)
        canonical_root = canonical(directories[-1])
    monkeypatch.setattr(module._NATIVE, "canonical", staticmethod(simulate_alias))
    with pytest.raises(ValueError, match="overlapping"):
        FilesystemImport(root, alias / "missing" / "inbox")
    with pytest.raises(ValueError, match="overlapping"):
        FilesystemImport(root, tmp_path / "safe", launch_file=alias / "descriptor.json")
    assert list(alias.iterdir()) == [] and list(nested.iterdir()) == []


@pytest.mark.skipif(os.name != "nt", reason="Win32 paths normalize these suffixes")
@pytest.mark.parametrize("suffix", [".", " "])
def test_windows_rejects_ambiguous_native_and_store_paths(tmp_path, suffix):
    root = tmp_path / "source"
    root.mkdir()
    ambiguous = root.with_name(root.name + suffix)
    with pytest.raises(ValueError, match="ambiguous"):
        FilesystemImport(ambiguous, tmp_path / "safe")
    with pytest.raises(ValueError, match="ambiguous"):
        FilesystemImport(root, ambiguous / "inbox")
    with pytest.raises(ValueError, match="ambiguous"):
        FilesystemImport(root, tmp_path / "safe", launch_file=ambiguous / "descriptor.json")
    assert list(root.iterdir()) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows writable DOS aliases")
@pytest.mark.parametrize("alias_launch", [False, True])
def test_windows_rejects_mutable_writable_drives(tmp_path, monkeypatch, alias_launch):
    root = tmp_path / "source"
    root.mkdir()
    physical = "\\Device\\HarddiskVolume1"
    alias = "\\??\\C:\\synthetic"
    anchors = iter([physical] * (2 if alias_launch else 1) + [alias])

    def query_alias(_drive, buffer, _capacity):
        buffer.value = next(anchors)
        return len(buffer.value)

    monkeypatch.setattr(module, "_query_dos_device", query_alias)
    launch = tmp_path / "launch.json" if alias_launch else None
    with pytest.raises(ValueError, match="local target unavailable"):
        FilesystemImport(root, tmp_path / "target", launch_file=launch)
    assert not (tmp_path / "target").exists() and not (tmp_path / "launch.json").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows source drive anchor")
def test_windows_rejects_source_aliases_before_attempting_a_path_open(tmp_path, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    source = FilesystemImport(root, tmp_path / "target")

    def query_alias(_drive, buffer, _capacity):
        buffer.value = "\\??\\C:\\synthetic\\junction\\nested"
        return len(buffer.value)

    def unexpected_open(*_args):
        pytest.fail("source alias reached a native path open")

    monkeypatch.setattr(module, "_query_dos_device", query_alias)
    monkeypatch.setattr(module, "_win_open", unexpected_open)
    with pytest.raises(ValueError, match="local directory unavailable"):
        FilesystemImport(root, tmp_path / "target")
    listing = source.list_folder(source.root_folder)
    assert listing.status is CatalogStatus.UNAVAILABLE and listing.snapshot is None


@pytest.mark.skipif(os.name != "nt", reason="Windows source volume projection")
def test_windows_rejects_anchor_that_resolves_below_its_volume(tmp_path, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    canonical = module._NATIVE.canonical
    open_native = module._win_open
    opened = []

    def redirected_anchor(directory):
        return canonical(directory) / "hidden" / "ancestor"

    def measured_open(stack, path, access, sharing):
        opened.append(path)
        return open_native(stack, path, access, sharing)

    monkeypatch.setattr(module._NATIVE, "canonical", staticmethod(redirected_anchor))
    monkeypatch.setattr(module, "_win_open", measured_open)
    with pytest.raises(ValueError, match="local directory unavailable"):
        FilesystemImport(root, tmp_path / "target")
    assert [str(path) for path in opened] == [root.anchor]


def test_symlink_paths_and_replaced_scope_are_never_followed(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    child = root / "folder"
    child.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "external.txt").write_bytes(b"external synthetic data")
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(root, target_is_directory=True)
    except OSError as error:
        if os.name == "nt" and error.winerror == 1314:
            pytest.skip("native symbolic link privilege is unavailable")
        raise
    with pytest.raises(ValueError):
        FilesystemImport(alias, tmp_path / "target")
    with pytest.raises(ValueError):
        FilesystemImport(alias / "folder", tmp_path / "target")
    (root / "link").symlink_to(outside, target_is_directory=True)
    source = FilesystemImport(root, tmp_path / "target")
    listed = source.list_folder(source.root_folder)
    assert listed.excluded == (1, 0, 0)
    folder, = listed.folders
    child.rename(root / "original")
    child.symlink_to(outside, target_is_directory=True)
    rejected = source.list_folder(folder)
    assert rejected.snapshot is None and rejected.failure.scope == ("folder",)


@pytest.mark.skipif(os.name != "nt", reason="Windows junction boundary")
def test_native_windows_junctions_are_rejected_at_each_depth(tmp_path):
    root = tmp_path / "source"
    nested = root / "nested"
    nested.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "canary.txt").write_bytes(b"synthetic outside source")

    def junction(stack, name, target):
        link = tmp_path / name
        assert link.parent.resolve().is_relative_to(tmp_path.resolve())
        assert (tmp_path / target).resolve().is_relative_to(tmp_path.resolve())
        subprocess.run(
            ("cmd.exe", "/d", "/c", "mklink", "/J", name, target),
            cwd=tmp_path, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, check=True,
        )
        stack.callback(link.rmdir)
        assert link.is_junction()
        assert link.resolve() == (tmp_path / target).resolve()
        return link

    with ExitStack() as stack:
        alias = junction(stack, "alias", "source")
        with pytest.raises(ValueError):
            FilesystemImport(alias, tmp_path / "target")
        with pytest.raises(ValueError):
            FilesystemImport(alias / nested.name, tmp_path / "target")
        junction(stack, r"source\junction", "outside")
        source = FilesystemImport(root, tmp_path / "target")
        listing = source.list_folder(source.root_folder)
        assert listing.status is CatalogStatus.AVAILABLE
        assert listing.excluded == (1, 0, 0)
        assert not listing.snapshot.items
        assert [folder.parts for folder in listing.folders] == [("nested",)]


def test_replaced_root_cannot_be_opened_as_original(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    source = FilesystemImport(root, tmp_path / "target")
    connection = source.connection(source.root_folder)
    root.rename(tmp_path / "moved")
    root.mkdir()
    (root / "replacement.txt").write_bytes(b"replacement")
    assert source.list_folder(source.root_folder).status is CatalogStatus.UNAVAILABLE
    replacement = FilesystemImport(root, tmp_path / "target")
    assert replacement.connection(replacement.root_folder) != connection


def test_file_data_limit_and_change_during_read(tmp_path, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    (root / "large.txt").write_bytes(b"x" * (128 * 1024 + 1))
    letter = root / "letter.txt"
    letter.write_bytes(b"old")
    source = FilesystemImport(root, tmp_path / "target")
    large, item = source.list_folder(source.root_folder).snapshot.items
    assert not module.can_preview(large)
    assert module.can_preview(item)
    original = module._NATIVE.read
    moved = root / "moved.txt"

    def rename_during_read(handle, size):
        if not moved.exists():
            if os.name == "nt":
                with pytest.raises(PermissionError):
                    letter.rename(moved)
            else:
                letter.rename(moved)
        return original(handle, size)

    monkeypatch.setattr(module._NATIVE, "read", staticmethod(rename_during_read))
    if os.name == "nt":
        assert source.preview(source.root_folder, item) == b"old"
        assert not moved.exists()
    else:
        with pytest.raises(FilesystemProblem) as rejected:
            source.preview(source.root_folder, item)
        assert rejected.value.code == "import_conflict"


def test_preview_reads_exactly_the_byte_budget(tmp_path, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    data = b"x" * (128 * 1024)
    (root / "sample.txt").write_bytes(data)
    source = FilesystemImport(root, tmp_path / "target")
    item, = source.list_folder(source.root_folder).snapshot.items
    requested = []
    original = module._NATIVE.read

    def measure(handle, size):
        requested.append(size)
        return original(handle, size)

    monkeypatch.setattr(module._NATIVE, "read", staticmethod(measure))
    assert source.preview(source.root_folder, item) == data
    assert requested == [len(data)]


def test_overflow_and_stat_failure_do_not_publish_partial_metadata(tmp_path, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    (root / "a.txt").write_bytes(b"sample")
    (root / "b.txt").write_bytes(b"sample")
    source = FilesystemImport(root, tmp_path / "target")
    monkeypatch.setattr(module, "MAX_SCANNED", 1)
    listing = source.list_folder(source.root_folder)
    assert listing.snapshot is None and not listing.folders
    assert listing.failure.code == "import_filesystem_limit"
    monkeypatch.setattr(module, "MAX_SCANNED", 10)

    def denied(_directory, _name):
        raise PermissionError("untrusted filename placeholder")

    monkeypatch.setattr(module._NATIVE, "stat", staticmethod(denied))
    listing = source.list_folder(source.root_folder)
    assert listing.snapshot is None and listing.status is CatalogStatus.INCOMPLETE
    assert listing.unreadable == 2 and not listing.folders
    assert "untrusted" not in str(listing.failure)


def test_directory_iterator_permission_error_discards_partial_children(tmp_path, monkeypatch):
    root = tmp_path / "source"
    (root / "visible child").mkdir(parents=True)
    source = FilesystemImport(root, tmp_path / "target")
    entries = module._NATIVE.entries

    @contextmanager
    def interrupted_entries(directory):
        def interrupted(rows):
            yield next(rows)
            raise PermissionError("untrusted enumeration failure")

        with entries(directory) as rows:
            yield interrupted(rows)

    monkeypatch.setattr(module._NATIVE, "entries", staticmethod(interrupted_entries))
    listing = source.list_folder(source.root_folder)
    assert listing.status is CatalogStatus.ACCESS_DENIED
    assert not listing.folders and listing.snapshot is None and listing.unreadable == 0
