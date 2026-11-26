import httpx
import pytest
from fastapi.testclient import TestClient
from universal_inbox.app import create_app
from universal_inbox.connections import Connections
from universal_inbox.login_urls import login_url
from universal_inbox.paperless import Paperless
from universal_inbox.store import Store


@pytest.mark.parametrize("value,expected", [
    ("http://127.0.0.1:18888", "http://127.0.0.1:18888/"),
    ("https://Archive.Example.Test:443/paperless/", "https://archive.example.test/paperless/"),
    ("https://archive.example.test:8443/", "https://archive.example.test:8443/"),
])
def test_personal_login_urls_allow_configured_https_or_literal_loopback(value, expected):
    assert login_url(value, loopback_http=True) == expected


@pytest.mark.parametrize("value", [
    "http://archive.example.test/", "http://localhost:18888/", "http://127.1:18888/",
    "http://2130706433:18888/", "http://0x7f000001:18888/", "http://127.0.0.1.example.test/",
    "http://127.0.0.1:0/", "http://127.0.0.1:65536/", "https://archive.example.test:/",
    "https://user:" + "password@archive.example.test/", "https://archive.example.test/?",
    "https://archive.example.test/#", "https://archive.example.test/?token=fixture",
    "https://archive.example.test/%0a", "https://archive.example.test/%5c",
    "https://archive.example.test/ bad", "file:///fixture", "javascript:alert(1)",
    "https://", "https://archive.example.test/\\evil", "https://bad_host.example.test/", None,
])
def test_login_urls_reject_unsafe_or_ambiguous_addresses(value):
    with pytest.raises(ValueError):
        login_url(value, loopback_http=True)


@pytest.mark.parametrize("base,override,expected", [
    ("http://127.0.0.1:18888", None, "http://127.0.0.1:18888/"),
    ("http://127.0.0.1:18766", "https://archive.example.test/", "https://archive.example.test/"),
    ("https://archive.example.test/paperless/", None, "https://archive.example.test/paperless/"),
])
def test_managed_login_matches_explicit_address_or_actual_service_base(tmp_path, base, override, expected):
    service = Paperless("a" * 40, base_url=base, transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"user": {"username": "fixture-import"}})))
    try:
        with Store(tmp_path / "data") as store, TestClient(create_app(
                store, 45999, "fixture-owner", paperless=service, paperless_login_url=override),
                base_url="http://127.0.0.1:45999") as client:
            assert client.get("/api/connections").status_code == 401
            response = client.get("/api/connections", headers={"Authorization": "Bearer fixture-owner"})
            assert response.json()["connections"]["paperless"]["login_url"] == expected
    finally:
        service.close()


def test_local_setup_login_uses_approved_port_without_credentials(tmp_path):
    with Store(tmp_path / "data") as store:
        connections = Connections(store, {"paperless": 18888})
        app = create_app(store, 45999, "fixture-owner", connections=connections)
        with TestClient(app, base_url="http://127.0.0.1:45999") as client:
            response = client.get("/api/connections", headers={"Authorization": "Bearer fixture-owner"})
            assert response.json()["connections"]["paperless"]["login_url"] == "http://127.0.0.1:18888/"


def test_login_override_cannot_invent_an_unconfigured_service(tmp_path):
    with Store(tmp_path / "data") as store, pytest.raises(ValueError):
        create_app(store, 45999, "fixture-owner", paperless_login_url="https://archive.example.test/")


@pytest.mark.parametrize("target,configured,accepted", [
    ("https://archive.example.test/", True, True),
    ("http://127.0.0.1:18888/", True, True),
    ("https://archive.example.test/", False, False),
    ("http://archive.example.test/", True, False),
])
def test_cli_personal_login_requires_an_explicit_connector(monkeypatch, target, configured, accepted):
    import sys
    from universal_inbox import __main__ as cli
    calls = []
    monkeypatch.setattr(cli, "run", lambda options: calls.append(options.paperless_login_url) or True)
    args = ["inbox", "--no-browser", "--paperless-login-url", target]
    if configured:
        args += ["--local-paperless-port", "18888"]
    monkeypatch.setattr(sys, "argv", args)
    assert cli.main() == (0 if accepted else 1)
    assert calls == ([target] if accepted else [])
