"""Explicit remote owner access, independent of presentation or local bearer."""
import pytest
from fastapi.testclient import TestClient
from universal_inbox.app import create_app
from universal_inbox.intranet import MobileTunnel
from universal_inbox.store import Store
from test_cloudflare_access import access_fixture

ORIGIN = "https://inbox.example.com"
BASE = "http://inbox.example.com"

def headers(token, **extra):
    return {"CF-Access-Jwt-Assertion": token(), "Origin": ORIGIN,
            "Sec-Fetch-Site": "same-origin", **extra}

def make(store, verifier, enabled=True, review=None):
    return create_app(store, 42000, "synthetic-owner", android_web_app=True,
                      mobile_tunnel=MobileTunnel("inbox.example.com"), cloudflare_access=verifier,
                      cloudflare_desktop_owner=enabled, import_review=review)

def test_desktop_owner_requires_explicit_verified_cloudflare(tmp_path, access_fixture):
    verifier, token, _ = access_fixture
    with Store(tmp_path/"inbox") as store:
        with TestClient(make(store, verifier).mobile_socket, base_url=BASE) as client:
            for path in ("/", "/desktop/", "/api/items", "/api/capabilities"):
                assert client.get(path).status_code == 401
                assert client.get(path, headers={"Authorization":"Bearer synthetic-owner", "Cookie":"inbox_android=forged"}).status_code == 401
                assert client.get(path, headers={"CF-Access-Jwt-Assertion":"forged"}).status_code == 401
            h = headers(token)
            landing=client.get("/", headers=h)
            assert landing.status_code==200 and "/surface.mjs" in landing.text
            desktop=client.get("/desktop/", headers=h)
            assert desktop.status_code==200 and 'data-remote-owner' in desktop.text
            assert 'data-view="files"' in desktop.text and 'src="/app.js"' in desktop.text
            assert 'synthetic-owner' not in desktop.text
            assert client.get("/api/items", headers=h).json()["total"]==0
            caps=client.get("/api/capabilities", headers=h).json()
            assert caps["remote_owner"] is True and caps["import_review"]["enabled"] is False
            assert not caps.get("android_web_app")
            mobile=client.get("/android/", headers=h)
            assert "Mobiler Eingang" in mobile.text and 'href="/desktop/"' in mobile.text
            assert client.get("/manifest.webmanifest").json()["start_url"]=="/"
            for asset in ("/surface.mjs","/app.js","/app.css","/import-review.css","/inbox-mark.svg","/file-preview.mjs","/office-preview.mjs","/model-preview.mjs",
                          "/import-review.mjs","/nextcloud-source.mjs","/filesystem-source.mjs","/local-folder.mjs"):
                assert client.get(asset, headers=h).status_code==200

def test_remote_owner_upload_and_default_upload_only_are_distinct(tmp_path, access_fixture):
    verifier, token, _=access_fixture
    with Store(tmp_path/"inbox") as store:
        app=make(store,verifier)
        with TestClient(app.mobile_socket,base_url=BASE) as client:
            h=headers(token)
            uploaded=client.post("/api/items?filename=sample.txt",headers=h,content=b"synthetic desktop text")
            assert uploaded.status_code==200
            item=uploaded.json()["item"]
            assert client.get("/api/items/"+item["id"]+"/download",headers=h).content==b"synthetic desktop text"
            assert client.post("/api/items?filename=bad.txt&relative_path=private",headers=h,content=b"x").status_code==400
            assert client.get("/api/items",headers=h).json()["total"]==1
        with TestClient(make(store,verifier,False).mobile_socket,base_url=BASE) as legacy:
            assert legacy.get("/",headers=h,follow_redirects=False).headers["location"]=="/android/"
            assert legacy.get("/desktop/",headers=h).status_code==404
            assert legacy.get("/api/items",headers=h).status_code==404

def test_remote_mutations_require_browser_same_origin(tmp_path,access_fixture):
    verifier,token,_=access_fixture
    with Store(tmp_path/"inbox") as store, TestClient(make(store,verifier).mobile_socket,base_url=BASE) as client:
        assertion={"CF-Access-Jwt-Assertion":token()}
        for extra in ({},{"Origin":ORIGIN},{"Origin":"https://evil.example","Sec-Fetch-Site":"cross-site"},
                      {"Origin":ORIGIN,"Sec-Fetch-Site":"cross-site"},{"Origin":"null","Sec-Fetch-Site":"same-origin"}):
            assert client.post("/api/items?filename=csrf.txt",headers={**assertion,**extra},content=b"x").status_code==403
        assert client.get("/api/items",headers=headers(token)).json()["total"]==0

@pytest.mark.parametrize("path,method",[("/api/import", "GET"),("/api/import/filesystem/status","GET"),
    ("/api/connections/nextcloud/configure","POST"),("/api/android/pair-code","POST"),
    ("/api/android/owner","GET"),("/api/items/"+"a"*32+"/delete","POST"),
    ("/api/items/","GET"),("/api/%69tems","GET"),("/api/items/"+"A"*32,"GET")])
def test_remote_allowlist_rejects_unknown_and_local_routes(tmp_path,access_fixture,path,method):
    verifier,token,_=access_fixture
    with Store(tmp_path/"inbox") as store, TestClient(make(store,verifier).mobile_socket,base_url=BASE) as client:
        assert client.request(method,path,headers=headers(token)).status_code in (403,404)

def test_upload_revalidates_assertion_before_commit(tmp_path,access_fixture):
    verifier,token,path=access_fixture
    with Store(tmp_path/"inbox") as store, TestClient(make(store,verifier).mobile_socket,base_url=BASE) as client:
        def body():
            yield b"synthetic staged upload"
            path.unlink()
        assert client.post("/api/items?filename=revoked.txt",headers=headers(token),content=body()).status_code==401
        assert store.list("", "", 60, 0)[1]==0

def test_remote_owner_mode_without_access_fails_closed(tmp_path):
    with Store(tmp_path/"inbox") as store:
        with pytest.raises(ValueError):
            create_app(store,42000,"synthetic-owner",cloudflare_desktop_owner=True)


def test_remote_folder_review_is_local_metadata_only(tmp_path,access_fixture):
    from universal_inbox.import_review import ImportReview
    verifier,token,_=access_fixture
    review=ImportReview(tmp_path/"review",demo=True)
    try:
        private_sources=review.sources()["sources"]
        assert private_sources
        nonlocal_id=private_sources[0]["id"]
        with Store(tmp_path/"inbox") as store, TestClient(make(store,verifier,review=review).mobile_socket,base_url=BASE) as client:
            h=headers(token)
            assert client.get("/api/import/sources",headers=h).json()=={"sources":[]}
            assert client.get("/api/capabilities",headers=h).json()["import_review"]["enabled"] is True
            assert client.get("/api/import/catalog",params={"source":nonlocal_id},headers=h).status_code==404
            assert client.get("/api/import/preview",params={"source":nonlocal_id,"item":"a"*64,"publication":"b"*32},headers=h).status_code==404
            assert client.post("/api/import/decisions",json={"source":nonlocal_id},headers=h).status_code==404
            created=client.post("/api/import/folders",headers=h,json={"name":"Browser folder","files":[{"path":"synthetic.txt","size_bytes":32,"last_modified":1}]})
            assert created.status_code==200
            catalog=created.json()
            source=catalog["source"]["id"]
            assert client.get("/api/import/catalog",params={"source":source},headers=h).status_code==200
            listing=client.get("/api/import/sources",headers=h).json()
            assert len(listing["sources"])==1 and listing["sources"][0]["kind"]=="local_folder"
            assert "nextcloud" not in listing and "filesystem" not in listing
            assert client.post("/api/import/folders",headers={"CF-Access-Jwt-Assertion":token()},json={}).status_code==403
    finally:
        review.close()
