from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from ipaddress import IPv4Address, IPv4Network
import sqlite3
import sys

import pytest
from fastapi.testclient import TestClient

from universal_inbox import __main__ as cli
from universal_inbox.app import create_app
from universal_inbox.import_catalog import CatalogStatus
from universal_inbox.import_review import ImportReview, LOCAL, MAX_FILES, MAX_JSON_BYTES, MAX_SAFE_INTEGER
from universal_inbox.import_contract import SourceConnection
from universal_inbox.intranet import Intranet, MobileTunnel
from universal_inbox.intranet_auth import IntranetAuth, derive
from universal_inbox.store import Store


PORT = 42000
ORIGIN = f"http://127.0.0.1:{PORT}"
TOKEN = "synthetic-owner"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
WRITE = {**AUTH, "Origin": ORIGIN}
PREFIX = "/api/import/"


def post(client, route, payload):
    return client.post(PREFIX + route, headers=WRITE, json=payload)


def get(client, route, **params):
    return client.get(PREFIX + route, headers=AUTH, params=params)


def file(path="alpha/a.txt", size=10, modified=100):
    return {"path": path, "size_bytes": size, "last_modified": modified}


def folder(*files, name="Projekt", source=None):
    return {"name": name, "files": list(files), **({"source": source} if source else {})}


def change(item, choice, **fields):
    return {"id": item["id"], "revision": item["revision"], "choice": choice, **fields}


def decisions(state, *changes):
    return {"source": state["source"]["id"], "publication": state["publication"],
            "selection_etag": state["selection_etag"], "decisions": list(changes)}


def assert_error(response, status, code):
    assert response.status_code == status
    assert set(response.json()) == {"error"}
    assert set(response.json()["error"]) == {"code", "message"}
    assert response.json()["error"]["code"] == code


@pytest.fixture
def api(tmp_path):
    class ForbiddenConnector:
        def __getattr__(self, _name):
            pytest.fail("Import review reached a provider")

    with Store(tmp_path / "inbox") as store:
        review = ImportReview(store.root / "import-review", demo=True)
        app = create_app(store, PORT, TOKEN, import_review=review, android_web_app=True,
                         nextcloud=ForbiddenConnector(), paperless=ForbiddenConnector(), paperless_auto=True)
        with TestClient(app, base_url=ORIGIN) as client:
            yield client, store, review


def test_review_is_disabled_without_opt_in(tmp_path):
    with Store(tmp_path / "inbox") as store:
        with TestClient(create_app(store, PORT, TOKEN), base_url=ORIGIN) as client:
            assert client.get("/api/capabilities", headers=AUTH).json()["import_review"] == {"enabled": False, "demo": False}
            assert_error(get(client, "sources"), 404, "not_found")
            assert post(client, "folders", folder(file())).status_code in (404, 405)
        assert not (store.root / "import-review").exists()
        review = ImportReview(store.root / "import-review")
        with TestClient(create_app(store, PORT, TOKEN, import_review=review), base_url=ORIGIN) as client:
            assert client.get("/api/capabilities", headers=AUTH).json()["import_review"] == {"enabled": True, "demo": False}
            assert get(client, "sources").json() == {"sources": []}


def test_cli_demo_requires_review(monkeypatch, capsys):
    calls = []

    def run(options):
        calls.append((options.import_review, options.import_demo))
        return True

    monkeypatch.setattr(cli, "run", run)
    monkeypatch.setattr(sys, "argv", ["inbox", "--import-demo"])
    assert cli.main() == 1
    assert capsys.readouterr().out.strip() == "INBOX_START_FAILED"
    assert calls == []
    for flags in [[], ["--import-review"], ["--import-review", "--import-demo"]]:
        monkeypatch.setattr(sys, "argv", ["inbox", *flags])
        assert cli.main() == 0
    assert calls == [(False, False), (True, False), (True, True)]


def test_cli_local_source_requires_local_review(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(cli, "run", lambda options: calls.append(options.import_local_root) or True)
    flag = ["--import-local-root", "synthetic"]
    for options in ([], ["--import-review", "--pod-pilot"]):
        monkeypatch.setattr(sys, "argv", ["inbox", *options, *flag])
        assert cli.main() == 1
        assert capsys.readouterr().out.strip() == "INBOX_START_FAILED"
    assert calls == []
    monkeypatch.setattr(sys, "argv", ["inbox", "--import-review", *flag])
    assert cli.main() == 0
    assert [path.name for path in calls] == ["synthetic"]


def test_filesystem_catalog_pages_preview_invalidation_and_exact_reopen(tmp_path):
    from filesystem_review_fixture import ARCHIVE_FILES, create_source, text_bytes
    from universal_inbox.import_filesystem import FilesystemImport

    source = tmp_path / "Synthetic source"
    create_source(source)
    folder_route, review_route = "filesystem/folder", "filesystem/review"
    target = tmp_path / "inbox"

    def start_review(store):
        review = ImportReview(store.root / "import-review", filesystem=FilesystemImport(source, target))
        return TestClient(create_app(store, PORT, TOKEN, import_review=review), base_url=ORIGIN)

    def open_archive(client):
        root = get(client, folder_route).json()
        folder_id = next(row["id"] for row in root["folders"] if row["name"] == "Archiv")
        folder_listing = get(client, folder_route, folder=folder_id).json()
        assert folder_listing["file_count"] == ARCHIVE_FILES + 1
        assert [child["name"] for child in folder_listing["folders"]] == ["Unterordner"]
        return folder_id

    before = (source / "Archiv" / "Datei 0001.txt").stat().st_mtime_ns
    with Store(target) as store, start_review(store) as client:
        assert get(client, "sources").json() == {
            "sources": [], "filesystem": {"configured": True, "label": source.name},
        }
        assert_error(client.get(PREFIX + folder_route), 401, "unauthorized")
        assert_error(get(client, folder_route, folder=str(source)), 400, "invalid_request")
        assert_error(get(client, folder_route, page=0), 409, "import_conflict")
        archive = open_archive(client)
        assert get(client, "sources").json()["sources"] == []
        assert_error(client.post(PREFIX + review_route, headers=AUTH, json={"folder": archive}),
                     403, "invalid_origin")
        state = post(client, review_route, {"folder": archive}).json()
        assert state["source"]["kind"] == "local_filesystem"
        assert state["page"] == {"index": 0, "count": 9, "size": 200, "total": 1602}
        assert state["summary"]["files"] == ARCHIVE_FILES + 1
        source_id = state["source"]["id"]
        first, second = state["items"][:2]
        params = dict(source=source_id, publication=state["publication"], item=first["id"])
        preview = get(client, "preview", **params)
        assert preview.content == text_bytes(1)
        assert preview.headers["content-type"] == "application/octet-stream"
        final = get(client, "catalog", source=source_id, page=8).json()
        assert len(final["items"]) == 2 and final["items"][-1]["name"] == "Vorschau.pdf"
        changed = post(client, "decisions", decisions(state, change(first, "take"), change(second, "later"))).json()
        undone = post(client, "decisions", {**decisions(changed, change(first, None)), "page": 8}).json()
        assert undone["page"]["index"] == 8 and undone["summary"]["later"] == 1
        assert (source / "Archiv" / "Datei 0001.txt").stat().st_mtime_ns == before
        assert str(source.absolute()) not in client.get(PREFIX + "sources", headers=AUTH).text

    with Store(target) as store, start_review(store) as client:
        assert_error(get(client, "catalog", source=source_id), 404, "not_found")
        archive = open_archive(client)
        reopened = post(client, review_route, {"folder": archive}).json()
        assert reopened["source"]["id"] == source_id
        assert reopened["summary"]["later"] == 1
        (source / "Archiv" / "Datei 0001.txt").write_bytes(b"different synthetic revision\n")
        params["publication"] = reopened["publication"]
        assert_error(get(client, "preview", **params), 409, "import_conflict")
        assert get(client, "catalog", source=source_id).json()["source"]["status"] == "unavailable"
        assert_error(post(client, review_route, {"folder": archive}), 409, "import_conflict")
        archive = open_archive(client)
        refreshed = post(client, review_route, {"folder": archive}).json()
        assert refreshed["items"][0]["revision"] != first["revision"]
        assert refreshed["summary"]["later"] == 1


def test_filesystem_folder_overflow_has_fixed_reason_and_cannot_publish(tmp_path, monkeypatch):
    from universal_inbox import import_filesystem as filesystem

    root = tmp_path / "source"
    root.mkdir()
    (root / "a.txt").touch()
    (root / "b.txt").touch()
    monkeypatch.setattr(filesystem, "MAX_SCANNED", 1)
    target = tmp_path / "target"
    with Store(target) as store:
        review = ImportReview(store.root / "import-review", filesystem=filesystem.FilesystemImport(root, target))
        with TestClient(create_app(store, PORT, TOKEN, import_review=review), base_url=ORIGIN) as client:
            listing = get(client, "filesystem/folder").json()
            assert listing["status"] == "incomplete" and listing["error_code"] == "import_filesystem_limit"
            assert listing["file_count"] == 0 and listing["folders"] == []
            assert_error(post(client, "filesystem/review", {"folder": listing["folder"]["id"]}),
                         422, "import_filesystem_limit")
            assert get(client, "sources").json()["sources"] == []


def test_filesystem_partial_listing_allows_verified_children_without_partial_review(tmp_path, monkeypatch):
    from universal_inbox import import_filesystem as filesystem

    root = tmp_path / "source"
    for name in ("Verified child", "Unverified child"):
        child = root / name
        child.mkdir(parents=True)
        (child / "sample.txt").write_bytes(b"Synthetic child sample.\n")
    (root / "visible.txt").write_bytes(b"Synthetic visible sample.\n")
    (root / "denied.txt").write_bytes(b"Synthetic denied sample.\n")
    target = tmp_path / "target"
    folder_route, review_route = "filesystem/folder", "filesystem/review"

    with Store(target) as store:
        review = ImportReview(store.root / "import-review", filesystem=filesystem.FilesystemImport(root, target))
        with TestClient(create_app(store, PORT, TOKEN, import_review=review), base_url=ORIGIN) as client:
            def publish_child(name):
                at_root = get(client, folder_route).json()
                child = next(row for row in at_root["folders"] if row["name"] == name)
                listed = get(client, folder_route, folder=child["id"]).json()
                published = post(client, review_route, {"folder": listed["folder"]["id"]}).json()
                return published["source"]["id"], child["id"]

            verified_id, _ = publish_child("Verified child")
            unverified_id, former_handle = publish_child("Unverified child")
            at_root = get(client, folder_route).json()
            root_state = post(client, review_route, {"folder": at_root["folder"]["id"]}).json()
            root_id = root_state["source"]["id"]
            real_stat = filesystem._NATIVE.stat

            def deny_some(directory, name):
                if directory.path == root and name in {"Unverified child", "denied.txt"}:
                    raise PermissionError("untrusted diagnostic detail")
                return real_stat(directory, name)

            monkeypatch.setattr(filesystem._NATIVE, "stat", staticmethod(deny_some))
            response = get(client, folder_route)
            partial = response.json()
            assert partial["status"] == "incomplete" and partial["error_code"] == "import_filesystem_incomplete"
            assert partial["unreadable"] == 2 and partial["file_count"] == 0
            visible, = partial["folders"]
            assert visible["name"] == "Verified child"
            assert "Unverified child" not in response.text and "denied.txt" not in response.text
            assert "visible.txt" not in response.text and "untrusted" not in response.text
            assert get(client, folder_route, page=0).json() == partial
            assert_error(get(client, folder_route, folder=former_handle), 404, "not_found")
            assert_error(post(client, review_route, {"folder": partial["folder"]["id"]}),
                         409, "import_filesystem_incomplete")
            assert get(client, "catalog", source=root_id).json()["source"]["status"] == "incomplete"
            assert get(client, "catalog", source=unverified_id).json()["source"]["status"] == "unavailable"
            assert get(client, "catalog", source=verified_id).json()["source"]["status"] == "available"
            listed = get(client, folder_route, folder=visible["id"]).json()
            assert listed["status"] == "available" and listed["file_count"] == 1
            published = post(client, review_route, {"folder": listed["folder"]["id"]}).json()
            assert published["source"]["id"] == verified_id
            assert published["items"][0]["name"] == "sample.txt"


def test_owner_authorization_and_exact_write_origin(api):
    client, _, _ = api
    data = folder(file())
    assert_error(client.get(PREFIX + "sources"), 401, "unauthorized")
    assert_error(client.post(PREFIX + "folders", headers={"Origin": ORIGIN}, json=data), 401, "unauthorized")
    assert_error(client.post(PREFIX + "folders", headers=AUTH, json=data), 403, "invalid_origin")
    for origin in ("null", "https://example.com", ORIGIN + "/"):
        assert_error(client.post(PREFIX + "folders", headers={**AUTH, "Origin": origin}, json=data), 403, "invalid_origin")
    headers = [*AUTH.items(), ("Origin", ORIGIN), ("Origin", ORIGIN)]
    assert_error(client.post(PREFIX + "decisions", headers=headers, json={}), 403, "invalid_origin")
    assert all(source["kind"] == "test" for source in get(client, "sources").json()["sources"])


@pytest.mark.parametrize("mobile", [False, True])
def test_review_is_outside_mobile_and_lan_boundaries(tmp_path, mobile):
    from universal_inbox.import_filesystem import FilesystemImport

    salt = b"synthetic-salt!!"
    password = b"synthetic-password"
    auth = IntranetAuth(salt, derive(password, salt))
    lan = Intranet(IPv4Address("192.168.56.44"), 19443, IPv4Network("192.168.56.0/24"))
    tunnel = MobileTunnel("inbox.example.com")
    source = tmp_path / "synthetic"
    source.mkdir()
    with Store(tmp_path / "inbox") as store:
        review = ImportReview(store.root / "import-review", demo=True, nextcloud_host="archive.example.test",
                              filesystem=FilesystemImport(source, store.root))
        app = create_app(store, PORT, TOKEN, import_review=review, android_web_app=True, intranet_auth=auth,
                         mobile_tunnel=tunnel if mobile else None, intranet=None if mobile else lan)
        endpoint = app.mobile_socket if mobile else app
        base_url = "http://inbox.example.com" if mobile else lan.origin
        origin = tunnel.origin if mobile else lan.origin
        with TestClient(endpoint, base_url=base_url, client=("192.168.56.45", 12301)) as phone:
            assert_error(get(phone, "sources"), 404, "not_found")
            assert_error(phone.get("/api/capabilities", headers=AUTH), 404, "not_found")
            assert_error(phone.post(PREFIX + "folders", headers={**AUTH, "Origin": origin}, json=folder(file())),
                         404, "not_found")
            assert_error(phone.post(PREFIX + "nextcloud/connect", headers={**AUTH, "Origin": origin},
                                    json={"username": "synthetic-user", "app_password": "synthetic-app-password"}),
                         404, "not_found")
            assert_error(get(phone, "nextcloud/folder"), 404, "not_found")
            assert_error(get(phone, "filesystem/folder"), 404, "not_found")
            assert_error(phone.post(PREFIX + "filesystem/review", headers={**AUTH, "Origin": origin},
                                    json={"folder": "0" * 32}), 404, "not_found")


def test_two_synthetic_sources_supported_previews_and_no_inbox_side_effects(api):
    client, store, _ = api
    assert client.get("/api/capabilities", headers=AUTH).json()["import_review"] == {"enabled": True, "demo": True}
    sources = get(client, "sources").json()["sources"]
    assert {source["label"] for source in sources} == {"Testdateien", "Testdokumente"}
    assert all(source["kind"] == "test" and source["status"] == "available" for source in sources)
    media = set()
    for source in sources:
        assert_error(post(client, "folders", folder(file(), source=source["id"])), 400, "invalid_request")
        state = get(client, "catalog", source=source["id"]).json()
        assert state["source"] == source
        assert state["capabilities"] == {"download_binary": True, "export_media_types": []}
        total_bytes = 0
        for item in state["items"]:
            params = dict(source=source["id"], item=item["id"], publication=state["publication"])
            response = get(client, "preview", **params)
            if item["preview"] == "unavailable":
                assert item["conflict"] == "native_unavailable"
                assert item["size_bytes"] is None
                assert_error(response, 404, "not_found")
                unchanged = post(client, "decisions", decisions(state, change(state["items"][0], "skip"), change(item, "take")))
                assert_error(unchanged, 422, "import_take_unavailable")
                assert get(client, "catalog", source=source["id"]).json() == state
                continue
            assert item["preview"] == "server" and response.status_code == 200
            assert len(response.content) == item["size_bytes"]
            total_bytes += len(response.content)
            assert sha256(response.content).hexdigest() == item["revision"]
            assert response.headers["cache-control"] == "no-store"
            media.add(response.headers["content-type"].split(";")[0])
            assert_error(get(client, "preview", **{**params, "publication": "0" * 32}), 409, "import_conflict")
        assert state["summary"]["total_bytes"] == total_bytes
        saved = post(client, "decisions", decisions(state, change(state["items"][0], "take"))).json()
        assert saved["summary"]["total_bytes"] == total_bytes
        assert saved["summary"]["selected_bytes"] == state["items"][0]["size_bytes"]
        assert saved["items"][0]["target_path"] == state["items"][0]["path"]
    assert media == {"text/plain", "image/png", "application/pdf"}
    assert client.get("/api/items", headers=AUTH).json()["total"] == 0
    with sqlite3.connect(store.database) as db:
        for table in ("items", "paperless_imports", "paperless_automatic", "nextcloud_transfers"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
    db.close()
    assert list(store.originals.iterdir()) == []
    assert list(store.staging.iterdir()) == []


def test_folder_review_reopen_refresh_and_undo_without_server_file_access(api):
    client, store, _ = api
    files = [file("Projekt/a.txt", 13), file("beta/c.txt", 17), file("Projekt/b.txt", 11)]
    response = post(client, "folders", folder(*files))
    assert response.status_code == 200
    staged = response.json()
    source = staged["source"]["id"]
    a, c, b = staged["items"]
    assert [(item["path"], item["preview"]) for item in staged["items"]] == [(f["path"], "local") for f in files]
    assert a["id"] == sha256(files[0]["path"].encode()).hexdigest()
    assert_error(get(client, "preview", source=source, item=a["id"], publication=staged["publication"]), 404, "not_found")
    saved = post(client, "decisions", decisions(staged, change(a, "take", target_path="BÜRO/Straße.txt"),
                                                 change(b, "take", target_path="bu\u0308ro/STRASSE.txt"), change(c, "later"))).json()
    assert saved["selection_etag"] != staged["selection_etag"]
    assert saved["summary"] == {"files": 3, "total_bytes": 41, "selected": 2, "selected_bytes": 24,
                                "undecided": 0, "later": 1, "skipped": 0, "conflicts": 2}
    assert [item["conflict"] for item in saved["items"]] == ["target_collision", None, "target_collision"]
    assert_error(post(client, "decisions", decisions(staged, change(a, "skip"))), 409, "import_conflict")
    undone = post(client, "decisions", decisions(saved, change(c, None), change(b, "skip"))).json()
    assert [item["choice"] for item in undone["items"]] == ["take", None, "skip"]
    assert undone["summary"]["conflicts"] == 0

    reopened = ImportReview(store.root / "import-review")
    with TestClient(create_app(store, PORT, TOKEN, import_review=reopened), base_url=ORIGIN) as later:
        assert get(later, "sources").json() == {"sources": [undone["source"]]}
        assert get(later, "catalog", source=source).json() == undone
        assert_error(post(later, "folders", folder(*files, name="Other", source=source)), 409, "import_conflict")
        changed = post(later, "folders", folder({**files[0], "last_modified": 101}, *files[1:], source=source)).json()
        assert changed["source"]["id"] == source and changed["source"]["label"] == "Projekt"
        assert changed["publication"] != undone["publication"]
        assert changed["items"][0]["id"] == a["id"] and changed["items"][0]["revision"] != a["revision"]
        assert changed["stale_decisions"] == [{"id": a["id"], "revision": a["revision"], "choice": "take"}]
        assert [item["choice"] for item in changed["items"]] == [None, None, "skip"]
        assert_error(post(later, "decisions", decisions(undone, change(b, None))), 409, "import_conflict")
        assert_error(post(later, "decisions", decisions(changed, change(b, None), change(a, "skip"))),
                     409, "import_conflict")
        assert get(later, "catalog", source=source).json() == changed


def test_current_catalog_survives_failure_and_rejects_decisions(api):
    client, _, review = api
    state = post(client, "folders", folder(file())).json()
    item = state["items"][0]
    state = post(client, "decisions", decisions(state, change(item, "later"))).json()
    source = state["source"]["id"]
    review._catalog.record_unavailable(SourceConnection(LOCAL, source), CatalogStatus.INCOMPLETE)
    failure = get(client, "catalog", source=source).json()
    assert failure["source"]["status"] == "incomplete"
    assert failure["publication"] == state["publication"]
    assert failure["items"][0]["preview"] == "unavailable" and failure["items"][0]["choice"] == "later"
    assert_error(post(client, "decisions", decisions(failure, change(item, None))), 409, "import_conflict")


def test_concurrent_writes_from_same_selection_commit_only_once(api):
    client, _, _ = api
    state = post(client, "folders", folder(file(), file("b.txt"))).json()
    payloads = [decisions(state, change(item, "take")) for item in state["items"]]
    with ThreadPoolExecutor(max_workers=2) as workers:
        responses = list(workers.map(lambda payload: post(client, "decisions", payload), payloads))
    assert sorted(response.status_code for response in responses) == [200, 409]
    assert get(client, "catalog", source=state["source"]["id"]).json()["summary"]["selected"] == 1


@pytest.mark.parametrize("path", ["", "../a.txt", "/a.txt", "a//b", "a\\b", "D:/a", "a./b", "aux.txt",
                                  "a\u200d.txt", "ü" * 128, "/".join(["a" * 200] * 6)])
def test_nonportable_paths_rejected(api, path):
    client, _, _ = api
    assert_error(post(client, "folders", folder(file(path))), 400, "invalid_request")


def test_strict_body_bounds_and_scalar_validation(api):
    client, _, _ = api
    for data in [[], {}, folder(), folder(file(), name="C:/"), folder(file(), name=None), folder(file(), file()),
                 folder(file(size=True)), folder(file(size=-1)), folder(file(size=1.0)),
                 folder(file(modified=MAX_SAFE_INTEGER + 1)), folder(file(size=MAX_SAFE_INTEGER), file("b", size=1)),
                 folder(*[file(f"{index}.txt") for index in range(MAX_FILES + 1)]),
                 {**folder(file()), "provider": "nextcloud"}, {**folder(file()), "source": None},
                 folder({**file(), "bytes": "synthetic"})]:
        assert_error(post(client, "folders", data), 400, "invalid_request")
    json_headers = {**WRITE, "Content-Type": "application/json"}
    for body in [b"", b"{", b"\xff", b'{"name":"a","name":"b","files":[]}', b'{"name":NaN,"files":[]}']:
        assert_error(client.post(PREFIX + "folders", headers=json_headers, content=body), 400, "invalid_request")
    assert_error(client.post(PREFIX + "folders", headers=WRITE, content=b"{}"), 400, "invalid_request")
    for headers, body in [(json_headers, b" " * (MAX_JSON_BYTES + 1)),
                          (json_headers, iter([b" " * MAX_JSON_BYTES, b" "]))]:
        assert_error(client.post(PREFIX + "folders", headers=headers, content=body), 413, "import_request_too_large")
    assert_error(client.post(PREFIX + "folders", headers={**json_headers, "Content-Length": "1"}, content=b"{}"),
                 400, "invalid_request")
    assert_error(get(client, "catalog", source="/tmp/synthetic.pdf"), 400, "invalid_request")
    assert_error(get(client, "catalog", source="0" * 32), 404, "not_found")
    assert_error(client.get(PREFIX + "catalog?source=a&source=b", headers=AUTH), 400, "invalid_request")
    assert all(source["kind"] == "test" for source in get(client, "sources").json()["sources"])


def test_malformed_decision_batch_leaves_selection_alone(api):
    client, _, _ = api
    state = post(client, "folders", folder(file(), file("b.txt"))).json()
    a, b = state["items"]
    state = post(client, "decisions", decisions(state, change(a, "later"))).json()
    for row in [change(b, "take", target_path="../archive.txt"), change(b, "skip", target_path=None),
                change(b, "take", target_path=True), change(b, []), change(b, "archive"),
                {**change(b, "take"), "revision": True}, {**change(b, "later"), "export_media_type": "text/plain"},
                change(a, "skip")]:
        assert_error(post(client, "decisions", decisions(state, change(a, None), row)), 400, "invalid_request")
    assert get(client, "catalog", source=state["source"]["id"]).json() == state

def test_cli_nextcloud_import_requires_local_review_and_a_dns_host(monkeypatch, capsys):
    from nextcloud_review_fixture import HOST

    calls = []
    monkeypatch.setattr(cli, "run", lambda options: calls.append(options.import_nextcloud_host) or True)
    for options in ([], ["--import-review", "--pod-pilot"]):
        monkeypatch.setattr(sys, "argv", ["inbox", *options, "--import-nextcloud-host", HOST])
        assert cli.main() == 1
        assert capsys.readouterr().out.strip() == "INBOX_START_FAILED"
    monkeypatch.setattr(sys, "argv", ["inbox", "--import-review", "--import-nextcloud-host", "https://" + HOST])
    assert cli.main() == 1
    assert capsys.readouterr().out.strip() == "INBOX_START_FAILED"
    monkeypatch.setattr(sys, "argv", ["inbox", "--import-review", "--import-nextcloud-host", HOST.upper()])
    assert cli.main() == 0
    assert calls == [HOST]


def test_nextcloud_routes_lazy_navigation_paging_and_account_bound_choices(tmp_path):
    import json

    from nextcloud_review_fixture import ARCHIVE_FILES, HOST, PASSWORD, fixture_transport

    database = tmp_path / "inbox"
    metrics = tmp_path / "metrics.json"
    login = {"username": "fixture-user", "app_password": PASSWORD}
    folder_route = "nextcloud/folder"
    review_route = "nextcloud/review"

    with Store(database) as store:
        directory = store.root / "import-review"
        with TestClient(create_app(store, PORT, TOKEN, import_review=ImportReview(
            directory, nextcloud_host=HOST, nextcloud_transport=fixture_transport(metrics),
        )), base_url=ORIGIN) as client:
            assert get(client, "sources").json() == {
                "sources": [], "nextcloud": {"configured": True, "connected": False, "origin": "https://" + HOST},
            }
            assert_error(client.post(PREFIX + "nextcloud/connect", headers={"Origin": ORIGIN}, json=login),
                         401, "unauthorized")
            assert_error(client.post(PREFIX + "nextcloud/connect", headers=AUTH, json=login), 403, "invalid_origin")
            assert_error(get(client, folder_route), 409, "import_nextcloud_disconnected")
            assert not metrics.exists()
            invalid = post(client, "nextcloud/connect", {**login, "app_password": "fake-invalid"})
            assert_error(invalid, 403, "import_nextcloud_access_denied")
            assert "fake-invalid" not in invalid.text
            assert post(client, "nextcloud/connect", login).json() == {"connected": True}
            assert_error(get(client, folder_route, page=0), 409, "import_conflict")
            assert json.loads(metrics.read_text(encoding="utf-8"))["propfind"] == 2
            listing = get(client, folder_route).json()
            folders = {entry["name"]: entry["id"] for entry in listing["folders"]}
            assert set(folders) == {"Archiv", "Leer", "Ohne Zugriff", "Ordnerliste"}
            assert listing["file_count"] == 1
            branch = get(client, folder_route, folder=folders["Archiv"]).json()
            assert branch["file_count"] == ARCHIVE_FILES + 1
            assert [entry["name"] for entry in branch["folders"]] == ["Unterordner"]
            assert get(client, "sources").json()["sources"] == []
            assert json.loads(metrics.read_text(encoding="utf-8"))["get"] == 0
            assert json.loads(metrics.read_text(encoding="utf-8"))["nested_folder_propfind"] == 0

            state = post(client, review_route, {"folder": branch["folder"]["id"]}).json()
            source_id = state["source"]["id"]
            assert state["source"]["label"] == "Nextcloud / Archiv"
            assert state["summary"]["files"] == ARCHIVE_FILES + 1
            assert state["page"] == {"index": 0, "count": 9, "total": ARCHIVE_FILES + 1, "size": 200}
            assert len(state["items"]) == 200
            first = state["items"][0]
            assert first["path"] == "Archiv/0001.txt"
            second = get(client, "catalog", source=source_id, page=1).json()
            assert second["publication"] == state["publication"]
            assert second["selection_etag"] == state["selection_etag"]
            assert second["items"][0]["path"] == "Archiv/0201.txt"
            assert_error(get(client, "catalog", source=source_id, page=9), 409, "import_conflict")
            picked = post(client, "decisions", {**decisions(second, change(second["items"][0], "take")), "page": 1})
            assert picked.json()["page"]["index"] == 1
            assert picked.json()["items"][0]["choice"] == "take"
            assert picked.json()["summary"]["selected"] == 1

            preview = get(client, "preview", source=source_id, item=first["id"], publication=state["publication"])
            assert preview.status_code == 200
            assert preview.text == "Synthetischer Nextcloud-Text 0001.\n"
            assert preview.headers["content-type"] == "application/octet-stream"
            assert preview.headers["content-disposition"] == "attachment"
            assert preview.headers["cache-control"] == "no-store"

            root = get(client, folder_route).json()
            folders = {entry["name"]: entry["id"] for entry in root["folders"]}
            many = get(client, folder_route, folder=folders["Ordnerliste"]).json()
            assert len(many["folders"]) == 200
            more = get(client, folder_route, folder=many["folder"]["id"], page=1).json()
            assert [entry["name"] for entry in more["folders"]] == ["Ordner 0201"]
            again = get(client, folder_route, folder=many["folder"]["id"], page=0).json()
            assert again == many
            assert json.loads(metrics.read_text(encoding="utf-8"))["folderlist_propfind"] == 1
            assert get(client, folder_route, folder=many["folder"]["id"]).json() == many
            assert json.loads(metrics.read_text(encoding="utf-8"))["folderlist_propfind"] == 2
            folders = {entry["name"]: entry["id"] for entry in get(client, folder_route).json()["folders"]}
            denied = get(client, folder_route, folder=folders["Ohne Zugriff"]).json()
            assert denied["status"] == "access_denied" and denied["page"]["total"] == 0
            assert_error(post(client, review_route, {"folder": denied["folder"]["id"]}),
                         403, "import_nextcloud_access_denied")
            folders = {entry["name"]: entry["id"] for entry in get(client, folder_route).json()["folders"]}
            empty = get(client, folder_route, folder=folders["Leer"]).json()
            assert empty["status"] == "available" and empty["file_count"] == 0
            stage_empty = post(client, review_route, {"folder": empty["folder"]["id"]}).json()
            assert stage_empty["summary"]["files"] == 0 and stage_empty["items"] == []

            assert post(client, "nextcloud/disconnect", {}).json() == {"connected": False}
            retained = get(client, "catalog", source=source_id, page=1).json()
            assert retained["source"]["status"] == "unavailable"
            assert retained["items"][0]["choice"] == "take"
            assert_error(get(client, "preview", source=source_id, item=first["id"], publication=state["publication"]),
                         409, "import_conflict")
            assert_error(post(client, "decisions", decisions(retained, change(retained["items"][0], "later"))),
                         409, "import_conflict")

        with TestClient(create_app(store, PORT, TOKEN, import_review=ImportReview(
            directory, nextcloud_host=HOST, nextcloud_transport=fixture_transport(metrics),
        )), base_url=ORIGIN) as client:
            assert get(client, "catalog", source=source_id).json()["source"]["status"] == "unavailable"
            assert post(client, "nextcloud/connect", {**login, "username": "fixture-other"}).status_code == 200
            assert_error(get(client, "catalog", source=source_id), 404, "not_found")
            folders = get(client, folder_route).json()["folders"]
            branch = get(client, folder_route, folder=next(entry["id"] for entry in folders if entry["name"] == "Archiv"))
            changed_account = post(client, review_route, {"folder": branch.json()["folder"]["id"]}).json()
            assert changed_account["source"]["id"] != source_id and changed_account["summary"]["selected"] == 0
            assert post(client, "nextcloud/connect", login).json() == {"connected": True}
            assert_error(get(client, folder_route, folder=branch.json()["folder"]["id"]), 404, "not_found")
            folders = get(client, folder_route).json()["folders"]
            branch = get(client, folder_route, folder=next(entry["id"] for entry in folders if entry["name"] == "Archiv"))
            same_account = post(client, review_route, {"folder": branch.json()["folder"]["id"]}).json()
            assert same_account["source"]["id"] == source_id and same_account["summary"]["selected"] == 1

        assert all(PASSWORD.encode("utf-8") not in path.read_bytes() for path in directory.glob("*.sqlite3"))
        assert json.loads(metrics.read_text(encoding="utf-8"))["non_read"] == 0


def test_nextcloud_preview_conflict_requires_fresh_folder_listing(tmp_path):
    import httpx

    from nextcloud_review_fixture import DAV, HOST, file, folder, multistatus, resource, streamed

    remote_root = DAV + "files/canonical/"
    current = b"first revision"
    observed = []

    def server(request):
        nonlocal current
        observed.append((request.method, request.url.path, request.headers.get("depth")))
        if request.url.path == DAV:
            return multistatus(resource(
                DAV, f"<d:current-user-principal><d:href>{DAV}principals/users/canonical/</d:href>"
                "</d:current-user-principal>",
            ))
        if request.method == "GET":
            current = b"changed revision"
            return streamed(412)
        assert request.url.path == remote_root
        return multistatus(folder(remote_root), file(remote_root + "document.txt", current))

    with Store(tmp_path / "inbox") as store:
        review = ImportReview(store.root / "import-review", nextcloud_host=HOST,
                              nextcloud_transport=httpx.MockTransport(server))
        with TestClient(create_app(store, PORT, TOKEN, import_review=review), base_url=ORIGIN) as client:
            assert post(client, "nextcloud/connect", {
                "username": "synthetic-alias", "app_password": "synthetic-app-password",
            }).status_code == 200
            listing = get(client, "nextcloud/folder").json()
            scope = {"folder": listing["folder"]["id"]}
            state = post(client, "nextcloud/review", scope).json()
            source, old = state["source"]["id"], state["items"][0]
            assert post(client, "decisions", decisions(state, change(old, "take"))).status_code == 200

            assert_error(get(client, "preview", source=source, item=old["id"], publication=state["publication"]),
                         409, "import_conflict")
            assert get(client, "catalog", source=source).json()["source"]["status"] == "unavailable"
            assert_error(post(client, "nextcloud/review", scope), 409, "import_conflict")
            assert observed == [("PROPFIND", DAV, "0"), ("PROPFIND", remote_root, "1"),
                                ("GET", remote_root + "document.txt", None)]

            refreshed = get(client, "nextcloud/folder", **scope).json()
            assert refreshed["status"] == "available"
            assert observed[-1] == ("PROPFIND", remote_root, "1") and len(observed) == 4
            fresh = post(client, "nextcloud/review", {"folder": refreshed["folder"]["id"]}).json()
            assert fresh["source"]["id"] == source
            assert fresh["source"]["status"] == "available"
            assert fresh["publication"] != state["publication"]
            assert fresh["items"][0]["id"] == old["id"] and fresh["items"][0]["revision"] != old["revision"]
            assert fresh["items"][0]["choice"] is None
            assert fresh["stale_decisions"] == [{"id": old["id"], "revision": old["revision"], "choice": "take"}]


@pytest.mark.parametrize(("operation", "remote_status"), (
    ("folder", 401), ("preview", 401), ("folder", 403), ("preview", 403), ("folder", 207),
))
def test_nextcloud_revocation_and_scope_failure(tmp_path, operation, remote_status):
    import httpx

    from nextcloud_review_fixture import DAV, HOST, etag, file, folder, multistatus, resource, streamed

    remote_root = DAV + "files/canonical/"
    names = ("first", "second", "third")
    data = b"synthetic document"
    calls = []
    fault = None

    def server(request):
        path = request.url.path
        calls.append((request.method, path))
        if calls[-1] == fault:
            if remote_status == 207:
                return streamed(207, b'<?xml version="1.0" encoding="nextcloud-malformed-encoding"?>'
                                     b'<d:multistatus xmlns:d="DAV:"/>')
            return streamed(remote_status)
        if path == DAV:
            return multistatus(resource(
                DAV, f"<d:current-user-principal><d:href>{DAV}principals/users/canonical/</d:href>"
                "</d:current-user-principal>",
            ))
        if path == remote_root:
            return multistatus(folder(remote_root), *(folder(remote_root + name + "/") for name in names))
        if request.method == "PROPFIND":
            return multistatus(folder(path), file(path + "document.txt", data))
        return streamed(200, data, ETag=etag(data))

    login = {"username": "synthetic-alias", "app_password": "synthetic-app-password"}
    folder_route = "nextcloud/folder"
    with Store(tmp_path / "inbox") as store:
        review = ImportReview(store.root / "import-review", nextcloud_host=HOST,
                              nextcloud_transport=httpx.MockTransport(server))
        with TestClient(create_app(store, PORT, TOKEN, import_review=review), base_url=ORIGIN) as client:
            def locate(name):
                listing = get(client, folder_route).json()
                return next(entry["id"] for entry in listing["folders"] if entry["name"] == name)

            def open_review(name):
                listing = get(client, folder_route, folder=locate(name)).json()
                state = post(client, "nextcloud/review", {"folder": listing["folder"]["id"]}).json()
                saved = post(client, "decisions", decisions(state, change(state["items"][0], "take")))
                assert saved.status_code == 200
                return saved.json()

            def read_preview(state):
                return get(client, "preview", source=state["source"]["id"], item=state["items"][0]["id"],
                           publication=state["publication"])

            assert post(client, "nextcloud/connect", login).status_code == 200
            first = open_review("first")
            second = open_review("second")
            target = "third" if operation == "folder" and remote_status == 401 else "first"
            old_handle = locate(target)
            if operation == "folder":
                fault = ("PROPFIND", remote_root + target + "/")
                rejected = get(client, folder_route, folder=old_handle)
            else:
                fault = ("GET", remote_root + "first/document.txt")
                rejected = read_preview(first)
            assert calls[-1] == fault

            if remote_status == 401:
                assert_error(rejected, 409, "import_nextcloud_disconnected")
                sources = get(client, "sources").json()
                assert sources["nextcloud"]["connected"] is False
                assert review._nextcloud._auth is None
                assert review._navigation is None and not review._folder_paths
                assert {row["status"] for row in sources["sources"]} == {"unavailable"}
                before = len(calls)
                for state in (first, second):
                    source_id = state["source"]["id"]
                    assert review._catalog.snapshot(SourceConnection("nextcloud", source_id))[0] is CatalogStatus.UNAVAILABLE
                    retained = get(client, "catalog", source=source_id).json()
                    assert retained["items"][0]["choice"] == "take"
                    assert_error(post(client, "decisions", decisions(retained, change(retained["items"][0], "later"))),
                                 409, "import_conflict")
                    assert_error(read_preview(state), 409, "import_conflict")
                assert_error(get(client, folder_route, folder=old_handle), 409, "import_nextcloud_disconnected")
                assert len(calls) == before
                assert post(client, "nextcloud/connect", login).status_code == 200
                assert_error(get(client, folder_route, folder=old_handle), 404, "not_found")
            else:
                status = "incomplete" if remote_status == 207 else "access_denied"
                if operation == "folder":
                    assert rejected.status_code == 200 and rejected.json()["status"] == status
                    assert "nextcloud-malformed-encoding" not in rejected.text
                else:
                    assert_error(rejected, 403, "import_nextcloud_access_denied")
                assert get(client, "sources").json()["nextcloud"]["connected"] is True
                denied = get(client, "catalog", source=first["source"]["id"]).json()
                unaffected = get(client, "catalog", source=second["source"]["id"]).json()
                assert denied["source"]["status"] == status
                assert_error(read_preview(first), 409, "import_conflict")
                assert unaffected["source"]["status"] == "available"
                assert post(client, "decisions", decisions(
                    unaffected, change(unaffected["items"][0], "later"),
                )).status_code == 200
                assert read_preview(second).content == data


@pytest.mark.parametrize(("mode", "parent_status"), (
    ("unchanged", "available"),
    ("missing", "available"),
    ("denied", "access_denied"),
    ("incomplete", "incomplete"),
    ("unavailable", "unavailable"),
))
def test_parent_refresh_invalidates_only_unconfirmed_descendant_shelves(tmp_path, mode, parent_status):
    import httpx

    from nextcloud_review_fixture import DAV, HOST, file, folder, multistatus, resource, streamed

    remote_root = DAV + "files/canonical/"
    parent = remote_root + "parent/"
    children = {
        remote_root: ("parent", "parent-sibling"),
        parent: ("child", "kept"),
        parent + "child/": ("deep",),
        parent + "child/deep/": (),
        parent + "kept/": (),
        remote_root + "parent-sibling/": (),
    }
    fault = None
    calls = []

    def server(request):
        path = request.url.path
        calls.append((request.method, path, request.headers.get("depth")))
        assert request.method == "PROPFIND"
        if path == DAV:
            return multistatus(resource(
                DAV, f"<d:current-user-principal><d:href>{DAV}principals/users/canonical/</d:href>"
                "</d:current-user-principal>",
            ))
        if path == parent and fault == "denied":
            return streamed(403)
        if path == parent and fault == "unavailable":
            return streamed(503)
        folders = [folder(path + name + "/") for name in children[path]]
        if path == parent and fault == "missing":
            folders = folders[1:]
        if path == parent and fault == "incomplete":
            folders[0] = resource(path + "child/", access_denied=True)
        return multistatus(folder(path), file(path + "document.txt", b"synthetic document"), *folders)

    folder_route = "nextcloud/folder"
    with Store(tmp_path / "inbox") as store:
        review = ImportReview(store.root / "import-review", nextcloud_host=HOST,
                              nextcloud_transport=httpx.MockTransport(server))
        with TestClient(create_app(store, PORT, TOKEN, import_review=review), base_url=ORIGIN) as client:
            def open_review(*path):
                listing = get(client, folder_route).json()
                for name in path:
                    folder_id = next(entry["id"] for entry in listing["folders"] if entry["name"] == name)
                    listing = get(client, folder_route, folder=folder_id).json()
                assert listing["status"] == "available"
                state = post(client, "nextcloud/review", {"folder": listing["folder"]["id"]}).json()
                saved = post(client, "decisions", decisions(state, change(state["items"][0], "take")))
                assert saved.status_code == 200
                return saved.json(), listing

            assert post(client, "nextcloud/connect", {
                "username": "synthetic-alias", "app_password": "synthetic-app-password",
            }).status_code == 200
            parent_state, _ = open_review("parent")
            unrelated, _ = open_review("parent-sibling")
            kept, _ = open_review("parent", "kept")
            deep, _ = open_review("parent", "child", "deep")
            child, branch = open_review("parent", "child")
            parent_handle = branch["breadcrumbs"][-2]["id"]

            before = len(calls)
            fault = mode
            refreshed = get(client, folder_route, folder=parent_handle)
            assert refreshed.status_code == 200 and refreshed.json()["status"] == parent_status
            assert calls[before:] == [("PROPFIND", parent, "1")]

            expected = (
                (parent_state, parent_status),
                (unrelated, "available"),
                (kept, "available" if parent_status == "available" else "unavailable"),
                (child, "available" if mode == "unchanged" else "unavailable"),
                (deep, "available" if mode == "unchanged" else "unavailable"),
            )
            for state, expected_status in expected:
                source_id = state["source"]["id"]
                retained = get(client, "catalog", source=source_id).json()
                assert retained["source"]["status"] == expected_status
                assert retained["items"][0]["choice"] == "take"
                saved = post(client, "decisions", decisions(retained, change(retained["items"][0], "later")))
                if expected_status == "available":
                    assert saved.status_code == 200
                else:
                    assert_error(saved, 409, "import_conflict")
                    assert_error(get(client, "preview", source=source_id, item=state["items"][0]["id"],
                                     publication=state["publication"]), 409, "import_conflict")
            if mode != "unchanged":
                cached = post(client, "nextcloud/review", {"folder": branch["folder"]["id"]})
                assert cached.status_code in (404, 409)
            assert calls[before:] == [("PROPFIND", parent, "1")]
