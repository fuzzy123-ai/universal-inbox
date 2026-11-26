"""Isolated loopback fixture for the browser matrix."""

import asyncio
import json
import logging
import secrets
import socket
import sys
from contextlib import closing
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

import trustme
import uvicorn
from starlette.responses import HTMLResponse, PlainTextResponse

from universal_inbox.__main__ import LocalServer
from universal_inbox.app import create_app
from universal_inbox.intranet import Intranet
from universal_inbox.intranet_auth import IntranetAuth, derive
from universal_inbox.store import Store


PASSWORD = b"synthetic-browser-matrix-password"
EDGE_COOKIE = b"matrix_edge=synthetic"
PUBLIC_HOST = "inbox-matrix.test"
TUNNEL_PEER = IPv4Address("192.168.90.2")
INSTALL_ASSETS = {"/manifest.webmanifest", "/inbox-worker.js"}
SHARE_DRIVER = """<!doctype html><meta charset="utf-8"><title>Test share</title>
<form action="/android/share" method="post" enctype="multipart/form-data">
<label>Datei <input name="files" type="file"></label><button>Teilen</button></form>"""


def simulate_edge(app, browser_origin):
    """Forward the loopback browser to the real tunnel-side app boundary."""
    browser_origin = browser_origin.encode("ascii")
    public_origin = f"https://{PUBLIC_HOST}".encode("ascii")

    async def edge(scope, receive, send):
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        headers = scope["headers"]
        path = scope["path"]
        if path in INSTALL_ASSETS or path == "/android/test-share":
            cookies = [part.strip() for key, value in headers if key == b"cookie" for part in value.split(b";")]
            if EDGE_COOKIE not in cookies:
                await PlainTextResponse("edge_sign_in_required", status_code=403)(scope, receive, send)
                return
        if path == "/android/test-share" and scope["method"] == "GET":
            await HTMLResponse(SHARE_DRIVER)(scope, receive, send)
            return

        forwarded = []
        for key, value in headers:
            if key == b"host":
                value = PUBLIC_HOST.encode("ascii")
            if key == b"origin" and value == browser_origin:
                value = public_origin
            forwarded.append((key, value))
        await app({**scope, "headers": forwarded, "client": (str(TUNNEL_PEER), 50000)}, receive, send)

    return edge


async def serve(directory):
    certificate_path = directory / "fixture.pem"
    certificate = trustme.CA().issue_cert("127.0.0.1")
    certificate.private_key_and_cert_chain_pem.write_to_path(certificate_path)
    certificate.cert_chain_pems[0].write_to_path(directory / "leaf.pem")
    with closing(socket.socket()) as owner_socket, closing(socket.socket()) as mobile_socket:
        for listener in (owner_socket, mobile_socket):
            listener.bind(("127.0.0.1", 0))
        owner_port = owner_socket.getsockname()[1]
        mobile_port = mobile_socket.getsockname()[1]
        mobile_origin = f"https://127.0.0.1:{mobile_port}"
        token = secrets.token_urlsafe(32)
        intranet = Intranet(IPv4Address("192.168.90.1"), mobile_port, IPv4Network("192.168.90.0/24"),
                            hostname=PUBLIC_HOST, tunnel_peer=TUNNEL_PEER)
        salt = secrets.token_bytes(16)
        auth = IntranetAuth(salt, derive(PASSWORD, salt))
        with Store(directory / "data") as store:
            app = create_app(store, owner_port, token, android_web_app=True, intranet=intranet, intranet_auth=auth)
            started = 0

            def ready():
                nonlocal started
                started += 1
                if started == 2:
                    print(json.dumps({"owner": f"http://127.0.0.1:{owner_port}",
                                      "mobile": mobile_origin, "token": token,
                                      "certificate": str(directory / "leaf.pem")}), flush=True)

            options = dict(host="127.0.0.1", access_log=False, log_config=None, proxy_headers=False,
                           ws="none", loop="asyncio", http="h11", timeout_graceful_shutdown=3)
            owner = LocalServer(uvicorn.Config(app, port=owner_port, **options), ready)
            mobile = LocalServer(uvicorn.Config(simulate_edge(app, mobile_origin), port=mobile_port,
                                                ssl_certfile=str(certificate_path), **options), ready)

            def stop_on_eof():
                sys.stdin.buffer.read()
                owner.should_exit = mobile.should_exit = True

            Thread(target=stop_on_eof, daemon=True).start()
            await asyncio.gather(owner.serve(sockets=[owner_socket]), mobile.serve(sockets=[mobile_socket]))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    with TemporaryDirectory(prefix="inbox-browser-matrix-") as temporary:
        asyncio.run(serve(Path(temporary)))
