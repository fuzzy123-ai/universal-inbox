import asyncio

import httpx
import pytest

from nextcloud_review_fixture import HOST, etag, file, folder, multistatus, resource, streamed
from universal_inbox import import_nextcloud as dav
from universal_inbox.import_catalog import CatalogStatus


DAV = "/remote.php/dav/"
ROOT = DAV + "files/canonical/"
CONTENT = b"safe preview bytes"


def principal(href=DAV + "principals/users/canonical/"):
    return multistatus(resource(
        DAV, "<d:current-user-principal><d:href>" + href + "</d:href></d:current-user-principal>",
    ))


def connect_with(handler, host=HOST):
    provider = dav.NextcloudImport(host, transport=httpx.MockTransport(handler))
    asyncio.run(provider.connect("login-alias", "synthetic-password"))
    return provider


@pytest.mark.parametrize("host", (
    "", "localhost", "127.0.0.1", "0x7f.0.0.0x1", "http://archive.example.test",
    HOST + ":443", HOST + ".", HOST + "/path", "owner@" + HOST, "-bad.example.test",
    "white space.example.test", "archive.example.test\n", "archive.exämple.test",
))
def test_only_dns_hostnames(host):
    with pytest.raises(ValueError):
        dav.validate_host(host)


def test_principal_paths_and_conditional_preview():
    calls = []

    def server(request):
        calls.append((request.method, request.url.path, request.headers.get("depth")))
        assert request.url.scheme == "https" and request.url.host == HOST
        assert request.url.port in (None, 443)
        assert request.headers["Accept-Encoding"] == "identity"
        assert request.headers["Authorization"].startswith("Basic ")
        assert "Cookie" not in request.headers
        if request.url.path == DAV:
            return principal()
        if request.method == "PROPFIND":
            return multistatus(
                folder(ROOT), folder(ROOT + "empty/"), file(ROOT + "A & B.txt", CONTENT),
            )
        assert request.headers["If-Match"] == etag(CONTENT)
        return streamed(200, CONTENT, ETag=etag(CONTENT), **{"Content-Type": "text/html"})

    provider = connect_with(server, HOST.upper())
    assert provider.origin == "https://" + HOST
    scope = asyncio.run(provider.list_folder(()))
    assert scope.status is CatalogStatus.AVAILABLE
    assert scope.folders == (("empty",),)
    assert scope.file_count == 1
    item, = scope.snapshot.items
    assert item.name == "A & B.txt"
    assert item.etag == etag(CONTENT)
    assert asyncio.run(provider.preview(item)) == CONTENT
    assert calls == [("PROPFIND", DAV, "0"), ("PROPFIND", ROOT, "1"), ("GET", ROOT + item.name, None)]
    provider.close()
    with pytest.raises(dav.NextcloudProblem) as exc:
        provider.connection(())
    assert exc.value.code == "import_nextcloud_disconnected"


@pytest.mark.parametrize("href", (
    "https://unlisted.example.test" + DAV + "principals/users/canonical/",
    "https://" + HOST + ":444" + DAV + "principals/users/canonical/",
    "https://user@" + HOST + DAV + "principals/users/canonical/",
    "//" + HOST + DAV + "principals/users/canonical/",
    DAV + "principals/users/%2Fescape/",
    DAV + "principals/users/%252e%252e/",
    DAV + "principals/users/%255cescape/",
    DAV + "principals/users/%2e%2e/",
    DAV + "principals/users/canonical/extra",
    DAV + "principals/users/canonical/?",
))
def test_unsafe_principal_rejected_without_followup(href):
    calls = []

    def server(request):
        calls.append(request.url.path)
        return principal(href)

    with pytest.raises(dav.NextcloudProblem) as exc:
        connect_with(server)
    assert exc.value.code == "import_nextcloud_incomplete"
    assert calls == [DAV]


@pytest.mark.parametrize("href", (
    DAV + "files/canonical-neighbor/private.txt",
    ROOT + "%2e%2e/private.txt",
    ROOT + "%252fprivate.txt",
    ROOT + "descendant/file.txt",
    ROOT + "malformed%qz.txt",
    "https://other.example.test" + ROOT + "other.txt",
))
def test_unsafe_listing_is_incomplete_without_publishable_items(href):
    def server(request):
        if request.url.path == DAV:
            return principal()
        return multistatus(folder(ROOT), resource(href, "<d:resourcetype/>"))

    provider = connect_with(server)
    scope = asyncio.run(provider.list_folder(()))
    assert scope.status is CatalogStatus.INCOMPLETE
    assert scope.snapshot is None
    assert scope.folders == ()


@pytest.mark.parametrize("headers,status,code", (
    ({"Location": "https://other.example.test/private"}, 302, "import_nextcloud_unavailable"),
    ({"Content-Encoding": "gzip"}, 207, "import_nextcloud_incomplete"),
    ({"Content-Length": "65537"}, 207, "import_nextcloud_incomplete"),
    ({}, 401, "import_nextcloud_access_denied"),
))
def test_rejected_response_body_is_never_read(headers, status, code):
    class Guard(httpx.AsyncByteStream):
        async def __aiter__(self):
            pytest.fail("Rejected response body was accessed")
            yield b""

    calls = []

    def server(request):
        calls.append(request.url.host)
        return httpx.Response(status, headers=headers, stream=Guard())

    with pytest.raises(dav.NextcloudProblem) as exc:
        connect_with(server)
    assert exc.value.code == code
    assert calls == [HOST]


@pytest.mark.parametrize("body", (
    b'<!DOCTYPE d:multistatus [<!ENTITY content "private-value">]><d:multistatus xmlns:d="DAV:"/>',
    b'<!DOCTYPE d:multistatus SYSTEM "https://never.example.test/"><d:multistatus xmlns:d="DAV:"/>',
    b'<d:multistatus xmlns:d="DAV:">&unknown;</d:multistatus>',
    b'<?xml version="1.0" encoding="nextcloud-malformed-encoding"?><d:multistatus xmlns:d="DAV:"/>',
))
def test_untrusted_or_malformed_xml_is_rejected(body):
    with pytest.raises(dav.NextcloudProblem) as exc:
        connect_with(lambda _request: streamed(207, body))
    assert exc.value.code == "import_nextcloud_incomplete"


def test_unreadable_child_keeps_navigation_but_blocks_publication_and_empty_is_available():
    def server(request):
        if request.url.path == DAV:
            return principal()
        if request.url.path == ROOT:
            return multistatus(folder(ROOT), folder(ROOT + "empty/"), resource(ROOT + "locked/", access_denied=True))
        if request.url.path == ROOT + "locked/":
            return streamed(403)
        return multistatus(folder(ROOT + "empty/"))

    provider = connect_with(server)
    parent = asyncio.run(provider.list_folder(()))
    assert parent.status is CatalogStatus.INCOMPLETE
    assert parent.snapshot is None
    assert parent.folders == (("empty",), ("locked",))
    empty = asyncio.run(provider.list_folder(("empty",)))
    assert empty.status is CatalogStatus.AVAILABLE and empty.snapshot.items == ()
    denied = asyncio.run(provider.list_folder(("locked",)))
    assert denied.status is CatalogStatus.ACCESS_DENIED and denied.snapshot is None


@pytest.mark.parametrize("result", (
    lambda: streamed(412),
    lambda: streamed(200, b"unsafe", ETag='"wrong"'),
    lambda: streamed(200, b"x", ETag=etag(CONTENT)),
))
def test_preview_never_returns_nonmatching_bytes(result):
    def server(request):
        if request.url.path == DAV:
            return principal()
        if request.method == "PROPFIND":
            return multistatus(folder(ROOT), file(ROOT + "file.txt", CONTENT))
        return result()

    provider = connect_with(server)
    item, = asyncio.run(provider.list_folder(())).snapshot.items
    with pytest.raises(dav.NextcloudProblem) as exc:
        asyncio.run(provider.preview(item))
    assert exc.value.code == "import_conflict"


def test_listing_does_not_silently_truncate(monkeypatch):
    monkeypatch.setattr(dav, "MAX_ENTRIES", 2)

    def server(request):
        if request.url.path == DAV:
            return principal()
        return multistatus(folder(ROOT), *(file(ROOT + f"{number}.txt", CONTENT) for number in range(3)))

    provider = connect_with(server)
    scope = asyncio.run(provider.list_folder(()))
    assert scope.status is CatalogStatus.INCOMPLETE and scope.snapshot is None


def test_absolute_deadline_covers_response_headers(monkeypatch):
    monkeypatch.setattr(dav, "REQUEST_DEADLINE", 0.01)

    async def server(_request):
        await asyncio.sleep(1)
        return principal()

    with pytest.raises(dav.NextcloudProblem) as exc:
        connect_with(server)
    assert exc.value.code == "import_nextcloud_unavailable"
