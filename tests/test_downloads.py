"""Verify protected release downloads without real installers or provider services."""

from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from fastapi.testclient import TestClient
import pytest

from download_fixture import VERSION, WINDOWS_BYTES, create_catalogue
import release_catalog
from test_cloudflare_access import ASSERTION_HEADER, ORIGIN, access_fixture
from universal_inbox import __main__, downloads
from universal_inbox.app import create_app
from universal_inbox.intranet import Intranet, MobileTunnel
from universal_inbox.intranet_auth import COOKIE, IntranetAuth, derive
from universal_inbox.store import Store


OWNER = "http://127.0.0.1:42000"
AUTH = {"Authorization": "Bearer synthetic-owner"}
LATEST = downloads.LATEST_PATH
PREFIX = downloads.VERSIONS_PATH + VERSION + "/"
EXE = downloads.filenames(VERSION)[0]


@pytest.fixture
def catalogue(tmp_path):
    root = tmp_path / "downloads"
    approval, latest, directory, files = create_catalogue(root)
    return root, approval, latest, directory, files


def test_runtime_matches_released_contract():
    assert downloads.GATES == release_catalog.GATES
    assert downloads.AUDIT_KEYS == release_catalog.AUDIT_KEYS
    assert downloads.filenames(VERSION) == release_catalog.names(VERSION)
    assert downloads.MAX_ARTIFACT == release_catalog.MAX_ARTIFACT
    assert downloads.MAX_JSON == release_catalog.MAX_JSON


def test_loopback_downloads_are_opt_in_and_read_only(tmp_path, catalogue):
    root, approval, latest, _, files = catalogue
    with Store(tmp_path / "data") as store:
        app = create_app(store, 42000, "synthetic-owner")
        with TestClient(app, base_url=OWNER) as client:
            assert client.get(LATEST).status_code == 404
            assert client.get(PREFIX + EXE).status_code == 404
        app = create_app(store, 42000, "synthetic-owner", downloads=downloads.Downloads(root, approval))
        with TestClient(app, base_url=OWNER) as client:
            response = client.get(LATEST)
            assert response.status_code == 200 and response.json() == latest
            assert response.headers["cache-control"] == "no-store"
            assert "content-disposition" not in response.headers
            assert client.head(LATEST).headers["content-length"] == str(len(response.content))
            for name, data in files.items():
                reply = client.get(PREFIX + name)
                head = client.head(PREFIX + name)
                assert reply.status_code == head.status_code == 200
                assert reply.content == data and head.content == b""
                assert reply.headers["content-length"] == head.headers["content-length"] == str(len(data))
                assert reply.headers["content-disposition"] == f'attachment; filename="{name}"'
                assert reply.headers["cache-control"] == "no-store"
                assert reply.headers["x-content-type-options"] == "nosniff"
            assert client.post(LATEST).status_code == 404
            assert client.get(LATEST, headers={"Origin": "https://other.example"}).status_code == 403
            assert client.get("/api/items").status_code == 401
            assert client.get("/api/items", headers=AUTH).status_code == 200


@pytest.mark.parametrize("path", [
    "/downloads", "/downloads/latest.json/", "/downloads/latest.json?a=1", "/downloads/%6catest.json",
    "/downloads/versions/1.2.3/%6danifest.json", "/downloads/versions/1.2.3/%2Fmanifest.json",
    "/downloads/versions/1.2.3/%2e%2e/latest.json", "/downloads/versions/1.2.3/%5cmanifest.json",
    "/downloads/versions/1.2.3/MANIFEST.JSON", "/downloads/versions/1.2.3/artifact.exe",
    "/downloads/versions/01.2.3/manifest.json", "/downloads/versions/1.2.3-beta/manifest.json",
    "/downloads/versions/1.0.0/manifest.json", "/downloads/versions/1.2.3/manifest.json%00",
])
def test_no_filename_aliases_or_other_versions(tmp_path, catalogue, path):
    root, approval, *_ = catalogue
    with Store(tmp_path / "data") as store:
        app = create_app(store, 42000, "synthetic-owner", downloads=downloads.Downloads(root, approval))
        with TestClient(app, base_url=OWNER) as client:
            assert client.get(path).json()["error"]["code"] == "not_found"


def test_intranet_session_required_before_download_lookup(tmp_path, catalogue):
    from ipaddress import IPv4Address, IPv4Network

    root, approval, *_ = catalogue
    password = b"synthetic-intranet-password"
    salt = b"synthetic-salt!!"
    lan = Intranet(IPv4Address("192.168.56.44"), 19443, IPv4Network("192.168.56.0/24"))
    with Store(tmp_path / "data") as store:
        app = create_app(store, 42000, "synthetic-owner", android_web_app=True, intranet=lan,
                         intranet_auth=IntranetAuth(salt, derive(password, salt)),
                         downloads=downloads.Downloads(root, approval))
        with TestClient(app, base_url=lan.origin, client=("192.168.56.45", 12301)) as browser:
            assert browser.get(LATEST, headers=AUTH).status_code == 401
            assert browser.get(PREFIX + EXE, headers=AUTH).status_code == 401
            assert browser.get("/app-download.mjs").status_code == 401
            login = browser.post("/auth/login", headers={"Origin": lan.origin}, follow_redirects=False,
                                 data={"password": password.decode(), "destination": "/android/"})
            assert login.status_code == 303 and login.cookies.get(COOKIE)
            assert browser.get(LATEST).status_code == 200
            assert browser.get(PREFIX + EXE).content == WINDOWS_BYTES
            assert browser.get("/api/items", headers=AUTH).status_code == 404


def test_cloudflare_access_does_not_promote_mobile_visitor_to_owner(tmp_path, catalogue, access_fixture):
    root, approval, *_ = catalogue
    verifier, token, _ = access_fixture
    with Store(tmp_path / "data") as store:
        app = create_app(store, 42000, "synthetic-owner", android_web_app=True,
                         mobile_tunnel=MobileTunnel("inbox.example.com"), cloudflare_access=verifier,
                         downloads=downloads.Downloads(root, approval))
        with TestClient(app.mobile_socket, base_url="http://inbox.example.com") as browser:
            for path in (LATEST, PREFIX + EXE, "/app-download.mjs"):
                assert browser.get(path, headers=AUTH).status_code == 401
                assert browser.get(path, headers={ASSERTION_HEADER: "invalid"}).status_code == 401
                assert browser.get(path, headers={"Cookie": "CF_Authorization=" + token()}).status_code == 401
            headers = {ASSERTION_HEADER: token(), "Origin": ORIGIN, **AUTH}
            response = browser.get(LATEST, headers=headers)
            assert response.status_code == 200
            artifact = browser.get(PREFIX + EXE, headers=headers)
            assert artifact.content == WINDOWS_BYTES
            assert browser.get("/app-download.mjs", headers=headers).status_code == 200
            assert browser.get("/api/items", headers=headers).status_code == 404
            assert browser.get("/api/android/owner", headers=headers).status_code == 404
            assert browser.get(PREFIX + "arbitrary.exe", headers=headers).status_code == 404


@pytest.mark.parametrize("damage", ["missing", "approval", "pointer-version", "pointer-commit", "pointer-url",
                                    "pointer-size", "manifest-duplicate", "manifest-float", "manifest-depth",
                                    "manifest-oversized", "manifest-gate", "manifest-checksums", "oversize-claim",
                                    "artifact-bytes", "artifact-size", "hardlink", "wrong-case"])
def test_broken_catalogue_fails_closed(tmp_path, catalogue, damage):
    root, pin, latest, directory, files = catalogue
    pointer = root / "latest.json"
    manifest = directory / downloads.MANIFEST
    exe = directory / EXE
    if damage == "missing":
        pointer.unlink()
    elif damage == "approval":
        pin = "d" * 64
    elif damage == "pointer-version":
        latest["version"] = "2.0.0"
    elif damage == "pointer-commit":
        latest["source_commit"] = "d" * 40
    elif damage == "pointer-url":
        latest["artifacts"][0]["url"] = "https://other.example/fixture.exe"
    elif damage == "pointer-size":
        latest["artifacts"][0]["size"] = False
    elif damage.startswith("manifest-") or damage == "oversize-claim":
        data = files[downloads.MANIFEST]
        if damage == "manifest-duplicate":
            data = data.replace(b'"schema_version":1', b'"schema_version":1,"schema_version":1')
        elif damage == "manifest-float":
            data = data.replace(b'"schema_version":1', b'"schema_version":1.0')
        elif damage == "manifest-depth":
            data = b"[" * 2000 + b"0" + b"]" * 2000
        elif damage == "manifest-oversized":
            data += b" " * downloads.MAX_JSON
        else:
            obj = json.loads(data)
            if damage == "manifest-gate":
                obj["gates"]["app_download"] = "failed"
            elif damage == "manifest-checksums":
                fake = b"forged sums\n"
                (directory / downloads.SUMS).write_bytes(fake)
                artifact = {"size": len(fake), "sha256": sha256(fake).hexdigest()}
                obj["artifacts"][-1].update(artifact)
                latest["artifacts"][-1].update(artifact)
            else:
                obj["artifacts"][0]["size"] = latest["artifacts"][0]["size"] = downloads.MAX_ARTIFACT + 1
            data = release_catalog.json_bytes(obj)
        pin = latest["manifest_sha256"] = sha256(data).hexdigest()
        manifest.write_bytes(data)
    elif damage == "artifact-bytes":
        exe.write_bytes(b"x" * len(WINDOWS_BYTES))
    elif damage == "artifact-size":
        exe.write_bytes(WINDOWS_BYTES + b"x")
    elif damage == "hardlink":
        os.link(exe, tmp_path / "linked.exe")
    elif damage == "wrong-case":
        intermediate = exe.rename(exe.with_name("intermediate.exe"))
        intermediate.rename(exe.with_name(EXE.upper()))
    if damage.startswith(("pointer-", "manifest-")) or damage == "oversize-claim":
        pointer.write_bytes(release_catalog.json_bytes(latest))

    with Store(tmp_path / "data") as store:
        app = create_app(store, 42000, "synthetic-owner", downloads=downloads.Downloads(root, pin))
        with TestClient(app, base_url=OWNER) as client:
            for path in (LATEST, PREFIX + EXE):
                response = client.get(path)
                assert response.status_code == 404 and response.json()["error"]["code"] == "not_found"
                assert str(root) not in response.text and "other.example" not in response.text
            assert client.get("/api/health").status_code == 200


@pytest.mark.parametrize("entry", ["root", "versions", "version", "latest", "artifact"])
def test_symbolic_catalogue_aliases_are_rejected(tmp_path, catalogue, entry):
    root, approval, _, directory, _ = catalogue
    original = {"root": root, "versions": directory.parent, "version": directory,
                "latest": root / "latest.json", "artifact": directory / EXE}[entry]
    elsewhere = original.rename(tmp_path / "elsewhere")
    try:
        original.symlink_to(elsewhere, target_is_directory=elsewhere.is_dir())
    except OSError as exc:
        if os.name == "nt" and exc.winerror == 1314:
            pytest.skip("Windows symlink privilege unavailable")
        raise
    assert downloads.Downloads(root, approval).open(LATEST) is None


def test_same_length_mutation_and_path_replacement_revoke_fingerprint(catalogue):
    root, approval, _, directory, _ = catalogue
    server = downloads.Downloads(root, approval)
    exe = directory / EXE
    accepted = server.open(PREFIX + EXE)
    with accepted.pins:
        assert b"".join(accepted.chunks()) == WINDOWS_BYTES
    original = exe.stat()
    exe.write_bytes(b"z" * len(WINDOWS_BYTES))
    os.utime(exe, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert server.open(LATEST) is None
    assert server.open(PREFIX + EXE) is None
    replacement = exe.with_name("replacement.exe")
    replacement.write_bytes(WINDOWS_BYTES)
    replacement.replace(exe)
    assert server.open(LATEST) is None
    restarted = downloads.Downloads(root, approval).open(PREFIX + EXE)
    with restarted.pins:
        assert b"".join(restarted.chunks()) == WINDOWS_BYTES


def test_stream_cannot_read_replacement_or_in_place_mutation(catalogue):
    root, approval, _, directory, _ = catalogue
    server = downloads.Downloads(root, approval)
    exe = directory / EXE
    accepted = server.open(PREFIX + EXE)
    with accepted.pins:
        replacement = exe.with_name("replacement.exe")
        replacement.write_bytes(b"y" * len(WINDOWS_BYTES))
        if os.name == "nt":
            with pytest.raises(PermissionError):
                replacement.replace(exe)
            with pytest.raises(PermissionError):
                exe.write_bytes(b"z" * len(WINDOWS_BYTES))
            assert b"".join(accepted.chunks()) == WINDOWS_BYTES
            return
        replacement.replace(exe)
        with pytest.raises(downloads.CatalogueUnavailable):
            next(accepted.chunks())
    exe.write_bytes(WINDOWS_BYTES)
    accepted = downloads.Downloads(root, approval).open(PREFIX + EXE)
    with accepted.pins:
        exe.write_bytes(b"z" * len(WINDOWS_BYTES))
        with pytest.raises(downloads.CatalogueUnavailable):
            next(accepted.chunks())


def freeze_catalogue_timestamps(monkeypatch):
    fingerprint = downloads._fingerprint

    def stable_timestamps(info):
        return (*fingerprint(info)[:-2], None, None)

    monkeypatch.setattr(downloads, "_fingerprint", stable_timestamps)


def test_catalogue_rechecks_bytes_when_timestamps_stay_unchanged(catalogue, monkeypatch):
    freeze_catalogue_timestamps(monkeypatch)
    root, approval, _, directory, _ = catalogue
    server = downloads.Downloads(root, approval)
    checked = server.open(LATEST)
    assert checked is not None
    with checked.pins:
        assert checked.data
    (directory / EXE).write_bytes(b"x" * len(WINDOWS_BYTES))
    assert server.open(LATEST) is None
    assert server.open(PREFIX + EXE) is None


@pytest.mark.parametrize("completed_blocks", [0, 1])
def test_stream_checks_bytes_when_timestamps_stay_unchanged(catalogue, monkeypatch, completed_blocks):
    freeze_catalogue_timestamps(monkeypatch)
    monkeypatch.setattr(downloads, "CHUNK_BYTES", 8)
    root, approval, _, directory, _ = catalogue
    server = downloads.Downloads(root, approval)
    accepted = server.open(PREFIX + EXE)
    assert accepted is not None
    with accepted.pins:
        blocks = accepted.chunks()
        offset = completed_blocks * downloads.CHUNK_BYTES
        if completed_blocks:
            assert next(blocks) == WINDOWS_BYTES[:offset]

        def mutate():
            with (directory / EXE).open("r+b") as file:
                file.seek(offset)
                file.write(b"x")

        if os.name == "nt":
            with pytest.raises(PermissionError):
                mutate()
            assert b"".join(blocks) == WINDOWS_BYTES[offset:]
        else:
            mutate()
            with pytest.raises(downloads.CatalogueUnavailable):
                next(blocks)


@pytest.mark.parametrize("args", [
    ["--downloads-dir", "relative"], ["--downloads-manifest-sha256", "invalid"],
    ["--downloads-dir", "relative", "--downloads-manifest-sha256", "b" * 64],
    ["--downloads-dir", str(Path.cwd()), "--downloads-manifest-sha256", "B" * 64],
])
def test_bad_cli_pair_is_redacted(args, monkeypatch, capsys):
    monkeypatch.setattr(__main__.logging, "disable", lambda _: None)
    monkeypatch.setattr(sys, "argv", ["universal-inbox", *args])
    assert __main__.main() == 1
    assert capsys.readouterr() == ("INBOX_START_FAILED\n", "")


def test_cli_passes_its_independent_pin(tmp_path, monkeypatch):
    root = tmp_path / "downloads"
    monkeypatch.setattr(__main__.logging, "disable", lambda _: None)
    monkeypatch.setattr(sys, "argv", ["universal-inbox", "--downloads-dir", str(root),
                                    "--downloads-manifest-sha256", "d" * 64])

    def capture(options):
        assert options.downloads.root == root and options.downloads.approval == "d" * 64
        return True

    monkeypatch.setattr(__main__, "run", capture)
    assert __main__.main() == 0
