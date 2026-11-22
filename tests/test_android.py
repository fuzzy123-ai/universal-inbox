import asyncio
from threading import Event

import httpx
from fastapi.testclient import TestClient

from universal_inbox import android
from universal_inbox.app import create_app
from universal_inbox.store import Store

ORIGIN = "http://127.0.0.1:41111"
AUTH = {"Authorization": "Bearer synthetic-owner"}
WRITE = {"Origin": ORIGIN}
OWNER_WRITE = {**AUTH, **WRITE}


def test_android_disabled_by_default(tmp_path):
    with Store(tmp_path / "data") as store:
        with TestClient(create_app(store, 41111, "synthetic-owner"), base_url=ORIGIN) as client:
            assert client.get("/android/").status_code == 404
            assert client.get("/android/manifest.webmanifest").status_code == 404
            assert client.get("/android/scanner.mjs").status_code == 404
            assert client.get("/android/scan-pdf.mjs").status_code == 404
            assert client.get("/api/android/session").status_code == 401
            assert "android_web_app" not in client.get("/api/capabilities", headers=AUTH).json()


def test_android_upload_receipt_dedup_revoke_and_scope(tmp_path):
    with Store(tmp_path / "data", upload_limit=32) as store:
        with TestClient(create_app(store, 41111, "synthetic-owner", android_web_app=True), base_url=ORIGIN) as client:
            assert client.get("/android/").status_code == 200
            for asset in ("scanner.mjs", "scan-pdf.mjs"):
                assert client.get("/android/" + asset).headers["content-type"] == "text/javascript; charset=utf-8"
            manifest = client.get("/android/manifest.webmanifest")
            assert manifest.headers["content-type"] == "application/manifest+json"
            assert manifest.json()["share_target"]["action"] == "/android/share"
            assert client.post("/android/share", headers=WRITE, content=b"not staged").status_code == 405
            assert client.post("/api/android/pair-code", headers=WRITE, json={}).status_code == 401
            assert client.post("/api/android/pair-code", headers=AUTH, json={}).status_code == 400
            issue = client.post("/api/android/pair-code", headers=OWNER_WRITE, json={}).json()
            code = issue["code"]
            assert len(code) == 12
            assert client.post("/api/android/pair", headers={"Origin": "https://example.invalid"},
                               json={"code": code}).status_code == 403
            pair = client.post("/api/android/pair", headers=WRITE, json={"code": code})
            assert pair.status_code == 200
            header = pair.headers["set-cookie"].lower()
            assert all(s in header for s in ("httponly", "secure", "samesite=strict", "path=/api/android/"))
            assert pair.json() == {"paired": True, "limit_bytes": 32}
            assert client.post("/api/android/pair", headers=WRITE, json={"code": code}).status_code == 403
            credential = pair.cookies.get(android.COOKIE)
            device = {"Cookie": f"{android.COOKIE}={credential}"}
            endpoint = "/api/android/upload?filename=fixture.txt"
            assert client.get("/api/items", headers=device).status_code == 401
            assert client.post("/api/android/revoke", headers={**device, **WRITE}, json={}).status_code == 401
            assert client.post(endpoint, headers=OWNER_WRITE, content=b"synthetic").status_code == 401
            assert client.post(endpoint, headers=device, content=b"synthetic").status_code == 403
            assert client.post(endpoint, headers={**device, **WRITE}, content=b"x" * 33).status_code == 413
            for duplicate in (False, True):
                receipt = client.post(endpoint, headers={**device, **WRITE}, content=b"synthetic")
                assert receipt.json() == {"saved": True, "duplicate": duplicate}
            items = client.get("/api/items", headers=AUTH).json()
            assert items["total"] == 1
            item_id = items["items"][0]["id"]
            assert client.get(f"/api/items/{item_id}/download", headers=AUTH).content == b"synthetic"
            response = client.post(endpoint, headers={**device, **WRITE, "X-Inbox-History": "1"}, content=b"synthetic")
            history = "/api/android/history"
            ticket = {**device, "X-Inbox-Receipt": response.json()["history_receipt"]}
            assert client.get(history + "/file", headers=ticket).content == b"synthetic"
            store.original(item_id, 9)[0].unlink()
            assert client.get(history, headers=ticket).json() == {"available": False, "size_bytes": 9}
            assert client.get(history + "/file", headers=ticket).status_code == 404
            assert client.post("/api/android/revoke", headers=OWNER_WRITE, json={}).json() == {"paired": False}
            assert client.post(endpoint, headers={**device, **WRITE}, content=b"revoked").status_code == 401
            assert client.get(history, headers=ticket).status_code == 401


def test_pairing_expiry_attempts_and_rotation(monkeypatch):
    now = 10.0
    monkeypatch.setattr(android, "monotonic", lambda: now)
    monkeypatch.setattr(android, "time", lambda: now)
    pairing = android.AndroidPairing()
    code = pairing.issue()
    wrong = "0" * 12 if code != "0" * 12 else "1" * 12
    for _ in range(android.ATTEMPTS):
        assert pairing.pair(wrong) is None
    assert pairing.pair(code) is None
    code = pairing.issue()
    now += android.CODE_SECONDS
    assert pairing.pair(code) is None
    first = pairing.pair(pairing.issue())
    assert pairing.valid(first)
    second = pairing.pair(pairing.issue())
    assert not pairing.valid(first) and pairing.valid(second)
    now += android.SESSION_SECONDS
    assert not pairing.valid(second)


def test_android_revoke_does_not_block_health_during_receipt_publication(tmp_path, monkeypatch):
    receipt_started = Event()
    receipt_finished = Event()
    release_receipt = Event()
    revoke_started = Event()
    with Store(tmp_path / "data") as store:
        issue_receipt = store.issue_android_receipt
        revoke_pairing = android.AndroidPairing.revoke

        def hold_receipt(item_id, principal):
            receipt_started.set()
            try:
                assert release_receipt.wait(timeout=10), "The test did not release the receipt writer"
                return issue_receipt(item_id, principal)
            finally:
                receipt_finished.set()

        def observe_revoke(pairing):
            revoke_started.set()
            return revoke_pairing(pairing)

        monkeypatch.setattr(store, "issue_android_receipt", hold_receipt)
        monkeypatch.setattr(android.AndroidPairing, "revoke", observe_revoke)
        app = create_app(store, 41111, "synthetic-owner", android_web_app=True)

        async def exercise():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as client:
                issued = await client.post("/api/android/pair-code", headers=OWNER_WRITE, json={})
                assert issued.status_code == 200
                paired = await client.post("/api/android/pair", headers=WRITE, json={"code": issued.json()["code"]})
                assert paired.status_code == 200
                device = {"Cookie": f"{android.COOKIE}={paired.cookies[android.COOKIE]}"}
                endpoint = "/api/android/upload?filename=fixture.txt"
                upload = asyncio.create_task(client.post(
                    endpoint, headers={**device, **WRITE, "X-Inbox-History": "1"}, content=b"synthetic",
                ))
                requests = [upload]
                try:
                    assert await asyncio.to_thread(receipt_started.wait, 3), "Receipt publication did not start"
                    revoke = asyncio.create_task(client.post("/api/android/revoke", headers=OWNER_WRITE, json={}))
                    requests.append(revoke)
                    assert await asyncio.to_thread(revoke_started.wait, 3), "Pairing revocation did not start"
                    health = await asyncio.wait_for(client.get("/api/health"), timeout=3)
                    assert health.status_code == 200
                    assert not receipt_finished.is_set()
                    assert not upload.done() and not revoke.done()
                finally:
                    release_receipt.set()
                    results = await asyncio.wait_for(asyncio.gather(*requests, return_exceptions=True), timeout=5)
                saved, revoked = results
                assert saved.status_code == 200 and saved.json()["history_receipt"]
                assert revoked.status_code == 200 and revoked.json() == {"paired": False}
                rejected = await client.get("/api/android/session", headers=device)
                assert rejected.status_code == 401

        asyncio.run(exercise())
