from datetime import datetime, timezone
from time import time

import httpx
from fastapi.testclient import TestClient

from universal_inbox.app import create_app
from universal_inbox.paperless import Paperless
from universal_inbox.store import Store


def test_receipt_tracks_actual_confirmations_and_projects_only_paperless_summary(tmp_path):
    calls = []
    tag_access = True

    def provider(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/ui_settings/":
            return httpx.Response(200, json={"user": {"username": "fixture-import"}})
        if request.url.path == "/api/documents/42/":
            assert request.url.params["fields"] == "id,title,tags"
            return httpx.Response(200, json={
                "id": 42, "title": "  Abnahme heute ", "tags": [17, 11, 17, -1, False],
                "content": "This is private OCR text", "notes": ["Private note"],
            })
        assert request.url.path == "/api/tags/"
        assert request.url.params["id__in"] == "17,11"
        if not tag_access:
            return httpx.Response(403, json={"detail": "Private provider diagnostic"})
        return httpx.Response(200, json={"results": [
            {"id": 11, "name": "Projekt"}, {"id": 12, "name": "Unrelated"}, {"id": 17, "name": "Rechnung"},
        ]})

    paperless = Paperless("a" * 40, transport=httpx.MockTransport(provider))
    try:
        with Store(tmp_path / "store") as store, TestClient(
            create_app(store, 39157, "synthetic-owner", paperless=paperless, paperless_auto=True),
            base_url="http://127.0.0.1:39157",
        ) as client:
            auth = {"Authorization": "Bearer synthetic-owner"}
            item = client.post("/api/items?filename=receipt.pdf", headers=auth,
                               content=b"%PDF-1.4 receipt tests").json()["item"]
            root = "/api/items/" + item["id"]
            assert client.get(root + "/receipt").status_code == 401
            assert client.get(root + "/paperless/summary").status_code == 401
            assert client.get(root + "/paperless/summary", headers=auth).json() == {"summary": None}
            first = client.get(root + "/receipt", headers=auth).json()["receipt"]
            assert first["nextcloud"] is None
            assert datetime.fromisoformat(first["inbox"]["at"]).tzinfo == timezone.utc
            assert first["paperless"] == {"state": "queued", "at": None}
            assert client.get("/api/connections?activity=1", headers=auth).json()["connections"]["paperless"]["activity"] == {
                "pending": 1, "attention": 0, "confirmed": 0,
            }
            assert calls == [("GET", "/api/ui_settings/")]
            with store._connect() as db:
                store._enqueue_nextcloud(db, item["id"])
            assert client.get(root + "/receipt", headers=auth).json()["receipt"]["nextcloud"] == {"state": "pending", "at": None}
            store.finish_nextcloud(item["id"], "verified", time())
            assert store.reserve_paperless(item["id"])
            store.finish_paperless(item["id"], "submitting", "archived", document_id=42)
            summary = client.get(root + "/paperless/summary", headers=auth).json()["summary"]
            assert summary == {"title": "Abnahme heute", "tags": ["Rechnung", "Projekt"]}
            assert calls == [("GET", "/api/ui_settings/"), ("GET", "/api/documents/42/"), ("GET", "/api/tags/")]
            tag_access = False
            assert client.get(root + "/paperless/summary", headers=auth).json() == {
                "summary": {"title": "Abnahme heute", "tags": [], "tags_unavailable": True},
            }
            receipts = client.get("/api/items?receipt=1", headers=auth).json()["items"][0]["receipt"]
            assert receipts["paperless"]["state"] == "archived"
            assert receipts["nextcloud"]["state"] == "verified"
            assert receipts["paperless"]["at"] and receipts["nextcloud"]["at"]
            assert client.get("/api/connections?activity=1", headers=auth).json()["connections"]["paperless"]["activity"] == {
                "pending": 0, "attention": 0, "confirmed": 1,
            }
            assert "receipt" not in client.get("/api/items", headers=auth).json()["items"][0]
    finally:
        paperless.close()
