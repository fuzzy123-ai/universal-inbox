"""Exercise publication using synthetic artifacts and a temporary dedicated root."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import struct
import sys
from threading import Event
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import release_catalog as catalog
from release_audit import (
    SOURCE_NOTICES, WEB, ZIP_CENTRAL, ZIP_DATE, ZIP_END, audit_source, digests, record,
    write_source_zip,
)


def make_candidate(root, version, tail=b""):
    root.mkdir()
    portable, archive, sums = catalog.names(version)
    files = {name: (0o100644, b"Notice fixture\n") for name in SOURCE_NOTICES}
    files["docs/source-provenance.json"] = (0o100644, b'{"bundled_fonts":[]}\n')
    files[WEB + "index.html"] = (0o100644, b"<p>Test</p>\n")
    source_hash, web_hash = digests([record(name, mode, data) for name, (mode, data) in files.items()])
    header = bytearray(64)
    header[:2] = b"MZ"
    header[60:64] = (64).to_bytes(4, "little")
    (root / portable).write_bytes(header + b"PE\x00\x00" + tail)
    write_source_zip(root / archive, files)
    artifacts = [catalog.artifact_metadata(root / name, name) for name in (portable, archive)]
    (root / sums).write_bytes(catalog.sums_bytes(artifacts))
    artifacts.append(catalog.artifact_metadata(root / sums, sums))
    manifest = {
        "schema_version": 1, "version": version, "source_commit": "a" * 40,
        "source_sha256": source_hash, "web_sha256": web_hash,
        "privacy_source_sha256": source_hash,
        "gates": dict.fromkeys(catalog.GATES, "passed"),
        "audit": {
            **audit_source(files), "package_text_files": 1,
            "package_opaque_files": 1, "package_review_matches": 0,
        },
        "artifacts": artifacts,
    }
    return write_manifest(root, catalog.json_bytes(manifest))


def write_manifest(root, manifest):
    (root / catalog.MANIFEST).write_bytes(manifest)
    return sha256(manifest).hexdigest()


@pytest.fixture
def publication(tmp_path):
    site = tmp_path / "site"
    site.mkdir()
    first, second = tmp_path / "candidate-one", tmp_path / "candidate-two"
    return site, first, make_candidate(first, "1.0.0"), second, make_candidate(second, "2.0.0")


def test_promote_repeat_downgrade_and_rollback(publication):
    site, first, first_hash, second, second_hash = publication
    catalog.promote(first, site, first_hash)
    pointer = site / "latest.json"
    initial = pointer.read_bytes()
    public = json.loads(initial)
    assert public["manifest_sha256"] == first_hash
    assert public["source_commit"] == "a" * 40
    assert all(entry["url"] == "/downloads/versions/1.0.0/" + entry["name"]
               for entry in public["artifacts"])
    catalog.promote(first, site, first_hash)
    assert pointer.read_bytes() == initial
    catalog.promote(second, site, second_hash)
    current = pointer.read_bytes()
    with pytest.raises(catalog.ReleaseError, match="downgrade"):
        catalog.promote(first, site, first_hash)
    with pytest.raises(catalog.ReleaseError, match="approval-mismatch"):
        catalog.rollback("1.0.0", site, second_hash)
    assert pointer.read_bytes() == current
    catalog.rollback("1.0.0", site, first_hash)
    assert pointer.read_bytes() == initial
    assert (site / "versions/2.0.0/manifest.json").read_bytes() == (second / "manifest.json").read_bytes()


def test_artifact_mutation_and_conflicting_replacement_preserve_latest(publication, tmp_path):
    site, first, first_hash, second, second_hash = publication
    catalog.promote(first, site, first_hash)
    pointer = (site / "latest.json").read_bytes()
    (second / catalog.names("2.0.0")[0]).write_bytes(b"tampered fixture")
    with pytest.raises(catalog.ReleaseError, match="artifact-mismatch"):
        catalog.promote(second, site, second_hash)
    conflict = tmp_path / "conflict"
    conflict_hash = make_candidate(conflict, "1.0.0", b"different fixture")
    with pytest.raises(catalog.ReleaseError, match="approval-mismatch"):
        catalog.promote(conflict, site, conflict_hash)
    assert (site / "latest.json").read_bytes() == pointer
    assert not (site / "versions/2.0.0").exists()


def test_approved_archive_with_stale_source_and_web_evidence_fails(publication):
    site, first, _, _, _ = publication
    manifest = json.loads((first / "manifest.json").read_bytes())
    manifest["web_sha256"] = "b" * 64
    approval = write_manifest(first, catalog.json_bytes(manifest))
    with pytest.raises(catalog.ReleaseError, match="source-archive-digest"):
        catalog.promote(first, site, approval)
    assert not (site / "latest.json").exists()


@pytest.mark.parametrize("bad", [
    b'{"version":"1.0.0","version":"1.0.0"}',
    b'{"a":NaN}',
    b'{"a":1e9999}',
    b' ' * (catalog.MAX_JSON + 1),
], ids=["duplicate", "constant", "overflow", "oversize"])
def test_invalid_manifest_json_is_rejected(publication, bad):
    site, first, _, _, _ = publication
    approval = write_manifest(first, bad)
    with pytest.raises(catalog.ReleaseError, match="invalid-json|size-limit"):
        catalog.promote(first, site, approval)
    assert not (site / "latest.json").exists()


@pytest.mark.parametrize("change", ["add-field", "fail-gate", "missing-download", "missing-portable",
                                   "stale-privacy", "bool-size", "alias"])
def test_strict_schema_rejects_approved_invalid_receipt(publication, change):
    site, first, _, _, _ = publication
    manifest = json.loads((first / "manifest.json").read_bytes())
    if change == "add-field":
        manifest["extra"] = 1
    elif change == "fail-gate":
        manifest["gates"]["desktop"] = "failed"
    elif change == "missing-download":
        del manifest["gates"]["app_download"]
    elif change == "missing-portable":
        del manifest["gates"]["portable_electron"]
    elif change == "stale-privacy":
        manifest["privacy_source_sha256"] = "b" * 64
    elif change == "bool-size":
        manifest["artifacts"][0]["size"] = True
    else:
        manifest["artifacts"][0]["name"] = "../alias.exe"
    approval = write_manifest(first, catalog.json_bytes(manifest))
    with pytest.raises(catalog.ReleaseError):
        catalog.promote(first, site, approval)
    assert not (site / "latest.json").exists()


def test_hardlinked_artifact_and_site_alias_are_rejected(publication, tmp_path):
    site, first, first_hash, _, _ = publication
    exe = first / catalog.names("1.0.0")[0]
    os.link(exe, tmp_path / "duplicate.exe")
    with pytest.raises(catalog.ReleaseError, match="unsafe-path"):
        catalog.promote(first, site, first_hash)
    with pytest.raises((catalog.ReleaseError, FileNotFoundError)):
        catalog.promote(first, site.with_name("SITE"), first_hash)
    assert not (site / "latest.json").exists()


def test_link_in_site_tree_is_rejected(publication, tmp_path):
    site, first, first_hash, _, _ = publication
    external = tmp_path / "external"
    external.mkdir()
    try:
        (site / "versions").symlink_to(external, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlink privilege unavailable")
    with pytest.raises(catalog.ReleaseError, match="unsafe-path"):
        catalog.promote(first, site, first_hash)
    assert not list(external.iterdir())


def test_partial_copy_and_pointer_failure_keep_previous_pointer(publication, monkeypatch):
    site, first, first_hash, second, second_hash = publication
    catalog.promote(first, site, first_hash)
    pointer = (site / "latest.json").read_bytes()
    copy = catalog.copy_candidate

    def copy_error(source, stage, manifest, approval):
        (stage / "manifest.json").write_bytes(b"partial")
        raise OSError("synthetic copy failure")

    def fail_replace(source, destination):
        raise OSError("synthetic pointer failure")

    with monkeypatch.context() as patch:
        patch.setattr(catalog, "copy_candidate", copy_error)
        with pytest.raises(OSError):
            catalog.promote(second, site, second_hash)
    assert (site / "latest.json").read_bytes() == pointer
    assert not (site / "versions/2.0.0").exists()
    assert list((site / "versions").iterdir()) == [site / "versions/1.0.0"]
    with monkeypatch.context() as patch:
        patch.setattr(catalog, "copy_candidate", copy)
        patch.setattr(catalog.os, "replace", fail_replace)
        with pytest.raises(OSError):
            catalog.promote(second, site, second_hash)
    assert (site / "latest.json").read_bytes() == pointer
    assert (site / "versions/2.0.0/manifest.json").is_file()
    catalog.promote(second, site, second_hash)
    assert json.loads((site / "latest.json").read_bytes())["version"] == "2.0.0"


def test_concurrent_publisher_cannot_move_pointer_mid_copy(publication, monkeypatch):
    site, first, first_hash, second, second_hash = publication
    catalog.promote(first, site, first_hash)
    initial = (site / "latest.json").read_bytes()
    entered, release = Event(), Event()
    original = catalog.copy_candidate

    def blocked_copy(*args):
        entered.set()
        assert release.wait(10)
        original(*args)

    monkeypatch.setattr(catalog, "copy_candidate", blocked_copy)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(catalog.promote, second, site, second_hash)
        try:
            assert entered.wait(8)
            with pytest.raises(catalog.ReleaseError, match="publish-locked"):
                catalog.promote(first, site, first_hash)
            assert (site / "latest.json").read_bytes() == initial
        finally:
            release.set()
        pending.result(timeout=8)
    assert json.loads((site / "latest.json").read_bytes())["version"] == "2.0.0"


@pytest.mark.parametrize("interference,code", [
    ("substitute", "installed-stage-changed"),
    ("destination", "destination-exists"),
    ("mutate", "artifact-mismatch"),
])
def test_stage_is_installed_exclusively_and_rechecked(publication, monkeypatch, interference, code):
    site, first, first_hash, second, second_hash = publication
    catalog.promote(first, site, first_hash)
    pointer = (site / "latest.json").read_bytes()
    rename = catalog.rename_exclusive
    moved = site / "versions" / "displaced-fixture"

    def interfere(stage, destination):
        if interference == "substitute":
            rename(stage, moved)
            stage.mkdir()
            (stage / "unrelated.txt").write_bytes(b"foreign fixture")
        elif interference == "destination":
            destination.mkdir()
        rename(stage, destination)
        if interference == "mutate":
            executable = destination / catalog.names("2.0.0")[0]
            executable.write_bytes(b"changed fixture")

    monkeypatch.setattr(catalog, "rename_exclusive", interfere)
    with pytest.raises(catalog.ReleaseError, match=code):
        catalog.promote(second, site, second_hash)
    assert (site / "latest.json").read_bytes() == pointer
    destination = site / "versions/2.0.0"
    if interference == "destination":
        assert not list(destination.iterdir())
    elif interference == "substitute":
        assert (destination / "unrelated.txt").read_bytes() == b"foreign fixture"
        assert (moved / "manifest.json").is_file()


@pytest.mark.parametrize("damage", ["artifact", "malformed", "wrong-schema", "missing"])
def test_explicit_rollback_recovers_damaged_catalogue(publication, damage):
    site, first, first_hash, second, second_hash = publication
    catalog.promote(first, site, first_hash)
    latest = site / "latest.json"
    initial = latest.read_bytes()
    catalog.promote(second, site, second_hash)
    if damage == "artifact":
        (site / "versions" / "2.0.0" / catalog.names("2.0.0")[0]).write_bytes(b"damaged fixture")
    elif damage == "malformed":
        latest.write_bytes(b"{")
    elif damage == "wrong-schema":
        latest.write_bytes(b'{"schema_version":1,"version":"0.0.1"}')
    else:
        latest.unlink()
    if damage != "missing":
        old_pointer = latest.read_bytes()
        with pytest.raises(catalog.ReleaseError):
            catalog.promote(second, site, second_hash)
        assert latest.read_bytes() == old_pointer
    retained, warnings = catalog.rollback("1.0.0", site, first_hash)
    assert retained["version"] == "1.0.0" and not warnings
    assert latest.read_bytes() == initial
    with pytest.raises(catalog.ReleaseError, match="rollback-version"):
        catalog.rollback("2.0.0", site, second_hash)


def test_rollback_refuses_unsafe_pointer_entry(publication, tmp_path):
    site, first, first_hash, second, second_hash = publication
    catalog.promote(first, site, first_hash)
    catalog.promote(second, site, second_hash)
    latest = site / "latest.json"
    linked = tmp_path / "linked-fixture"
    os.link(latest, linked)
    old_pointer = linked.read_bytes()
    with pytest.raises(catalog.ReleaseError, match="unsafe-path"):
        catalog.rollback("1.0.0", site, first_hash)
    assert latest.read_bytes() == linked.read_bytes() == old_pointer


@pytest.mark.parametrize("failure,warning", [
    ("sync", "latest-durability-unconfirmed"),
    ("lock", "publish-lock-cleanup-failed"),
])
def test_cli_reports_post_commit_failures_as_committed(publication, monkeypatch, capsys, failure, warning):
    import release

    site, first, first_hash, second, second_hash = publication
    catalog.promote(first, site, first_hash)
    versions = site / "versions"
    latest = site / "latest.json"
    remove = Path.rmdir

    def sync(path):
        if failure == "sync" and path == site and json.loads(latest.read_bytes())["version"] == "2.0.0":
            raise OSError("synthetic post-replace sync failure")

    def rmdir(path):
        if failure == "lock" and path == site / ".publish.lock":
            raise OSError("synthetic post-replace lock failure")
        return remove(path)

    monkeypatch.setattr(catalog, "sync_directory", sync)
    monkeypatch.setattr(Path, "rmdir", rmdir)
    assert release.main([
        "promote-local", "--candidate-dir", str(second), "--site-root", str(site),
        "--approved-manifest-sha256", second_hash,
    ]) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["status"] == "committed-with-warning"
    assert report["code"] == "pointer-committed"
    assert report["manifest_sha256"] == second_hash
    assert report["warnings"] == [warning]
    assert not captured.err
    assert json.loads(latest.read_bytes())["version"] == "2.0.0"
    assert (versions / "2.0.0" / "manifest.json").is_file()
    assert (site / ".publish.lock").exists() == (failure == "lock")


def approve_source_bytes(candidate, data, version="1.0.0"):
    portable, archive, sums = catalog.names(version)
    (candidate / archive).write_bytes(data)
    records = [catalog.artifact_metadata(candidate / name, name) for name in (portable, archive)]
    (candidate / sums).write_bytes(catalog.sums_bytes(records))
    records.append(catalog.artifact_metadata(candidate / sums, sums))
    manifest = json.loads((candidate / "manifest.json").read_bytes())
    manifest["artifacts"] = records
    return write_manifest(candidate, catalog.json_bytes(manifest))


def append_inside_zip(data, marker, *, deflate_tail):
    raw = bytearray(data)
    end = len(raw) - ZIP_END.size
    directory = ZIP_END.unpack_from(raw, end)[-2]
    if deflate_tail:
        with ZipFile(BytesIO(raw)) as archive:
            *prior, last = archive.infolist()
        central_last = directory + sum(ZIP_CENTRAL.size + len(item.filename) for item in prior)
        size = last.compress_size + len(marker)
        struct.pack_into("<I", raw, last.header_offset + 18, size)
        struct.pack_into("<I", raw, central_last + 20, size)
    struct.pack_into("<I", raw, end + 16, directory + len(marker))
    return bytes(raw[:directory]) + marker + bytes(raw[directory:])


@pytest.mark.parametrize("shape", ["prefix", "trailer", "gap", "deflate-tail"])
def test_extra_zip_bytes_fail_even_with_fresh_manifest_approval(publication, shape):
    site, first, _, _, _ = publication
    source = first / catalog.names("1.0.0")[1]
    original = source.read_bytes()
    marker = b"untracked fixture"
    if shape == "prefix":
        mutated = marker + original
    elif shape == "trailer":
        mutated = original + marker
    else:
        mutated = append_inside_zip(original, marker, deflate_tail=shape == "deflate-tail")
        with ZipFile(BytesIO(original)) as clean, ZipFile(BytesIO(mutated)) as extra:
            assert clean.namelist() == extra.namelist()
            assert all(clean.read(name) == extra.read(name) for name in clean.namelist())
    approval = approve_source_bytes(first, mutated)
    with pytest.raises(catalog.ReleaseError, match="invalid-source-archive"):
        catalog.promote(first, site, approval)
    assert not (site / "latest.json").exists()


def test_source_layout_accepts_a_different_deflate_encoding(publication):
    site, first, _, _, _ = publication
    source = first / catalog.names("1.0.0")[1]
    target = BytesIO()
    with ZipFile(source) as original, ZipFile(target, "w") as reencoded:
        for member in original.infolist():
            entry = ZipInfo(member.filename, date_time=ZIP_DATE)
            entry.create_system = 3
            entry.external_attr = member.external_attr
            reencoded.writestr(entry, original.read(member), compress_type=ZIP_DEFLATED, compresslevel=0)
    encoded = target.getvalue()
    assert encoded != source.read_bytes()
    approval = approve_source_bytes(first, encoded)
    manifest, warnings = catalog.promote(first, site, approval)
    assert manifest["version"] == "1.0.0" and not warnings
