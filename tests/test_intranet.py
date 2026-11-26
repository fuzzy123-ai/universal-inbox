import asyncio
from base64 import b64decode
from ipaddress import IPv4Address, IPv4Network
import json
from time import time

import pytest
from fastapi.testclient import TestClient

from universal_inbox.app import WEB_ROOT, create_app
from universal_inbox.intranet import Intranet
from universal_inbox.intranet_auth import COOKIE, IntranetAuth, derive
from universal_inbox.store import Store

OWNER = "http://127.0.0.1:42000"
AUTH = {"Authorization": "Bearer synthetic-owner"}
PORT = 19443


@pytest.mark.parametrize("hostname", ["localhost", "192.168.56.44", "https://inbox.example.com", "inbox.example.com:19443", "a..example.com", "inbox.example.com."])
def test_intranet_rejects_invalid_hostname(hostname):
    with pytest.raises(ValueError):
        Intranet(IPv4Address("192.168.56.44"), PORT, IPv4Network("192.168.56.0/24"), hostname=hostname)


def test_tunnel_authority_requires_tls_and_the_configured_connector():
    host = "inbox.example.com"
    addr = IPv4Address("192.168.56.44")
    subnet = IPv4Network("192.168.56.0/24")
    connector = IPv4Address("192.168.56.122")
    ordinary = Intranet(addr, PORT, subnet, hostname=host)
    tunneled = Intranet(addr, PORT, subnet, hostname=host, tunnel_peer=connector)
    scope = {"scheme": "https", "client": (str(connector), 50000)}
    hosts = [host.encode("ascii")]
    assert ordinary.request_origin(scope, hosts) is None
    assert tunneled.request_origin(scope, hosts) == "https://" + host
    assert tunneled.request_origin({**scope, "scheme": "http"}, hosts) is None
    assert tunneled.request_origin({**scope, "client": ("192.168.56.45", 50000)}, hosts) is None
    assert tunneled.request_origin(scope, hosts + hosts) is None
    assert tunneled.request_origin(scope, [ordinary.authority.encode("ascii")]) == ordinary.origin
    with pytest.raises(ValueError):
        Intranet(addr, PORT, subnet, hostname=host, tunnel_peer=IPv4Address("192.168.179.1"))


def test_intranet_validation():
    for address, subnet in [("8.8.8.8", "8.8.8.0/24"), ("192.168.1.8", "192.168.0.0/16"),
                            ("192.168.1.0", "192.168.1.0/24"), ("127.0.0.1", "127.0.0.0/24")]:
        with pytest.raises(ValueError):
            Intranet(IPv4Address(address), PORT, IPv4Network(subnet))


@pytest.mark.parametrize("hostname,tunnel", [(None, False), ("Inbox.Example.COM", False), ("Inbox.Example.COM", True)])
def test_intranet_is_a_separate_https_upload_boundary(tmp_path, hostname, tunnel):
    peer = IPv4Address("192.168.56.122") if tunnel else None
    lan = Intranet(IPv4Address("192.168.56.44"), PORT, IPv4Network("192.168.56.0/24"), hostname=hostname, tunnel_peer=peer)
    expected_host = "inbox.example.com" if hostname else "192.168.56.44"
    assert lan.origin == f"https://{expected_host}:{PORT}"
    origin = f"https://{expected_host}" if tunnel else lan.origin
    client_ip = str(peer) if tunnel else "192.168.56.45"
    with Store(tmp_path / "inbox") as store:
        salt = b"synthetic-salt!!"
        password = b"an-inbox-test-password"
        auth = IntranetAuth(salt, derive(password, salt))
        app = create_app(store, 42000, "synthetic-owner", android_web_app=True, intranet=lan, intranet_auth=auth)
        with TestClient(app, base_url=OWNER, client=("127.0.0.1", 12300)) as owner:
            assert owner.get("/manifest.webmanifest").status_code == 404
            assert owner.get("/inbox-worker.js").status_code == 404
            assert 'class="intranet-entry"' not in owner.get("/").text
            assert owner.get("/api/items", headers=AUTH).json()["total"] == 0
            code = owner.post("/api/android/pair-code", headers={**AUTH, "Origin": OWNER}, json={}).json()["code"]
        with TestClient(app, base_url=origin, client=(client_ip, 12301)) as phone:
            assert 'name="password"' in phone.get("/").text
            assert 'name="password"' in phone.get("/android/").text
            assert phone.get("/manifest.webmanifest").status_code == 200
            assert phone.get("/inbox-worker.js").status_code == 200
            assert phone.get("/android/drafts.mjs").status_code == 200
            need_login = phone.post("/api/android/pair", headers={"Origin": origin}, json={"code": code})
            assert need_login.status_code == 401
            assert need_login.json()["error"]["code"] == "login_required"
            assert phone.get("/api/items", headers=AUTH).status_code == 404
            form = {"password": password.decode("ascii"), "destination": "/"}
            assert phone.post("/auth/login", data=form).status_code == 403
            assert phone.post("/auth/login", headers={"Origin": origin},
                              data={**form, "password": "wrong"}).status_code == 401
            assert phone.post("/auth/login", headers={"Origin": origin},
                              data={**form, "destination": "https://outside.example"}).status_code == 400
            login = phone.post("/auth/login", headers={"Origin": origin}, data=form, follow_redirects=False)
            assert login.status_code == 303
            assert login.headers["location"] == "/"
            cookie = login.headers["set-cookie"]
            for attribute in (COOKIE + "=", "HttpOnly", "Secure", "SameSite=strict", "Path=/"):
                assert attribute in cookie
            assert "Domain" not in cookie
            root = phone.get("/", follow_redirects=False)
            assert root.status_code == 303 and root.headers["location"] == "/android/"
            manifest = phone.get("/manifest.webmanifest").json()
            assert manifest["start_url"] == "/"
            assert manifest["share_target"]["action"] == "/android/share"
            for icon in manifest["icons"]:
                filename = "icon-" + icon["sizes"].split("x")[0] + ".png"
                if tunnel:
                    assert icon["src"].startswith("data:image/png;base64,")
                    assert b64decode(icon["src"].split(",", 1)[1], validate=True) == (
                        WEB_ROOT / "android" / filename
                    ).read_bytes()
                else:
                    assert icon["src"] == "/android/" + filename
            assert phone.get("/inbox-worker.js").status_code == 200
            android_home = phone.get("/android/")
            assert 'class="android-page" data-intranet' in android_home.text
            assert '<link rel="manifest" href="/manifest.webmanifest" crossorigin="use-credentials">' in android_home.text
            assert "manifest-src 'self'" in android_home.headers["content-security-policy"]
            assert 'class="session-menu"' in android_home.text and 'action="/auth/logout"' in android_home.text
            assert phone.get("/api/items", headers=AUTH).status_code == 404
            assert phone.post("/api/android/pair-code", headers={**AUTH, "Origin": origin}, json={}).status_code == 404
            need_pair = phone.get("/api/android/session")
            assert need_pair.status_code == 401
            assert need_pair.json()["error"]["code"] == "unauthorized"
            assert phone.post("/api/android/pair", headers={"Origin": OWNER}, json={"code": code}).status_code == 403
            assert phone.post("/api/android/pair", headers={"Origin": origin}, json={"code": code}).status_code == 200
            assert phone.get("/api/android/session").status_code == 200
            assert phone.get("/api/connections").status_code == 404
            assert phone.post("/api/android/upload?filename=sample.txt", headers={"Origin": origin},
                              content=b"synthetic LAN upload").json() == {"saved": True, "duplicate": False}
            assert phone.get("/api/android/session", headers={"Host": "127.0.0.1:42000"}).status_code == 403
            wrong_host = "192.168.56.44" if hostname else "inbox.example.com"
            assert phone.get("/", headers={"Host": f"{wrong_host}:{PORT}"}).status_code == 403
            assert phone.post("/android/share", content=b"not an upload").status_code == 405
            assert phone.post("/auth/logout").status_code == 403
            previous = phone.cookies.get(COOKIE)
            assert phone.post("/auth/logout", headers={"Origin": origin}, follow_redirects=False).status_code == 303
            assert phone.get("/api/android/session").status_code == 401
            phone.cookies.clear()
            assert phone.get("/api/android/session", headers={"Cookie": f"{COOKIE}={previous}"}).status_code == 401
        with TestClient(app, base_url=lan.origin, client=("192.168.179.2", 12302)) as outside:
            assert outside.get("/", headers={"X-Forwarded-For": "192.168.56.45"}).status_code == 403
        with TestClient(app, base_url="http://" + lan.authority, client=("192.168.56.45", 12303)) as clear:
            assert clear.get("/").status_code == 403
        with TestClient(app, base_url=OWNER) as owner:
            items = owner.get("/api/items", headers=AUTH).json()
            assert items["total"] == 1
            assert owner.get(f"/api/items/{items['items'][0]['id']}/download", headers=AUTH).content == b"synthetic LAN upload"

def test_pod_mobile_socket_is_upload_only_and_shares_the_owner_catalog(tmp_path):
    from universal_inbox.intranet import MobileTunnel

    public = "https://inbox.example.com"
    origin = {"Origin": public}
    password = b"synthetic-pod-mobile-password"
    salt = b"synthetic-salt!!"
    proxy_host = "http://inbox.example.com"
    sample = b"synthetic phone upload"
    with Store(tmp_path / "inbox") as store:
        app = create_app(store, 42000, "synthetic-owner", android_web_app=True,
                         intranet_auth=IntranetAuth(salt, derive(password, salt)),
                         mobile_tunnel=MobileTunnel("Inbox.Example.com"))
        with TestClient(app, base_url=OWNER) as owner:
            code = owner.post("/api/android/pair-code", headers={**AUTH, "Origin": OWNER}, json={}).json()["code"]
            # A spoofed Forwarded header on the owner listener cannot open the mobile origin.
            assert owner.get("/manifest.webmanifest", headers={"Forwarded": f"host=inbox.example.com;proto=https"}).status_code == 404
            assert owner.get("/android/", headers={"Host": "inbox.example.com"}).status_code == 403
            with TestClient(app.mobile_socket, base_url=proxy_host) as phone:
                assert phone.get("/api/items", headers={**AUTH, "Host": "127.0.0.1:42000"}).status_code == 403
                assert phone.get("/api/items", headers=AUTH).status_code == 404
                assert phone.get("/api/capabilities", headers=AUTH).status_code == 404
                assert phone.get("/api/android/owner", headers=AUTH).status_code == 404
                assert phone.post("/api/android/pair-code", headers={**AUTH, **origin}, json={}).status_code == 404
                assert phone.get("/android/").text.count('name="password"') == 1
                assert phone.get("/manifest.webmanifest").status_code == 200
                assert phone.get("/api/android/session").json()["error"]["code"] == "login_required"
                login = phone.post("/auth/login", headers=origin,
                                   data={"password": password.decode(), "destination": "/android/"}, follow_redirects=False)
                assert login.status_code == 303
                assert "Secure" in login.headers["set-cookie"]
                # The proxy speaks HTTP inside the socket, but the browser sends Secure cookies over HTTPS.
                phone.cookies.set(COOKIE, login.cookies.get(COOKIE), domain="inbox.example.com")
                assert phone.get("/api/android/session").json()["error"]["code"] == "unauthorized"
                assert phone.post("/api/android/pair", headers={"Origin": "https://elsewhere.example"}, json={"code": code}).status_code == 403
                pairing = phone.post("/api/android/pair", headers=origin, json={"code": code})
                assert pairing.status_code == 200
                from universal_inbox.android import COOKIE as DEVICE_COOKIE
                phone.cookies.set(DEVICE_COOKIE, pairing.cookies.get(DEVICE_COOKIE), domain="inbox.example.com",
                                  path="/api/android/")
                upload = phone.post("/api/android/upload?filename=mobile.txt", headers=origin, content=sample)
                assert upload.json() == {"saved": True, "duplicate": False}
                assert phone.get("/api/items", headers=AUTH).status_code == 404
                item = owner.get("/api/items", headers=AUTH).json()["items"][0]
                assert owner.get(f"/api/items/{item['id']}/download", headers=AUTH).content == sample



def test_mobile_password_and_pairing_survive_restart_and_preserve_revocation(tmp_path):
    from universal_inbox.android import COOKIE as DEVICE_COOKIE
    from universal_inbox.intranet import MobileTunnel

    origin = {"Origin": "https://inbox.example.com"}
    host = "http://inbox.example.com"
    password = "synthetic-restart-password"
    salt = b"synthetic-salt!!"
    verifier = derive(password.encode(), salt)
    root = tmp_path / "data"

    def app(store):
        return create_app(store, 42000, "synthetic-owner", android_web_app=True,
                          mobile_tunnel=MobileTunnel("inbox.example.com"),
                          intranet_auth=IntranetAuth(salt, verifier))

    with Store(root) as store:
        before = app(store)
        with TestClient(before, base_url=OWNER) as owner, TestClient(before.mobile_socket, base_url=host) as phone:
            code = owner.post("/api/android/pair-code", headers={**AUTH, "Origin": OWNER}, json={}).json()["code"]
            page = phone.get("/android/")
            assert 'src="/intranet.mjs"' in page.text
            assert phone.get("/intranet.mjs").status_code == 200
            login = phone.post("/auth/login", headers=origin, data={"password": password, "destination": "/android/"}, follow_redirects=False)
            assert login.status_code == 303
            inbox_cookie = login.cookies[COOKIE]
            pair = phone.post("/api/android/pair", headers={**origin, "Cookie": f"{COOKIE}={inbox_cookie}"}, json={"code": code})
            assert pair.status_code == 200
            device_cookie = pair.cookies[DEVICE_COOKIE]
            headers = {"Cookie": f"{COOKIE}={inbox_cookie}; {DEVICE_COOKIE}={device_cookie}"}
            assert phone.get("/api/android/session", headers=headers).status_code == 200

    with Store(root) as store:
        restarted = app(store)
        with TestClient(restarted, base_url=OWNER) as owner, TestClient(restarted.mobile_socket, base_url=host) as phone:
            assert phone.get("/api/android/session", headers=headers).status_code == 200
            assert phone.get("/api/items", headers={**headers, **AUTH}).status_code == 404
            assert owner.post("/api/android/revoke", headers={**AUTH, "Origin": OWNER}, json={}).status_code == 200
            assert phone.post("/auth/logout", headers={**headers, **origin}, follow_redirects=False).status_code == 303

    with Store(root) as store:
        restarted = app(store)
        with TestClient(restarted, base_url=OWNER) as owner, TestClient(restarted.mobile_socket, base_url=host) as phone:
            assert phone.get("/api/android/session", headers=headers).json()["error"]["code"] == "login_required"
            assert owner.get("/api/android/owner", headers=AUTH).json()["paired"] is False


@pytest.mark.parametrize("session_change", ["unchanged", "logout", "expired"])
def test_password_session_controls_publication_after_streaming(tmp_path, monkeypatch, session_change):
    from universal_inbox.android import COOKIE as DEVICE_COOKIE
    from universal_inbox.intranet import MobileTunnel
    from universal_inbox.intranet_auth import SESSION_SECONDS

    now = time()
    monkeypatch.setattr("universal_inbox.intranet_auth.time", lambda: now)
    host = "inbox.example.com"
    origin = "https://" + host
    password = b"synthetic-stream-password"
    salt = b"synthetic-salt!!"

    with Store(tmp_path / "inbox") as store:
        auth = IntranetAuth(salt, derive(password, salt))
        app = create_app(store, 42000, "synthetic-owner", android_web_app=True,
                         mobile_tunnel=MobileTunnel(host), intranet_auth=auth)
        with TestClient(app, base_url=OWNER) as owner, TestClient(app.mobile_socket, base_url="http://" + host) as phone:
            pairing_code = owner.post("/api/android/pair-code", headers={**AUTH, "Origin": OWNER}, json={}).json()["code"]
            login = phone.post("/auth/login", headers={"Origin": origin},
                               data={"password": password.decode("ascii"), "destination": "/android/"},
                               follow_redirects=False)
            assert login.status_code == 303
            password_cookie = f"{COOKIE}={login.cookies[COOKIE]}"
            pair = phone.post("/api/android/pair", headers={"Origin": origin, "Cookie": password_cookie},
                              json={"code": pairing_code})
            assert pair.status_code == 200
            cookies = f"{password_cookie}; {DEVICE_COOKIE}={pair.cookies[DEVICE_COOKIE]}"
            headers = {"Origin": origin, "Cookie": cookies, "X-Inbox-History": "1"}

            async def upload():
                messages = []
                events = iter([
                    {"type": "http.request", "body": b"pending ", "more_body": True},
                    {"type": "http.request", "body": b"upload", "more_body": False},
                ])

                async def receive():
                    nonlocal now
                    event = next(events)
                    if not event["more_body"]:
                        assert len(list(store.staging.iterdir())) == 1
                        if session_change == "logout":
                            response = await asyncio.to_thread(
                                phone.post, "/auth/logout", headers=headers, follow_redirects=False,
                            )
                            assert response.status_code == 303
                        elif session_change == "expired":
                            now += SESSION_SECONDS
                    return event

                async def send(message):
                    messages.append(message)

                endpoint = "/api/android/upload"
                await app.mobile_socket({
                    "type": "http", "http_version": "1.1", "method": "POST",
                    "scheme": "http", "path": endpoint, "raw_path": endpoint.encode("ascii"),
                    "root_path": "", "query_string": b"filename=stream.txt",
                    "headers": [(b"host", host.encode("ascii")), *(
                        (name.lower().encode("ascii"), value.encode("ascii")) for name, value in headers.items()
                    )],
                    "client": None, "server": None,
                }, receive, send)
                return messages[0]["status"], json.loads(messages[1]["body"])

            status, payload = asyncio.run(upload())
            items = owner.get("/api/items", headers=AUTH).json()
            assert not list(store.staging.iterdir())
            if session_change == "unchanged":
                assert status == 200 and payload["saved"] is True and items["total"] == 1
                receipt = phone.get("/api/android/history/file", headers={
                    **headers, "X-Inbox-Receipt": payload["history_receipt"],
                })
                assert receipt.status_code == 200 and receipt.content == b"pending upload"
            else:
                assert status == 401 and payload == {"error": {
                    "code": "login_required", "message": "Sign in to the Inbox again.",
                }}
                assert items["total"] == 0 and not list(store.originals.iterdir())
                with store._connect() as db:
                    assert db.execute("SELECT count(*) FROM android_receipts").fetchone()[0] == 0
