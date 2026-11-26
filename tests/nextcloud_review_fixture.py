"""Run the real local review API against an in-process synthetic DAV server."""

from argparse import ArgumentParser
from base64 import b64encode
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import sys
from urllib.parse import quote
from xml.sax.saxutils import escape

import httpx

from universal_inbox import __main__ as cli
from universal_inbox.import_review import ImportReview, _demo_pdf


HOST = "archive.example.test"
PASSWORD = "fixture-app-password"
ACCOUNTS = {"fixture-user": "sample-owner", "fixture-other": "sample-other"}
ARCHIVE_FILES = 1601
FOLDER_LIST_SIZE = 201
METRIC_KEYS = ("get", "propfind", "non_read", "nested_folder_propfind", "preview_get", "folderlist_propfind")
DAV = "/remote.php/dav/"


def streamed(status, body=b"", **headers):
    return httpx.Response(status, headers={"Content-Length": str(len(body)), **headers},
                          stream=httpx.ByteStream(body))


def multistatus(*rows):
    body = '<?xml version="1.0" encoding="UTF-8"?><d:multistatus xmlns:d="DAV:">' + "".join(rows) + "</d:multistatus>"
    return streamed(207, body.encode("utf-8"), **{"Content-Type": "application/xml; charset=utf-8"})


def resource(path, properties="", *, access_denied=False):
    href = escape(path)
    if access_denied:
        payload = "<d:status>HTTP/1.1 403 Forbidden</d:status>"
    else:
        payload = ("<d:propstat><d:prop>" + properties
                   + "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>")
    return "<d:response><d:href>" + href + "</d:href>" + payload + "</d:response>"


def etag(data):
    return '"' + sha256(data).hexdigest() + '"'


def folder(path):
    return resource(quote(path, safe="/"), "<d:resourcetype><d:collection/></d:resourcetype>")


def file(path, data):
    return resource(quote(path, safe="/"), (
        "<d:resourcetype/><d:getcontentlength>" + str(len(data)) + "</d:getcontentlength>"
        "<d:getetag>" + etag(data) + "</d:getetag>"
        "<d:getlastmodified>Mon, 02 Nov 2026 11:00:00 GMT</d:getlastmodified>"
    ))


def fixture_transport(metrics_file=None):
    counts = dict.fromkeys(METRIC_KEYS, 0)
    if metrics_file is not None and metrics_file.is_file():
        saved = json.loads(metrics_file.read_text(encoding="utf-8"))
        counts.update({key: saved.get(key, 0) for key in METRIC_KEYS})
    files = {
        f"Archiv/{number:04}.txt": f"Synthetischer Nextcloud-Text {number:04}.\n".encode("utf-8")
        for number in range(1, ARCHIVE_FILES + 1)
    }
    files.update({
        "Kurzanleitung.txt": b"Synthetische Nextcloud-Anleitung.\n",
        "Archiv/Vorschau.pdf": _demo_pdf(),
        "Archiv/Unterordner/Ungesehen.txt": b"Synthetische Datei im Unterordner.\n",
    })
    children = {
        "": ("Archiv", "Leer", "Ohne Zugriff", "Ordnerliste"),
        "Archiv": ("Unterordner",),
        "Archiv/Unterordner": (),
        "Leer": (),
        "Ordnerliste": tuple(f"Ordner {number:04}" for number in range(1, FOLDER_LIST_SIZE + 1)),
    }
    for entry in children["Ordnerliste"]:
        children["Ordnerliste/" + entry] = ()
    accounts = {}
    for username, account in ACCOUNTS.items():
        # Build the same Basic authorization header the actual adapter will send.
        header = "Basic " + b64encode(f"{username}:{PASSWORD}".encode("utf-8")).decode("ascii")
        accounts[header] = account

    def count(request, relative):
        method = request.method.lower()
        counts[method if method in ("get", "propfind") else "non_read"] += 1
        if method == "get":
            counts["preview_get"] += 1
        elif method == "propfind":
            if relative == "Archiv/Unterordner/":
                counts["nested_folder_propfind"] += 1
            elif relative == "Ordnerliste/":
                counts["folderlist_propfind"] += 1
        if metrics_file is not None:
            staged = metrics_file.with_name(metrics_file.name + ".part")
            staged.write_text(json.dumps(counts, separators=(",", ":")), encoding="utf-8")
            staged.replace(metrics_file)

    def handle(request):
        account = accounts.get(request.headers.get("authorization"))
        path = request.url.path
        root = DAV + "files/" + (account or "!") + "/"
        relative = path.removeprefix(root) if path.startswith(root) else None
        count(request, relative)
        if request.url.scheme != "https" or request.url.host != HOST or request.url.port not in (None, 443):
            return streamed(421)
        if account is None:
            return streamed(401)
        if request.method == "PROPFIND":
            if request.headers.get("depth") == "0" and path == DAV:
                return multistatus(resource(
                    DAV, f"<d:current-user-principal><d:href>{DAV}principals/users/{account}/</d:href>"
                    "</d:current-user-principal>",
                ))
            if relative is None or request.headers.get("depth") != "1":
                return streamed(404)
            current = relative.removesuffix("/")
            if current == "Ohne Zugriff":
                return streamed(403)
            if current not in children:
                return streamed(404)
            return multistatus(
                folder(root + relative),
                *(folder(root + relative + name + "/") for name in children[current]),
                *(file(root + name, data) for name, data in files.items() if name.rpartition("/")[0] == current),
            )
        if request.method == "GET" and relative in files:
            data = files[relative]
            if request.headers.get("if-match") != etag(data):
                return streamed(412)
            return streamed(200, data, ETag=etag(data))
        return streamed(405)

    return httpx.MockTransport(handle)


def main():
    parser = ArgumentParser(add_help=False)
    parser.add_argument("--metrics-file", type=Path)
    args, options = parser.parse_known_args()
    cli.ImportReview = partial(ImportReview, nextcloud_transport=fixture_transport(args.metrics_file))
    sys.argv[1:] = [*options, "--import-review", "--import-nextcloud-host", HOST, "--no-browser"]
    return cli.main()


if __name__ == "__main__":
    raise SystemExit(main())
