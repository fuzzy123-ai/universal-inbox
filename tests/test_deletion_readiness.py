from fastapi.testclient import TestClient
import pytest

from universal_inbox.app import DESKTOP_ASSETS, create_app, desktop_api_allowed
from universal_inbox.intranet import MobileTunnel
from universal_inbox.store import Store


AUTH = {"Authorization": "Bearer synthetic-owner"}
ORIGIN = "http://127.0.0.1:42000"


class SyntheticAccess:
    def principal(self, headers):
        return "synthetic-owner" if (b"cf-access-jwt-assertion", b"fixture") in headers else None


@pytest.mark.parametrize("owner_web", [False, True])
def test_deletion_readiness_preserves_owner_boundary_and_original(tmp_path, owner_web):
    with Store(tmp_path / "data") as store:
        app = create_app(store, 42000, "synthetic-owner", android_web_app=True,
                         mobile_tunnel=MobileTunnel("inbox.example.com"),
                         cloudflare_access=SyntheticAccess(), cloudflare_desktop_owner=owner_web)
        with TestClient(app, base_url=ORIGIN) as local, TestClient(
            app.mobile_socket, base_url="http://inbox.example.com"
        ) as remote:
            original = b"synthetic deletion readiness fixture"
            item = local.post("/api/items?filename=fixture.txt", content=original, headers=AUTH).json()["item"]
            url = f"/api/items/{item['id']}/deletion"
            assert local.get(url).status_code == 401
            response = local.get(url, headers=AUTH)
            assert response.status_code == 200
            result = response.json()
            assert result["can_schedule"] is False
            assert result["retention_hours"] == 24
            assert result["state"] == "active"
            assert result["scope"] == "associated_copies_only"
            assert result["backup_policy"] == "existing_retention"
            assert result["reason_code"] == "provider_deletion_unavailable"
            assert result["targets"] == [
                {"provider": "inbox", "state": "stored"},
                {"provider": "nextcloud", "state": "not_linked", "reason_code": "authoritative_deletion_unavailable"},
                {"provider": "paperless", "state": "not_linked", "reason_code": "authoritative_deletion_unavailable"},
            ]
            assert remote.get(url, headers={"CF-Access-Jwt-Assertion": "fixture"}).status_code == (200 if owner_web else 404)
            assert remote.get(url).status_code == (401 if owner_web else 404)
            assert local.post(url, headers=AUTH).status_code == 400
            assert local.post(url, headers=AUTH, json={"confirm": True}).status_code == 409
            assert local.delete(url, headers=AUTH).status_code == 405
            assert local.get(f"/api/items/{item['id']}/download", headers=AUTH).content == original
            assert local.get("/api/items/" + "0" * 32 + "/deletion", headers=AUTH).status_code == 404


def test_provider_receipts_project_bounded_states_without_provider_requests(tmp_path):
    with Store(tmp_path / "data") as store:
        app = create_app(store, 42000, "synthetic-owner")
        with TestClient(app, base_url=ORIGIN) as client:
            item = client.post("/api/items?filename=fixture.pdf", content=b"synthetic", headers=AUTH).json()["item"]
            with store._connect() as db:
                db.execute("INSERT INTO nextcloud_transfers(item_id, state, reason) VALUES (?, 'pending', ?)",
                           (item["id"], "private provider response must not escape"))
                db.execute("INSERT INTO paperless_imports(item_id, state, task_id) VALUES (?, 'queued', ?)",
                           (item["id"], "private-task-reference"))
            url = f"/api/items/{item['id']}/deletion"
            response = client.get(url, headers=AUTH)
            assert [target["state"] for target in response.json()["targets"]] == ["stored", "processing", "processing"]
            assert "private" not in response.text
            with store._connect() as db:
                db.execute("UPDATE nextcloud_transfers SET state='verified' WHERE item_id=?", (item["id"],))
                db.execute("UPDATE paperless_imports SET state='archived',document_id=123 WHERE item_id=?", (item["id"],))
            result = client.get(url, headers=AUTH).json()
            assert [target["state"] for target in result["targets"]] == ["stored", "associated", "associated"]
            assert result["can_schedule"] is False


def test_desktop_assets_and_mutation_allowlists_are_exact():
    assert "/desktop-file-actions.mjs" in DESKTOP_ASSETS
    icons = {path for path in DESKTOP_ASSETS if path.startswith("/file-icons/")}
    assert len(icons) == 48
    assert "/file-icons/pdf.svg" in icons
    assert "/file-icons/untrusted.svg" not in DESKTOP_ASSETS
    assert "/file-icons/../app.js" not in DESKTOP_ASSETS
    path = "/api/items/" + "a" * 32 + "/deletion"
    assert desktop_api_allowed(path, "GET")
    assert desktop_api_allowed(path, "POST")
    assert not desktop_api_allowed(path, "DELETE")


@pytest.mark.parametrize("owner_web", [False, True])
def test_file_action_assets_remain_authenticated_and_owner_only(tmp_path, owner_web):
    web = tmp_path / "web"
    (web / "file-icons").mkdir(parents=True)
    (web / "file-icons/pdf.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8")
    (web / "desktop-file-actions.mjs").write_text("export const fixture = true;", encoding="utf-8")
    with Store(tmp_path / "data") as store:
        app = create_app(store, 42000, "synthetic-owner", web_root=web, android_web_app=True,
                         mobile_tunnel=MobileTunnel("inbox.example.com"),
                         cloudflare_access=SyntheticAccess(), cloudflare_desktop_owner=owner_web)
        with TestClient(app.mobile_socket, base_url="http://inbox.example.com") as remote:
            for path in ("/file-icons/pdf.svg", "/desktop-file-actions.mjs"):
                assert remote.get(path).status_code == (401 if owner_web else 404)
                assert remote.get(path, headers={"CF-Access-Jwt-Assertion": "fixture"}).status_code == (200 if owner_web else 404)
            assert remote.get("/file-icons/untrusted.svg", headers={"CF-Access-Jwt-Assertion": "fixture"}).status_code == 404
