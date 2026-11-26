from base64 import b64encode
from email import policy
from email.parser import BytesParser
import json

import httpx
from fastapi.testclient import TestClient

from universal_inbox.app import create_app
from universal_inbox.paperless import Paperless
from universal_inbox.store import Store


def test_upload_preserves_intake_and_paperless_only_receives_verified_existing_tags(tmp_path):
    def provider(request):
        if request.url.path == "/api/tags/":
            assert request.url.params["fields"] == "id,name"
            return httpx.Response(200, json={"results": [
                {"id": 17, "name": "Rechnung", "private": "not projected"},
                {"id": 22, "name": "Renamed"},
            ], "next": None})
        assert request.url.path == "/api/documents/post_document/"
        body = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + request.headers["Content-Type"].encode() + b"\r\n\r\n" + request.read()
        )
        submitted.extend((part.get_param("name", header="content-disposition"), part.get_payload(decode=True))
                         for part in body.iter_parts())
        return httpx.Response(200, json="2ef3f4bb-8f14-4301-81dd-f115c724a8c6")

    def metadata(value):
        return b64encode(json.dumps(value, ensure_ascii=False).encode()).decode()

    submitted = []
    intake = {"link": "https://example.org/beleg", "note": "Für die Ablage\nZweite Zeile", "tags": ["Mobil"],
              "paperless_tags": [{"id": 17, "name": "Rechnung"}, {"id": 22, "name": "Changed"}]}
    origin = "http://127.0.0.1:39157"
    auth = {"Authorization": "Bearer synthetic-owner"}
    paperless = Paperless("a" * 40, transport=httpx.MockTransport(provider))
    try:
        with Store(tmp_path / "store") as store, TestClient(
            create_app(store, 39157, "synthetic-owner", paperless=paperless, android_web_app=True), base_url=origin,
        ) as client:
            assert client.get("/api/intake/paperless-tags").status_code == 401
            assert client.get("/api/android/paperless-tags").status_code == 401
            assert client.get("/api/intake/paperless-tags", headers=auth).json() == {
                "state": "ready", "tags": [{"id": 17, "name": "Rechnung"}, {"id": 22, "name": "Renamed"}],
            }
            endpoint = "/api/items?filename=receive.pdf"
            pdf = b"%PDF-1.4 synthetic intake"
            bad = client.post(endpoint, headers={**auth, "X-Inbox-Intake": metadata({"link": "javascript:alert(1)"})}, content=pdf)
            assert bad.status_code == 400
            saved = client.post(endpoint, headers={**auth, "X-Inbox-Intake": metadata(intake)}, content=pdf).json()
            item = saved["item"]
            assert item["intake"] == intake
            retry = client.post(endpoint, headers={**auth, "X-Inbox-Intake": metadata(intake)}, content=pdf).json()
            assert retry == {"item": item, "duplicate": True}
            conflict = client.post(endpoint, headers={**auth, "X-Inbox-Intake": metadata({"note": "Other"})}, content=pdf).json()
            assert conflict == {"item": item, "duplicate": True, "intake_saved": False}
            assert paperless.submit(store, item)["state"] == "queued"
            assert submitted == [("document", pdf), ("tags", b"17")]
        with Store(tmp_path / "store") as reopened:
            assert reopened.get(item["id"])["intake"] == intake
    finally:
        paperless.close()
