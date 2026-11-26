"""Loopback-only synthetic providers used by connections.e2e.cjs."""
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4
import base64
import json
import re
import runpy
import sys

DAV = b"""<d:multistatus xmlns:d="DAV:"><d:response><d:propstat>
<d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop>
<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>"""
DAV_ROOT = "/remote.php/dav/files/inbox-test/Universal Inbox/"
DAV_AUTH = "Basic " + base64.b64encode(b"inbox-test:synthetic-dav-password").decode()
PAPERLESS_AUTH = "Token " + ("e" * 40)
COPIES = {}
TASKS = {}
DOCUMENTS = {}


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def response(self, code, content=b"", content_type="application/octet-stream"):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        if content:
            self.wfile.write(content)

    def json_response(self, value):
        self.response(200, json.dumps(value).encode(), "application/json")

    def body(self):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= 2 * 1024 * 1024:
            return b""
        return self.rfile.read(size)

    def do_PROPFIND(self):
        if self.server.kind != "dav" or self.headers.get("Authorization") != DAV_AUTH:
            return self.response(403)
        self.body()
        if unquote(self.path) != DAV_ROOT:
            return self.response(404)
        self.response(207, DAV, "application/xml")

    def do_PUT(self):
        if self.server.kind != "dav" or self.headers.get("Authorization") != DAV_AUTH:
            return self.response(403)
        path = unquote(self.path)
        content = self.body()
        if not path.startswith(DAV_ROOT) or not content or self.headers.get("If-None-Match") != "*":
            return self.response(400)
        if path in COPIES:
            return self.response(412)
        COPIES[path] = content
        self.response(201)

    def do_GET(self):
        if self.server.kind == "dav":
            if self.headers.get("Authorization") != DAV_AUTH:
                return self.response(403)
            original = COPIES.get(unquote(self.path))
            return self.response(200, original) if original is not None else self.response(404)
        if self.headers.get("Authorization") != PAPERLESS_AUTH:
            return self.response(401)
        url = urlsplit(self.path)
        params = parse_qs(url.query)
        if url.path == "/api/tasks/":
            task = params.get("task_id", [""])[0]
            related = TASKS.get(task)
            return self.json_response([] if related is None else [
                {"task_id": task, "status": "SUCCESS", "related_document": related}
            ])
        if url.path == "/api/documents/":
            return self.json_response({"results": []})
        match = re.fullmatch(r"/api/documents/([0-9]+)/download/", url.path)
        if match and params.get("version") == [match.group(1)] and params.get("original") == ["true"]:
            content = DOCUMENTS.get(int(match.group(1)))
            if content is not None:
                return self.response(200, content)
        return self.response(404)

    def do_POST(self):
        if self.server.kind != "paperless" or self.headers.get("Authorization") != PAPERLESS_AUTH:
            return self.response(401)
        if self.path != "/api/documents/post_document/":
            return self.response(404)
        content_type = self.headers["Content-Type"]
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode("ascii") + self.body()
        )
        if not message.is_multipart():
            return self.response(400)
        document = next((part.get_payload(decode=True) for part in message.iter_parts()
                         if part.get_param("name", header="content-disposition") == "document"), None)
        if not document:
            return self.response(400)
        doc_id = len(DOCUMENTS) + 1
        DOCUMENTS[doc_id] = document
        task = str(uuid4())
        TASKS[task] = doc_id
        return self.json_response(task)


def main():
    temporary = Path(sys.argv[1])
    fixtures = runpy.run_path(str(Path(__file__).with_name("paperless_fixtures.py")))
    for suffix in ("pdf", "docx"):
        (temporary / f"synthetic.{suffix}").write_bytes(fixtures[f"{suffix}_fixture"]("Synthetic connector acceptance"))
    servers = []
    for kind in ("dav", "paperless"):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        server.kind = kind
        servers.append(server)
        Thread(target=server.serve_forever, daemon=True).start()
    print(json.dumps({server.kind: server.server_port for server in servers}), flush=True)
    try:
        sys.stdin.buffer.read()
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
