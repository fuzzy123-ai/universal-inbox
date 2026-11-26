"""Exercise release gates without running Git mutations, browsers, or packaging."""

from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
from zipfile import ZipFile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import release
import release_audit
from release_audit import SOURCE_NOTICES, WEB, audit_package, audit_source, text_findings, validate_paths
from release_catalog import ReleaseError


VERSION = "1.2.3"
COMMIT = "a" * 40


def test_check_identity_does_not_echo_unclassified_command_values():
    marker = "synthetic-private-command-value"
    result = release.check_identity(marker, [marker, "--token=" + marker, "--browser=" + marker])
    assert result == {"schema": "inbox.release_check.v1", "gate": "other", "script": None, "engine": None}
    assert marker not in json.dumps(result)


def test_check_identity_distinguishes_baseline_browser_scripts():
    assert release.check_identity("baseline_ui", ["node.exe", "tests/deletion-flow.e2e.cjs", "--browser=webkit"]) == {
        "schema": "inbox.release_check.v1", "gate": "baseline_ui",
        "script": "tests/deletion-flow.e2e.cjs", "engine": "webkit",
    }


def source_fixture():
    return {
        **{name: (0o100644, b"Notice fixture\n") for name in SOURCE_NOTICES},
        "docs/source-provenance.json": (0o100644, b'{"bundled_fonts":[]}\n'),
        "package.json": (0o100644, b'{"version":"1.2.3"}\n'),
        "package-lock.json": (0o100644, b'{"version":"1.2.3","packages":{"":{"version":"1.2.3"}}}\n'),
        "pyproject.toml": (0o100644, b'[project]\nversion = "1.2.3"\n'),
        "src/universal_inbox/__init__.py": (0o100644, b'__version__ = "1.2.3"\n'),
        WEB + "index.html": (0o100644, b"<p>Fixture page</p>\n"),
    }


@pytest.fixture
def source(tmp_path, monkeypatch):
    files = source_fixture()
    root = tmp_path / "source"
    root.mkdir()
    release.materialize(root, files)
    blobs = {}
    entries = []
    for name, (mode, content) in sorted(files.items()):
        blob = sha256(content).hexdigest().encode()
        blobs[blob] = content
        entries.append(f"{mode:o} blob {blob.decode()} {len(content)}\t{name}\0".encode())

    def fake_git(root, *args, payload=None):
        if args == ("rev-parse", "--show-prefix"):
            return subprocess.CompletedProcess(args, 0, b"\n")
        if args[0] == "rev-parse":
            assert args[2] in ("HEAD^{commit}", "refs/tags/v1.2.3^{commit}")
            return subprocess.CompletedProcess(args, 0, COMMIT.encode() + b"\n")
        if args[0] == "diff":
            return subprocess.CompletedProcess(args, 0, b"")
        if args[0] == "ls-files":
            assert args == ("ls-files", "--others", "--exclude-standard", "-z")
            return subprocess.CompletedProcess(args, 0, b"")
        if args[0] == "ls-tree":
            return subprocess.CompletedProcess(args, 0, b"".join(entries))
        assert args == ("cat-file", "--batch")
        result = b"".join(blob + b" blob " + str(len(blobs[blob])).encode() + b"\n"
                          + blobs[blob] + b"\n" for blob in payload.splitlines())
        return subprocess.CompletedProcess(args, 0, result)

    monkeypatch.setattr(release, "git", fake_git)
    monkeypatch.setattr(release, "PROJECT", root)
    return root, files


def test_preflight_reports_exact_digest_and_resists_untracked_and_tracked_changes(source):
    root, files = source
    report = {}
    with pytest.raises(ReleaseError, match="privacy-ack-required"):
        release.preflight(root, VERSION, None, report)
    digest = report["source_sha256"]
    (root / ".env").write_bytes(b"synthetic ignored fixture")
    assert release.preflight(root, VERSION, digest, {}) == files
    with pytest.raises(ReleaseError, match="privacy-digest"):
        release.preflight(root, VERSION, "c" * 64, {})
    (root / "package.json").write_bytes(b"changed fixture")
    with pytest.raises(ReleaseError, match="dirty-worktree"):
        release.preflight(root, VERSION, digest, {})


def test_unborn_and_git_failure_details_are_redacted(tmp_path, monkeypatch, capsys):
    def unborn(root, *args, payload=None):
        if args[-1] == "--show-prefix":
            return subprocess.CompletedProcess(args, 0, b"\n")
        return subprocess.CompletedProcess(args, 128, b"synthetic unredacted detail")

    monkeypatch.setattr(release, "PROJECT", tmp_path)
    monkeypatch.setattr(release, "git", unborn)
    assert release.main(["preflight", "--version", VERSION]) == 1
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["code"] == "unborn-head"
    assert report["source_commit"] is None
    assert "unredacted" not in captured.out + captured.err


def test_tag_and_version_fail_before_packaging(source, monkeypatch):
    root, files = source
    fake = release.git

    def wrong_tag(root, *args, payload=None):
        if args[-1] == "refs/tags/v1.2.3^{commit}":
            return subprocess.CompletedProcess(args, 0, b"b" * 40 + b"\n")
        return fake(root, *args, payload=payload)

    monkeypatch.setattr(release, "git", wrong_tag)
    with pytest.raises(ReleaseError, match="version-tag"):
        release.preflight(root, VERSION, None, {})
    with pytest.raises(ReleaseError, match="version-mismatch"):
        release.source_versions(files, "1.2.4")


def test_preflight_blocks_nonignored_untracked_files(source, monkeypatch):
    root, _ = source
    fake = release.git

    def dirty(root, *args, payload=None):
        if args[0] == "ls-files":
            return subprocess.CompletedProcess(args, 0, b"synthetic untracked name\0")
        return fake(root, *args, payload=payload)

    monkeypatch.setattr(release, "git", dirty)
    with pytest.raises(ReleaseError, match="untracked-worktree"):
        release.preflight(root, VERSION, None, {})


@pytest.mark.parametrize("paths", [
    ["data/a.txt"], ["nested/.env.example"], ["something.sqlite-wal"], ["nested/backup.zip"],
    ["x/../bad.txt"], ["x//y.txt"], ["x/con.txt"], ["comÃ‚Â¹.txt"], ["x/a.txt."],
    ["x/a.txt "], ["x/a:b"], ["x/ALIAS~1"], ["x/a.txt", "X/b.txt"], ["x", "x/y.txt"],
])
def test_unsafe_archive_path_classes(paths):
    with pytest.raises(ReleaseError):
        validate_paths(paths)


def test_privacy_reports_bounded_counts_and_blocks_credential_pattern():
    files = source_fixture()
    files["desktop/icon.ico"] = (0o100644, b"\0\x01")
    files["docs/fixtures.md"] = (0o100644, b"fixture@example.invalid https://192.0.2.1:1000/")
    expected = audit_source(files)
    assert expected["source_opaque_files"] == 1
    assert expected["source_review_matches"] == 0
    assert text_findings("/home/" + "synthetic/" + "file", "fixture.txt") == 1
    with pytest.raises(ReleaseError, match="credential-pattern"):
        text_findings("-----BEGIN " + "PRIVATE KEY-----", "fixture.txt")


def test_build_npm_config_uses_distinct_empty_staged_files(tmp_path, monkeypatch):
    for key in ("NPM_CONFIG_USERCONFIG", "NPM_CONFIG_GLOBALCONFIG", "NPM_CONFIG_CACHE", "NODE_AUTH_TOKEN"):
        monkeypatch.setenv(key, "synthetic inherited value")
        assert key not in release.child_environment()
    assert not list(tmp_path.iterdir())

    env = release.build_environment(tmp_path)
    user = Path(env["NPM_CONFIG_USERCONFIG"])
    global_config = Path(env["NPM_CONFIG_GLOBALCONFIG"])
    assert user != global_config
    assert user.parent == global_config.parent == tmp_path
    assert user.read_bytes() == global_config.read_bytes() == b""
    assert Path(env["NPM_CONFIG_CACHE"]).parent == tmp_path
    assert "NODE_AUTH_TOKEN" not in env


def test_npm_cli_accepts_staged_config(tmp_path):
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if npm is None:
        pytest.skip("npm is unavailable")
    work = tmp_path / "source"
    work.mkdir()
    release.run_step("npm_config", [npm, "--version"], work, release.build_environment(tmp_path))


def test_desktop_failure_is_neither_retried_nor_bypassed(source, tmp_path, monkeypatch):
    root, files = source
    with pytest.raises(ReleaseError, match="privacy-ack-required"):
        report = {}
        release.preflight(root, VERSION, None, report)
    output = tmp_path / "out"
    output.mkdir()
    old_dist = root / "dist"
    old_dist.mkdir()
    (old_dist / "old.exe").write_bytes(b"old build fixture")
    seen = []

    def fake_step(label, command, work, env):
        assert work != root
        assert Path(env["NPM_CONFIG_USERCONFIG"]).parent == work.parent
        seen.append((label, command))
        if label == "desktop":
            raise ReleaseError("step-desktop")

    monkeypatch.setattr(release, "hosted_ci", lambda: True)
    monkeypatch.setattr(release, "run_step", fake_step)
    with pytest.raises(ReleaseError, match="step-desktop"):
        release.build_candidate(output, files, report)
    assert [label for label, _ in seen] == [
        "venv", "install_python", "install_node", "install_browsers", "python", "desktop",
    ]
    assert seen[-1][1] == ["npm.cmd", "test"]
    assert not list(output.iterdir())
    assert (old_dist / "old.exe").read_bytes() == b"old build fixture"


def test_no_local_build_or_argument_echo(monkeypatch, capsys):
    monkeypatch.setattr(release, "hosted_ci", lambda: False)
    assert release.main(["build", "--version", VERSION, "--privacy-source-sha256",
                         "a" * 64, "--output-dir", "fixture"]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "hosted-windows-ci-required"
    assert release.main(["invalid-secret-field"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["code"] == "invalid-arguments"
    assert "invalid-secret-field" not in captured.out + captured.err


def portable_report(digest, **overrides):
    return {"schema_version": 1, "status": "failed", "stage": "upload_preview",
            "checks": ["portable_wrapper", "isolated_profile", "loopback_backend", "owner_api_protected"],
            "portable_sha256": digest, "cleanup": "retained_on_failure", **overrides}


@pytest.mark.parametrize("overrides", [
    {"diagnostic": "synthetic private launch URL"},
    {"stage": "synthetic private launch URL"},
    {"stage": []},
    {"schema_version": True},
    {"status": "passed", "stage": "complete", "cleanup": "passed"},
    {"checks": ["portable_wrapper", "loopback_backend", "isolated_profile", "owner_api_protected"]},
    {"stage": "shutdown"},
    {"stage": "cleanup", "checks": list(release.PORTABLE_CHECKS)},
    {"portable_sha256": "b" * 64},
    {"portable_sha256": None},
])
def test_malformed_or_inconsistent_portable_failure_is_unavailable(tmp_path, overrides):
    review = tmp_path / ".impeccable" / "review"
    review.mkdir(parents=True)
    path = review / "portable-smoke.json"
    digest = "a" * 64
    path.write_bytes(release.json_bytes(portable_report(digest, **overrides)))
    assert release.portable_smoke_failure(tmp_path, digest) == {"status": "unavailable"}


def test_only_small_regular_portable_reports_are_read(tmp_path):
    review = tmp_path / ".impeccable" / "review"
    review.mkdir(parents=True)
    path = review / "portable-smoke.json"
    digest = "a" * 64
    assert release.portable_smoke_failure(tmp_path, digest) == {"status": "unavailable"}
    path.write_bytes(release.json_bytes(portable_report(digest)) + b" " * 1024)
    assert release.portable_smoke_failure(tmp_path, digest) == {"status": "unavailable"}
    path.unlink()
    other = tmp_path / "report.json"
    other.write_bytes(release.json_bytes(portable_report(digest)))
    try:
        os.link(other, path)
    except OSError:
        pytest.skip("hard links are unavailable")
    assert release.portable_smoke_failure(tmp_path, digest) == {"status": "unavailable"}


@pytest.mark.parametrize("mutated_by", ["python", "portable", "portable_electron", "portable_bytes",
                                        "portable_failure", "portable_failure_missing", None])
def test_candidate_requires_unchanged_snapshot_and_all_gates(source, tmp_path, monkeypatch, capsys, mutated_by):
    root, files = source
    report = {}
    with pytest.raises(ReleaseError, match="privacy-ack-required"):
        release.preflight(root, VERSION, None, report)
    output = tmp_path / "out"
    output.mkdir()
    seen = []
    portable_audited = False

    def fake_audit(_unpacked, _files, portable):
        nonlocal portable_audited
        assert portable.is_file()
        portable_audited = True
        return {"package_text_files": 1, "package_opaque_files": 2, "package_review_matches": 0}

    def fake_step(label, command, work, env):
        seen.append(label)
        if label == "app_download":
            assert command == ["node.exe", "tests/app-download.e2e.cjs"]
        if label == mutated_by:
            (work / "package.json").write_bytes(b"drift fixture")
        if label == "bundle":
            (work / "dist").mkdir()
        if label == "portable":
            portable = work / "dist" / release.names(VERSION)[0]
            header = bytearray(64)
            header[:2] = b"MZ"
            header[60:64] = (64).to_bytes(4, "little")
            portable.write_bytes(header + b"PE\x00\x00")
        if label == "portable_electron":
            assert portable_audited
            assert command == ["node.exe", "scripts/smoke_portable.cjs"]
            assert env["CI"] == env["GITHUB_ACTIONS"] == "true"
            assert env["RUNNER_OS"] == "Windows" and env["RUNNER_ENVIRONMENT"] == "github-hosted"
            assert env["UNIVERSAL_INBOX_RELEASE_CI"] == "1" and "GITHUB_TOKEN" not in env
            if mutated_by in ("portable_failure", "portable_failure_missing"):
                if mutated_by == "portable_failure":
                    wrapper = work / "dist" / release.names(VERSION)[0]
                    digest = sha256(wrapper.read_bytes()).hexdigest()
                    review = work / ".impeccable" / "review"
                    review.mkdir(parents=True)
                    (review / "portable-smoke.json").write_bytes(release.json_bytes(portable_report(digest)))
                raise ReleaseError("step-portable_electron")
            if mutated_by == "portable_bytes":
                with (work / "dist" / release.names(VERSION)[0]).open("ab") as fixture:
                    fixture.write(b"drift fixture")

    monkeypatch.setattr(release, "hosted_ci", lambda: True)
    monkeypatch.setattr(release, "run_step", fake_step)
    monkeypatch.setattr(release, "audit_package", fake_audit)
    if mutated_by in ("portable_failure", "portable_failure_missing"):
        assert release.main(["build", "--version", VERSION, "--privacy-source-sha256", report["source_sha256"],
                             "--output-dir", str(output)]) == 1
        captured = capsys.readouterr()
        failure = json.loads(captured.out)
        assert failure["status"] == "blocked" and failure["code"] == "step-portable_electron"
        assert failure["manifest_sha256"] is None and captured.err == ""
        expected = {"status": "unavailable"}
        if mutated_by == "portable_failure":
            expected = {"status": "failed", "stage": "upload_preview", "cleanup": "retained_on_failure",
                        "checks": ["portable_wrapper", "isolated_profile", "loopback_backend", "owner_api_protected"]}
        assert failure["portable_smoke"] == expected
        assert seen[-1] == "portable_electron" and not list(output.iterdir())
    elif mutated_by:
        code = "portable-changed-after-smoke" if mutated_by == "portable_bytes" else "build-source-changed"
        with pytest.raises(ReleaseError, match=code):
            release.build_candidate(output, files, report)
        assert not list(output.iterdir())
        assert ("bundle" in seen) == (mutated_by != "python")
        assert ("portable_electron" in seen) == (mutated_by in ("portable_electron", "portable_bytes"))
    else:
        approval = release.build_candidate(output, files, report)
        candidate = output / ("candidate-" + VERSION)
        manifest = release.validate_candidate(candidate, approval)
        assert manifest["gates"] == dict.fromkeys(release.GATES, "passed")
        assert seen[-4:] == ["bundle", "packaged_electron", "portable", "portable_electron"]
        assert seen.count("app_download") == 1
        assert seen.count("import_review") == 6 and seen.count("filesystem_review") == seen.count("nextcloud_review") == 3


def write_asar_fixture(path, members):
    files = {}
    data = bytearray()
    for name, content in sorted(members.items()):
        *folders, filename = name.split("/")
        directory = files
        for folder in folders:
            directory = directory.setdefault(folder, {"files": {}})["files"]
        directory[filename] = {"size": len(content), "offset": str(len(data))}
        data.extend(content)
    header = json.dumps({"files": files}).encode("ascii")
    padded = header + b"\0" * (-len(header) % 4)
    prefix = struct.pack("<4I", 4, len(padded) + 8, len(padded) + 4, len(header))
    path.write_bytes(prefix + padded + data)


@pytest.fixture
def packaged_candidate(tmp_path):
    files = source_fixture()
    metadata = {"name": "fixture", "version": VERSION, "main": "desktop/main.cjs"}
    files["package.json"] = (0o100644, json.dumps(metadata).encode())
    files["desktop/main.cjs"] = (0o100644, b"// fixture")
    files["src/universal_inbox/config/settings.json"] = (0o100644, b"{}")

    bundle = tmp_path / "bundle"
    runtime = "resources/backend/_internal/"
    other_files = {
        "Universal Inbox.exe": b"\0",
        "resources/backend/universal-inbox-backend.exe": b"\0",
        "LICENSE.electron.txt": b"Notice fixture",
        "LICENSES.chromium.html": b"<p>Notice fixture</p>",
        runtime + "runtime-notices/LICENSE.txt": b"License fixture",
        **{runtime + f"{name}-1.2.3.dist-info/licenses/LICENSE": b"Fixture"
           for name in ("fastapi", "uvicorn", "httpx")},
        **{runtime + name.removeprefix("src/"): data for name, (_, data) in files.items()
           if name.startswith((WEB, "src/universal_inbox/config/"))},
    }
    for name, data in other_files.items():
        path = bundle / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    with ZipFile(bundle / runtime / "base_library.zip", "w") as library:
        library.writestr("module.pyc", b"\0")

    members = {name: data for name, (_, data) in files.items() if name.startswith(("licenses/", "desktop/"))
               or name in {"LICENSE", "THIRD_PARTY_NOTICES.md"}}
    members["package.json"] = json.dumps(metadata).encode()
    write_asar_fixture(bundle / "resources/app.asar", members)
    return bundle, files, members


def test_packaged_metadata_findings_are_counted(packaged_candidate):
    bundle, files, members = packaged_candidate
    assert audit_package(bundle, files)["package_review_matches"] == 0

    members["package.json"] = json.dumps({
        **json.loads(members["package.json"]), "author": "fixture@" + "synthetic-review.dev",
    }).encode()
    write_asar_fixture(bundle / "resources/app.asar", members)
    assert audit_package(bundle, files)["package_review_matches"] == 1


ICON_NOTICES = ("licenses/file-type-icons.txt",)


def test_packaged_icon_notices_are_part_of_exact_archive_inventory(packaged_candidate):
    bundle, files, members = packaged_candidate
    for name in ICON_NOTICES:
        data = b"Synthetic icon license fixture\n"
        files[name] = (0o100644, data)
        members[name] = data
    write_asar_fixture(bundle / "resources/app.asar", members)
    assert audit_package(bundle, files)["package_review_matches"] == 0


@pytest.mark.parametrize("name", ICON_NOTICES)
@pytest.mark.parametrize("mutation", ["missing", "changed"])
def test_packaged_icon_notices_cannot_be_missing_or_changed(packaged_candidate, name, mutation):
    bundle, files, members = packaged_candidate
    assert name in SOURCE_NOTICES
    if mutation == "missing":
        members.pop(name)
    else:
        members[name] += b"Changed fixture\n"
    write_asar_fixture(bundle / "resources/app.asar", members)
    with pytest.raises(ReleaseError, match="asar-inventory" if mutation == "missing" else "asar-file-digest"):
        audit_package(bundle, files)


@pytest.fixture
def tcl_http_example(monkeypatch):
    data = b"# Example: http://" + b"fixture:sample@" + b"example.invalid/start\n"
    data += b"# Contact: fixture@" + b"synthetic-review.dev\n"
    monkeypatch.setattr(release_audit, "_TCL_HTTP_SHA256", sha256(data).hexdigest())
    return data


def write_tcl_http_example(bundle, data, name="http-2.9.8.tm"):
    path = bundle / "resources/backend/_internal/tcl8/8.6" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def test_packaged_tcl_http_reference_still_counts_other_findings(packaged_candidate, tcl_http_example):
    bundle, files, _ = packaged_candidate
    baseline = audit_package(bundle, files)
    write_tcl_http_example(bundle, tcl_http_example)
    assert audit_package(bundle, files) == {
        **baseline,
        "package_text_files": baseline["package_text_files"] + 1,
        "package_review_matches": baseline["package_review_matches"] + 1,
    }


def test_changed_packaged_tcl_http_reference_is_rejected(packaged_candidate, tcl_http_example):
    bundle, files, _ = packaged_candidate
    write_tcl_http_example(bundle, tcl_http_example + b"# Changed fixture\n")
    with pytest.raises(ReleaseError, match="credential-pattern"):
        audit_package(bundle, files)


def test_packaged_tcl_http_reference_at_another_path_is_rejected(packaged_candidate, tcl_http_example):
    bundle, files, _ = packaged_candidate
    write_tcl_http_example(bundle, tcl_http_example, "renamed.tm")
    with pytest.raises(ReleaseError, match="credential-pattern"):
        audit_package(bundle, files)


@pytest.mark.parametrize("suffix", [b"\x00", b"\xff"])
def test_opaque_changed_tcl_reference_is_rejected(packaged_candidate, tcl_http_example, suffix):
    bundle, files, _ = packaged_candidate
    write_tcl_http_example(bundle, tcl_http_example + suffix)
    with pytest.raises(ReleaseError, match="unrecognized-tcl-module"):
        audit_package(bundle, files)


def test_oversized_tcl_reference_is_rejected(packaged_candidate, monkeypatch):
    bundle, files, _ = packaged_candidate
    write_tcl_http_example(bundle, b"x" * 2049)
    monkeypatch.setattr(release_audit, "MAX_FILE", 2048)
    with pytest.raises(ReleaseError, match="unrecognized-tcl-module"):
        audit_package(bundle, files)


def test_packaged_tcl_http_reference_does_not_exempt_other_files(packaged_candidate, tcl_http_example):
    bundle, files, _ = packaged_candidate
    write_tcl_http_example(bundle, tcl_http_example)
    (bundle / "LICENSE.electron.txt").write_bytes(b"-----BEGIN " + b"PRIVATE KEY-----\n")
    with pytest.raises(ReleaseError, match="credential-pattern"):
        audit_package(bundle, files)


def test_tcl_http_reference_in_source_is_rejected(tcl_http_example):
    files = source_fixture()
    files["resources/backend/_internal/tcl8/8.6/http-2.9.8.tm"] = (0o100644, tcl_http_example)
    with pytest.raises(ReleaseError, match="credential-pattern"):
        audit_source(files)


def test_tcl_http_reference_does_not_exempt_asar_metadata(packaged_candidate, tcl_http_example):
    bundle, files, members = packaged_candidate
    write_tcl_http_example(bundle, tcl_http_example)
    members["package.json"] = json.dumps({
        **json.loads(members["package.json"]), "description": tcl_http_example.decode(),
    }).encode()
    write_asar_fixture(bundle / "resources/app.asar", members)
    with pytest.raises(ReleaseError, match="credential-pattern"):
        audit_package(bundle, files)


CERTIFI_BUNDLE = "resources/backend/_internal/certifi/cacert.pem"


@pytest.fixture
def certifi_ca_example(monkeypatch):
    data = b"# Synthetic certificate bundle\n# Contact fixture@" + b"synthetic-review.dev\n"
    monkeypatch.setattr(release_audit, "_CERTIFI_CA_SHA256", {sha256(data).hexdigest()})
    return data


def write_package_fixture(bundle, name, data):
    path = bundle / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def test_packaged_certifi_ca_bundle_still_counts_review_findings(packaged_candidate, certifi_ca_example):
    bundle, files, _ = packaged_candidate
    baseline = audit_package(bundle, files)
    write_package_fixture(bundle, CERTIFI_BUNDLE, certifi_ca_example)
    assert audit_package(bundle, files) == {
        **baseline,
        "package_text_files": baseline["package_text_files"] + 1,
        "package_review_matches": baseline["package_review_matches"] + 1,
    }


@pytest.mark.parametrize("name", ["resources/cacert.pem", "resources/private.key"])
def test_packaged_certifi_bytes_at_another_path_are_rejected(packaged_candidate, certifi_ca_example, name):
    bundle, files, _ = packaged_candidate
    write_package_fixture(bundle, name, certifi_ca_example)
    with pytest.raises(ReleaseError, match="private-package-path"):
        audit_package(bundle, files)


def test_changed_packaged_certifi_ca_bundle_is_rejected(packaged_candidate, certifi_ca_example):
    bundle, files, _ = packaged_candidate
    write_package_fixture(bundle, CERTIFI_BUNDLE, certifi_ca_example + b"# Changed fixture\n")
    with pytest.raises(ReleaseError, match="private-package-path"):
        audit_package(bundle, files)


def test_large_packaged_certifi_ca_bundle_is_rejected(packaged_candidate, monkeypatch):
    bundle, files, _ = packaged_candidate
    write_package_fixture(bundle, CERTIFI_BUNDLE, b"x" * 2049)
    monkeypatch.setattr(release_audit, "MAX_FILE", 2048)
    with pytest.raises(ReleaseError, match="private-package-path"):
        audit_package(bundle, files)


def test_packaged_certifi_allowance_still_checks_credentials(packaged_candidate, monkeypatch):
    bundle, files, _ = packaged_candidate
    data = b"-----BEGIN " + b"PRIVATE KEY-----\n"
    write_package_fixture(bundle, CERTIFI_BUNDLE, data)
    with pytest.raises(ReleaseError, match="private-package-path"):
        audit_package(bundle, files)
    monkeypatch.setattr(release_audit, "_CERTIFI_CA_SHA256", {sha256(data).hexdigest()})
    with pytest.raises(ReleaseError, match="credential-pattern"):
        audit_package(bundle, files)


def test_certifi_ca_path_in_source_remains_private(certifi_ca_example):
    files = source_fixture()
    files[CERTIFI_BUNDLE] = (0o100644, certifi_ca_example)
    with pytest.raises(ReleaseError, match="private-source-path"):
        audit_source(files)



def test_privacy_review_detects_escaped_deployment_addresses():
    from release_audit import _review_findings
    escaped = r"https:\/\/10\.23\.42\.9:19443/"
    assert _review_findings(escaped, "tests/synthetic-source.cjs") == 1
    documented = r"https:\/\/192\.0\.2\.9:19443/"
    assert _review_findings(documented, "tests/synthetic-source.cjs") == 0
