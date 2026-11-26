"""Start the private local Inbox service."""

from argparse import ArgumentParser
from contextlib import ExitStack
from ipaddress import IPv4Address, IPv4Network
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import stat
import subprocess
import sys
from threading import Event, Thread
from urllib.parse import urlsplit

import uvicorn

from universal_inbox.app import create_app
from universal_inbox.connections import Connections
from universal_inbox.access import CloudflareAccess
from universal_inbox.downloads import Downloads
from universal_inbox.import_filesystem import FilesystemImport
from universal_inbox.import_nextcloud import validate_host
from universal_inbox.import_review import ImportReview
from universal_inbox.intranet import Intranet, MobileTunnel
from universal_inbox.intranet_auth import IntranetAuth, initialize_password, initialize_password_window
from universal_inbox.nextcloud import FOLDER, Nextcloud
from universal_inbox.paperless import Paperless
from universal_inbox.login_urls import login_url
from universal_inbox.store import DEFAULT_UPLOAD_LIMIT, Store, StoreBusy


class LocalArguments(ArgumentParser):
    def error(self, _message):
        raise ValueError()


def data_directory():
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or "")
        if not base.is_absolute():
            base = Path.home() / ".local" / "share"
    return base / "UniversalInbox"


def write_launch_file(path, url, token):
    info = path.parent.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if not stat.S_ISDIR(info.st_mode) or reparse:
        raise ValueError()
    if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    staged = path.with_name(path.name + ".part")
    fd = os.open(staged, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as descriptor:
            json.dump({"url": url, "token": token}, descriptor)
            descriptor.flush()
            os.fsync(descriptor.fileno())
        # Readers can only see the descriptor after its handle is closed.
        # Both operations publish without replacing an existing descriptor.
        if os.name == "nt":
            os.rename(staged, path)
        else:
            os.link(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def open_browser(url):
    try:
        if os.name == "nt":
            os.startfile(url)
        else:
            command = "/usr/bin/open" if sys.platform == "darwin" else "xdg-open"
            # A browser launcher is an external program. Discard its diagnostics.
            child = subprocess.Popen(
                [command, url], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
            )
            if child.wait() != 0:
                print("INBOX_BROWSER_FAILED", flush=True)
    except OSError:
        print("INBOX_BROWSER_FAILED", flush=True)


class LocalServer(uvicorn.Server):
    def __init__(self, config, on_ready):
        super().__init__(config)
        self.on_ready = on_ready
        self.published = False

    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if self.started and not self.should_exit:
            try:
                self.on_ready()
            except (OSError, ValueError):
                self.should_exit = True
            else:
                self.published = True


def watch_parent(server):
    try:
        if sys.stdin is not None:
            while os.read(sys.stdin.fileno(), 1):
                pass
    except (OSError, ValueError):
        pass
    server.should_exit = True


def start_intranet(app, intranet, cert, key, cleanup):
    listener = cleanup.enter_context(socket.socket())
    if os.name == "nt":
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    listener.bind((str(intranet.address), intranet.port))
    ready = Event()
    config = uvicorn.Config(
        app, host=str(intranet.address), port=intranet.port, ssl_certfile=str(cert), ssl_keyfile=str(key),
        loop="asyncio", http="h11", ws="none", interface="asgi3", proxy_headers=False,
        access_log=False, log_config=None, server_header=False, limit_concurrency=16, timeout_graceful_shutdown=5,
    )
    tls = LocalServer(config, ready.set)
    thread = Thread(target=tls.run, kwargs={"sockets": [listener]}, name="intranet-https", daemon=True)
    thread.start()

    def close():
        tls.should_exit = True
        thread.join(timeout=8)

    cleanup.callback(close)
    if not ready.wait(12):
        raise ValueError("Intranet HTTPS listener unavailable")


MOBILE_SOCKET = Path("/run/inbox-mobile/mobile.sock")


def start_mobile_socket(app, cleanup):
    directory = MOBILE_SOCKET.parent
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("The mobile socket directory must be private")
    listener = cleanup.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
    if os.path.lexists(MOBILE_SOCKET):
        stale = MOBILE_SOCKET.lstat()
        if not stat.S_ISSOCK(stale.st_mode) or stale.st_uid != os.getuid():
            raise ValueError("The mobile socket path is already occupied")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as test:
            test.settimeout(1)
            try:
                test.connect(os.fspath(MOBILE_SOCKET))
            except ConnectionRefusedError:
                MOBILE_SOCKET.unlink()
            else:
                raise ValueError("The mobile socket is already listening")
    listener.bind(os.fspath(MOBILE_SOCKET))
    cleanup.callback(MOBILE_SOCKET.unlink, missing_ok=True)
    MOBILE_SOCKET.chmod(0o600)
    ready = Event()
    config = uvicorn.Config(
        app.mobile_socket, uds=os.fspath(MOBILE_SOCKET), loop="asyncio", http="h11",
        ws="none", interface="asgi3", proxy_headers=False, access_log=False,
        log_config=None, server_header=False, limit_concurrency=16, timeout_graceful_shutdown=8,
    )
    server = LocalServer(config, ready.set)
    thread = Thread(target=server.run, kwargs={"sockets": [listener]}, name="mobile-socket", daemon=True)
    thread.start()

    def stop():
        server.should_exit = True
        thread.join(timeout=12)

    cleanup.callback(stop)
    if not ready.wait(12):
        raise ValueError("Mobile socket unavailable")


def run(options):
    filesystem = None
    if options.import_local_root is not None:
        filesystem = FilesystemImport(options.import_local_root, options.data_dir, launch_file=options.launch_file)
    intranet_auth = IntranetAuth.from_file(options.intranet_password_file) if options.intranet_password_file else None
    bind_host = "0.0.0.0" if options.pod_pilot else "127.0.0.1"
    with Store(options.data_dir, options.upload_limit) as store, socket.socket() as listener, ExitStack() as cleanup:
        if os.name == "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind((bind_host, options.port))
        port = listener.getsockname()[1]
        url = f"http://127.0.0.1:{port}/"
        token = secrets.token_urlsafe(32)
        import_review = None
        if options.import_review or options.cloudflare_desktop_owner:
            import_review = ImportReview(store.root / "import-review", demo=options.import_demo,
                                         nextcloud_host=options.import_nextcloud_host, filesystem=filesystem)
            cleanup.callback(import_review.close)
        paperless = None
        if options.paperless_link:
            paperless = Paperless.from_socket(
                Path("/run/paperless-link/paperless.sock"), Path("/run/secrets/ui-pilot-paperless-token"),
            )
            cleanup.callback(paperless.close)
            if options.paperless_auto:
                cleanup.callback(paperless.start_automatic(store))
        nextcloud = None
        if options.nextcloud_link:
            nextcloud = Nextcloud.from_socket(
                Path("/run/nextcloud-link/nextcloud.sock"), Path("/run/secrets/ui-pilot-nextcloud-dav"),
            )
            cleanup.callback(nextcloud.start(store))
        profiles = {name: value for name, value in (
            ("nextcloud", options.local_nextcloud_port), ("paperless", options.local_paperless_port)
        ) if value is not None}
        connections = None
        if profiles:
            if port in profiles.values():
                raise ValueError()
            connections = Connections(store, profiles, options.local_nextcloud_folder or (FOLDER,))
            cleanup.callback(connections.start())
        deletion_adapters = None
        if getattr(options, "deletion_link", False):
            from .deletion_link import DeletionLink, SOCKET
            deletion_link = DeletionLink(SOCKET)
            cleanup.callback(deletion_link.close)
            deletion_adapters = deletion_link.adapters()
        app = create_app(store, port, token, paperless=paperless, nextcloud=nextcloud,
                         paperless_auto=options.paperless_auto, connections=connections,
                         nextcloud_login_url=options.nextcloud_login_url,
                         paperless_login_url=getattr(options, "paperless_login_url", None),
                         android_web_app=options.android_web_app, intranet=options.intranet,
                         intranet_auth=intranet_auth, mobile_tunnel=options.mobile_tunnel, cleanup=cleanup,
                         cloudflare_access=options.cloudflare_access, import_review=import_review,
                         downloads=options.downloads, cloudflare_desktop_owner=options.cloudflare_desktop_owner,
                         deletion_adapters=deletion_adapters)
        if options.intranet is not None:
            start_intranet(app, options.intranet, options.intranet_cert, options.intranet_key, cleanup)
        if options.mobile_tunnel is not None:
            start_mobile_socket(app, cleanup)

        def ready():
            if options.launch_file:
                write_launch_file(options.launch_file, url, token)
            print("INBOX_READY", flush=True)
            if not options.no_browser:
                Thread(target=open_browser, args=(f"{url}#token={token}",), daemon=True).start()

        config = uvicorn.Config(
            app, host=bind_host, port=port, loop="asyncio", http="h11", ws="none",
            interface="asgi3", proxy_headers=False, server_header=False,
            # Let active requests and their worker threads finish before the
            # store lock is released. The desktop can stop the whole process.
            access_log=False, log_config=None,
        )
        server = LocalServer(config, ready)
        if options.parent_pipe:
            Thread(target=watch_parent, args=(server,), daemon=True).start()
        server.run(sockets=[listener])
        return server.published


def main():
    logging.disable(logging.CRITICAL)
    parser = LocalArguments(description="Run Universal Inbox on local loopback.")
    parser.add_argument("--data-dir", type=Path, default=data_directory())
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--upload-limit", type=int, default=DEFAULT_UPLOAD_LIMIT)
    parser.add_argument("--launch-file", type=Path)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--parent-pipe", action="store_true")
    parser.add_argument("--pod-pilot", action="store_true", help="Use only inside the private Podman pilot network.")
    parser.add_argument("--paperless-link", action="store_true")
    parser.add_argument("--paperless-auto", action="store_true",
                        help="Automatically send newly stored eligible documents to configured Paperless.")
    parser.add_argument("--nextcloud-link", action="store_true")
    parser.add_argument("--deletion-link", action="store_true", help="Enable the private native deletion broker in the owner-only Podman deployment.")
    parser.add_argument("--android-web-app", action="store_true", help="Enable the local Android web-app pilot.")
    parser.add_argument("--downloads-dir", type=Path, help="Absolute path to the read-only download catalogue.")
    parser.add_argument("--downloads-manifest-sha256", help="Independently approved lowercase download manifest SHA-256.")
    parser.add_argument("--import-review", action="store_true", help="Enable owner-only local import review.")
    parser.add_argument("--import-demo", action="store_true", help="Include synthetic sources in local import review.")
    parser.add_argument("--import-nextcloud-host", help="HTTPS DNS hostname for owner-only Nextcloud import review.")
    parser.add_argument("--import-local-root", type=Path, help="Local folder for owner-only read-only import review.")
    parser.add_argument("--intranet-bind", type=IPv4Address)
    parser.add_argument("--intranet-subnet", type=IPv4Network)
    parser.add_argument("--intranet-port", type=int, default=19443)
    parser.add_argument("--intranet-hostname", help="DNS name in the HTTPS certificate, served only on the private listener.")
    parser.add_argument("--intranet-cert", type=Path)
    parser.add_argument("--intranet-key", type=Path)
    parser.add_argument("--intranet-tunnel-peer", type=IPv4Address,
                        help="Accept the standard HTTPS authority only from this Access-protected tunnel connector.")
    parser.add_argument("--intranet-password-file", type=Path)
    parser.add_argument("--pod-mobile-hostname", help="Public HTTPS name for the private Podman mobile socket.")
    parser.add_argument("--pod-mobile-access-team", help="Cloudflare Access team slug for the mobile socket.")
    parser.add_argument("--pod-mobile-access-audience", help="Cloudflare Access application audience for the mobile socket.")
    parser.add_argument("--pod-mobile-access-keys", type=Path, help="Trusted local Cloudflare JWKS snapshot for the mobile socket.")
    parser.add_argument("--cloudflare-desktop-owner", action="store_true",
                        help="Enable full owner web UI for an OWNER-ONLY Cloudflare Access policy.")
    parser.add_argument("--intranet-password-window", type=Path)
    parser.add_argument("--init-intranet-password", type=Path,
                        help="Interactively create a new Inbox password verifier file.")
    parser.add_argument("--nextcloud-login-url", help="HTTPS sign-in page for the personal Nextcloud account.")
    parser.add_argument("--local-nextcloud-port", type=int, help="Allow an approved local Nextcloud endpoint.")
    parser.add_argument("--local-paperless-port", type=int, help="Allow an approved local Paperless endpoint.")
    parser.add_argument("--paperless-login-url", help="Personal Paperless browser URL: HTTPS or literal IPv4 loopback HTTP.")
    parser.add_argument("--local-nextcloud-folder", action="append", help="Allow a folder shared with the service account.")
    try:
        options = parser.parse_args()
        if (options.downloads_dir is None) != (options.downloads_manifest_sha256 is None):
            raise ValueError()
        options.downloads = (Downloads(options.downloads_dir, options.downloads_manifest_sha256)
                             if options.downloads_dir is not None else None)
        if options.import_demo and not options.import_review:
            raise ValueError()
        if options.import_local_root is not None and (not options.import_review or options.pod_pilot):
            raise ValueError()
        if options.import_nextcloud_host is not None:
            if not options.import_review or options.pod_pilot:
                raise ValueError()
            options.import_nextcloud_host = validate_host(options.import_nextcloud_host)
        if options.intranet_password_window is not None:
            if len(sys.argv) != 3:
                raise ValueError()
            initialize_password_window(options.intranet_password_window)
            return 0
        if options.init_intranet_password is not None:
            if len(sys.argv) != 3 or not sys.stdin.isatty():
                raise ValueError()
            initialize_password(options.init_intranet_password)
            print("INBOX_PASSWORD_READY", flush=True)
            return 0
        if options.nextcloud_login_url is not None:
            target = options.nextcloud_login_url
            parsed = urlsplit(target)
            if (not options.nextcloud_link or not target.startswith("https://") or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None or parsed.fragment
                    or parsed.query or chr(92) in target or any(ord(char) <= 32 for char in target)):
                raise ValueError()
        if options.paperless_login_url is not None:
            if not options.paperless_link and options.local_paperless_port is None:
                raise ValueError()
            options.paperless_login_url = login_url(options.paperless_login_url, loopback_http=True)
        local_ports = [p for p in (options.local_nextcloud_port, options.local_paperless_port) if p is not None]
        if any(not 1 <= p <= 65535 for p in local_ports) or len(set(local_ports)) != len(local_ports):
            raise ValueError()
        if (local_ports and options.pod_pilot) or (options.local_nextcloud_folder and options.local_nextcloud_port is None):
            raise ValueError()
        intranet_params = (options.intranet_bind, options.intranet_subnet, options.intranet_cert, options.intranet_key)
        has_intranet = (options.intranet_hostname is not None or options.intranet_tunnel_peer is not None
                       or any(value is not None for value in intranet_params))
        options.intranet = options.mobile_tunnel = None
        options.cloudflare_access = None
        access_params = (options.pod_mobile_access_team, options.pod_mobile_access_audience, options.pod_mobile_access_keys)
        has_access = any(value is not None for value in access_params)
        if has_access and (options.pod_mobile_hostname is None or any(value is None for value in access_params)
                           or options.intranet_password_file is not None):
            raise ValueError()
        if options.pod_mobile_hostname is not None:
            if (not options.pod_pilot or not options.android_web_app or has_intranet
                    or (not has_access and options.intranet_password_file is None) or options.port == 0):
                raise ValueError()
            options.mobile_tunnel = MobileTunnel(options.pod_mobile_hostname)
            if has_access:
                options.cloudflare_access = CloudflareAccess(*access_params)
        elif has_intranet or options.intranet_password_file is not None:
            if (any(value is None for value in intranet_params) or options.intranet_password_file is None
                    or not options.android_web_app or local_ports or options.pod_pilot
                    or options.data_dir.resolve() == data_directory().resolve()):
                raise ValueError()
            options.intranet = Intranet(options.intranet_bind, options.intranet_port, options.intranet_subnet,
                                        hostname=options.intranet_hostname,
                                        tunnel_peer=options.intranet_tunnel_peer)
        if options.cloudflare_desktop_owner and options.cloudflare_access is None:
            raise ValueError()
        if options.android_web_app and options.pod_pilot and options.mobile_tunnel is None:
            raise ValueError()
        if options.paperless_auto and not options.paperless_link:
            raise ValueError()
        if options.deletion_link and not (options.pod_pilot and options.cloudflare_desktop_owner
                                          and options.nextcloud_link and options.paperless_link):
            raise ValueError()
        if (options.paperless_link or options.nextcloud_link) and not options.pod_pilot:
            raise ValueError()
        if not 0 <= options.port <= 65535 or not 0 <= options.upload_limit < 2**63:
            raise ValueError()
        if options.pod_pilot and (
            sys.platform != "linux" or not Path("/run/.containerenv").is_file()
            or not options.no_browser or not options.port or options.launch_file is None
            or options.parent_pipe
        ):
            raise ValueError()
        if run(options):
            return 0
    except KeyboardInterrupt:
        return 0
    except StoreBusy:
        print("INBOX_DATA_IN_USE", flush=True)
        return 1
    except Exception:
        pass
    print("INBOX_START_FAILED", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
