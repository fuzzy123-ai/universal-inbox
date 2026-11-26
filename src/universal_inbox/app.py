"""Loopback-only HTTP API and static web bundle."""

from base64 import b64encode
from contextlib import ExitStack, contextmanager
from pathlib import Path
import json
import re
import secrets
import sqlite3
from threading import BoundedSemaphore, Lock
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

from . import __version__
from .android import AndroidPairing, DEVICE_ROUTES, DeviceUnauthorized, add_android_routes, device_principal
from .downloads import download_path
from .deletion import Deletions, DeletionUnavailable
from .import_review import add_import_review_routes
from .intake import read_intake
from .connections import ACTIONS, NAMES, ConnectionProblem, check_service_access
from .intranet_auth import FORM_PATHS, LOGIN_PATH, LOGOUT_PATH, IntranetUnauthorized, login, login_page, logout
from .login_urls import login_url
from .paperless import MAX_DOCUMENT_BYTES, Paperless, SUFFIXES as PAPERLESS_SUFFIXES
from .provider_status import ProviderMonitor
from .processing import PLAIN_TEXT_SUFFIXES, PREVIEW_CHARS, TEXT_BYTES
from .store import ITEM_ID, OriginalUnavailable, STATUSES, StoreBusy, UploadTooLarge


WEB_ROOT = Path(__file__).with_name("web")
PRODUCT = "universal-inbox"
ROUTING_TEMPLATES = json.loads((Path(__file__).with_name("config") / "universal_inbox_routing_rules.json").read_text(encoding="utf-8"))
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
    "img-src 'self' blob:; media-src blob:; worker-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'none'; object-src 'none'"
)
INTRANET_PUBLIC_ASSETS = frozenset({
    "/app.css", "/android/style.css", "/intranet.mjs", "/inbox-worker.js", "/android/drafts.mjs", "/manifest.webmanifest",
    "/android/icon-192.png", "/android/icon-512.png",
    "/fonts/barlow-400.woff2",
    "/fonts/barlow-500.woff2",
    "/fonts/barlow-600.woff2",
    "/fonts/barlow-condensed-500.woff2",
    "/fonts/barlow-condensed-600.woff2",
    "/fonts/barlow-condensed-700.woff2",
    "/fonts/dm-mono-400.woff2",
    "/fonts/dm-mono-500.woff2",
})
MOBILE_PAGES = frozenset({
    "/", "/android/", "/android/share", LOGIN_PATH, LOGOUT_PATH,
    "/app.js", "/app-download.mjs", "/intranet.mjs", "/android/app.mjs", "/android/icon.svg", "/intake-fields.mjs",
    "/android/scanner.mjs", "/android/scan-pdf.mjs", "/android/crop.mjs", "/android/history.mjs",
    "/file-preview.mjs", "/vendor/pdfjs/pdf.min.mjs", "/vendor/pdfjs/pdf.worker.min.mjs",
}) | INTRANET_PUBLIC_ASSETS
SECURITY_HEADERS = (
    (b"cache-control", b"no-store"),
    (b"content-security-policy", CSP.encode("ascii")),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"cross-origin-resource-policy", b"same-origin"),
)
ASSET_TYPES = {
    ".js": "text/javascript",
    ".webmanifest": "application/manifest+json",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".ico": "image/x-icon",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".pfb": "application/octet-stream",
    ".bcmap": "application/octet-stream",
}
MESSAGES = {
    "invalid_host": "The request did not target the local Inbox endpoint.",
    "invalid_origin": "The request came from a different origin.",
    "unauthorized": "An Inbox session is required.",
    "login_required": "Sign in to the Inbox again.",
    "invalid_request": "The request parameters are invalid.",
    "upload_too_large": "The file exceeds the upload limit.",
    "upload_interrupted": "The file transfer was interrupted.",
    "not_found": "The requested resource was not found.",
    "method_not_allowed": "This method is unavailable for the requested resource.",
    "original_unavailable": "The stored original is unavailable.",
    "ui_unavailable": "The local Inbox web bundle is unavailable.",
    "storage_unavailable": "Inbox storage is temporarily unavailable.",
    "deletion_unavailable": "This item cannot be scheduled or restored in its current state.",
    "paperless_unconfigured": "Paperless is not connected.",
    "paperless_ineligible": "This file is outside the Paperless import limits.",
    "archive_preview_unavailable": "No verified PDF archive preview is available.",
    "internal_error": "The request could not be completed.",
    "share_worker_required": "Open the installed Android web app and share again.",
    "pairing_invalid": "The pairing code is invalid, expired or already used.",
    "upload_busy": "The Android upload limit is currently busy.",
    "invalid_settings": "Check the connection settings.",
    "connection_unavailable": "This connection cannot be configured in this Inbox.",
    "target_locked": "Existing jobs are bound to the saved destination.",
    "access_denied": "The service refused access.",
    "target_missing": "The service or destination was not found.",
    "unavailable": "The service could not be reached.",
    "service_response": "The service returned an unexpected response.",
    "content_mismatch": "The test copy did not match the original.",
    "import_conflict": "The import review changed or is unavailable. Reload the catalog.",
    "import_request_too_large": "The import metadata exceeds the request limit.",
    "import_take_unavailable": "This source item cannot be selected as a binary file.",
    "import_nextcloud_access_denied": "Nextcloud did not grant access to the account or folder.",
    "import_nextcloud_unavailable": "Nextcloud did not complete the read request.",
    "import_nextcloud_incomplete": "Nextcloud did not provide a complete, verifiable response.",
    "import_nextcloud_disconnected": "Connect Nextcloud to continue this review.",
    "import_nextcloud_busy": "A Nextcloud request is already in progress.",
    "import_nextcloud_limit": "The folder exceeds the local import catalog capacity.",
    "import_filesystem_access_denied": "Access to the source folder or file was denied.",
    "import_filesystem_incomplete": "The source could not be read completely.",
    "import_filesystem_unavailable": "The source folder or file is unavailable.",
    "import_filesystem_busy": "A local source request is already in progress.",
    "import_filesystem_limit": "The folder exceeds the local import catalog capacity.",
}


def error(code, status):
    return JSONResponse({"error": {"code": code, "message": MESSAGES[code]}}, status_code=status)


DESKTOP_ASSETS = frozenset({"/desktop/", "/surface.mjs", "/inbox-mark.svg", "/import-review.css",
                            "/import-review.mjs", "/nextcloud-source.mjs", "/filesystem-source.mjs", "/local-folder.mjs",
                            "/office-preview.mjs", "/model-preview.mjs", "/desktop-file-actions.mjs"}) | frozenset(
    f"/file-icons/{name}.svg" for name in (
        "blank", "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "csv", "odt", "ods",
        "jpg", "jpeg", "png", "gif", "webp", "svg", "bmp", "tif", "tiff", "zip", "7z", "rar", "tar", "gz",
        "mp3", "wav", "ogg", "flac", "mp4", "mov", "avi", "mkv", "eml", "msg", "stl", "step", "dxf", "dwg",
        "psd", "json", "xml", "html", "css", "js", "py", "exe",
    )
)


def desktop_api_allowed(path, method):
    if method in {"GET", "HEAD"}:
        return path in {"/api/health", "/api/capabilities", "/api/items", "/api/provider-status",
                        "/api/connections", "/api/intake/paperless-tags", "/api/import/sources",
                        "/api/import/catalog", "/api/import/preview", "/api/deletions"} or bool(re.fullmatch(
            r"/api/items/[0-9a-f]{32}(?:/(?:preview|download|receipt|deletion|nextcloud(?:/verify)?|paperless(?:/summary|/preview)?))?", path
        )) or bool(re.fullmatch(r"/api/connections/(?:nextcloud|paperless)/reachability", path))
    return method == "POST" and (path in {"/api/items", "/api/import/folders", "/api/import/decisions"} or bool(re.fullmatch(
        r"/api/items/[0-9a-f]{32}/(?:analyse|paperless|deletion(?:/restore)?)", path
    )) or bool(re.fullmatch(r"/api/connections/(?:nextcloud|paperless)/test", path)))


class LocalBoundary:
    def __init__(self, app, port, token, *, android=False, intranet=None, intranet_auth=None, mobile_tunnel=None,
                 cloudflare_access=None, downloads=None, cloudflare_desktop_owner=False):
        self.cloudflare_desktop_owner = cloudflare_desktop_owner
        self.app = app
        self.android = android
        self.intranet = intranet
        self.intranet_auth = intranet_auth
        self.mobile_tunnel = mobile_tunnel
        self.cloudflare_access = cloudflare_access
        self.downloads = downloads
        self.host = f"127.0.0.1:{port}".encode("ascii")
        self.origin = b"http://" + self.host
        self.authorization = b"Bearer " + token.encode("ascii")

    async def __call__(self, scope, receive, send):
        await self.serve(scope, receive, send)

    async def mobile_socket(self, scope, receive, send):
        await self.serve(scope, receive, send, mobile_socket=True)

    async def serve(self, scope, receive, send, *, mobile_socket=False):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = scope["headers"]
        hosts = [value for key, value in headers if key == b"host"]
        origins = [value for key, value in headers if key == b"origin"]
        auth = [value for key, value in headers if key == b"authorization"]
        path = scope["path"]
        method = scope["method"]
        download_namespace = path == "/downloads" or path.startswith("/downloads/")
        download_allowed = (self.downloads is not None and download_path(path) and method in {"GET", "HEAD"}
                            and not scope.get("query_string")
                            and scope.get("raw_path", path.encode("utf-8")) == path.encode("ascii"))
        ingress = self.mobile_tunnel if mobile_socket else self.intranet
        intranet_origin = ingress.request_origin(scope, hosts) if ingress is not None else None
        lan = intranet_origin is not None
        access = self.cloudflare_access if lan and mobile_socket else None
        scope = {**scope, "inbox_intranet": lan, "inbox_intranet_origin": intranet_origin,
                 "inbox_access_verified": False, "inbox_access_principal": None}
        expected_origin = intranet_origin.encode("ascii") if lan else self.origin
        owner_web = bool(access is not None and self.cloudflare_desktop_owner)
        owner_api = owner_web and desktop_api_allowed(path, method)
        started = False

        async def protected_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                policy_headers = SECURITY_HEADERS
                if self.android and (path == "/android/" or (lan and path == "/")):
                    policy_headers = tuple((k, v if k != b"content-security-policy" else v + b"; manifest-src 'self'")
                                           for k, v in SECURITY_HEADERS)
                if lan and path in FORM_PATHS:
                    policy_headers = tuple(
                        (key, value.replace(b"form-action 'none'", b"form-action 'self'")
                         if key == b"content-security-policy" else b"same-origin"
                         if key == b"referrer-policy" else value)
                        for key, value in policy_headers
                    )
                headers_without_overrides = [
                    (name, value) for name, value in message.get("headers", [])
                    if name not in dict(policy_headers)
                ]
                message["headers"] = [*headers_without_overrides, *policy_headers]
            await send(message)

        if mobile_socket and not lan:
            response = error("invalid_host", 403)
        elif not lan and (hosts != [self.host] or scope.get("scheme") != "http"):
            response = error("invalid_host", 403)
        elif mobile_socket and not download_allowed and not (owner_web and (path in DESKTOP_ASSETS or owner_api)) and path not in MOBILE_PAGES and path not in DEVICE_ROUTES and not (
            path.startswith(("/vendor/pdfjs/cmaps/", "/vendor/pdfjs/standard_fonts/"))
        ):
            response = error("not_found", 404)
        elif owner_web and (scope.get("raw_path", path.encode("utf-8")) != path.encode("utf-8")
                            or (method not in {"GET", "HEAD"} and
                                (origins != [expected_origin] or
                                 [value for key, value in headers if key == b"sec-fetch-site"] != [b"same-origin"]))):
            response = error("invalid_origin", 403)
        elif origins and origins != [expected_origin] and not (
            lan and path == LOGOUT_PATH and method == "POST"
            and origins == [b"null"]
            and [value for name, value in headers if name == b"sec-fetch-site"] == [b"same-origin"]
        ):
            response = error("invalid_origin", 403)
        elif lan and (path == "/api" or path.startswith("/api/")) and path not in DEVICE_ROUTES and not owner_api:
            # The owner bearer is never accepted on the LAN listener, even if supplied explicitly.
            response = error("not_found", 404)
        elif access is not None:
            if path in {LOGIN_PATH, LOGOUT_PATH}:
                response = error("not_found", 404)
            elif path in INTRANET_PUBLIC_ASSETS:
                response = None
            elif (principal := access.principal(headers)) is not None:
                scope["inbox_access_verified"] = True
                scope["inbox_access_principal"] = principal
                scope["inbox_remote_owner"] = owner_web
                response = None
            else:
                response = error("login_required" if path in DEVICE_ROUTES else "unauthorized", 401)
        elif lan and path in {LOGIN_PATH, LOGOUT_PATH} and method == "POST":
            if path == LOGOUT_PATH and not origins:
                response = error("invalid_origin", 403)
            elif path == LOGIN_PATH and origins != [expected_origin]:
                response = error("invalid_origin", 403)
            elif path == LOGIN_PATH:
                response = await login(scope, receive, self.intranet_auth)
            else:
                response = await run_in_threadpool(logout, scope, self.intranet_auth)
        elif lan and not await run_in_threadpool(self.intranet_auth.valid, headers):
            if path in {"/", "/android/"} and method in {"GET", "HEAD"}:
                response = login_page(path)
            elif path.startswith("/api/") or method != "GET":
                response = error("login_required" if path in DEVICE_ROUTES else "unauthorized", 401)
            elif path not in INTRANET_PUBLIC_ASSETS:
                response = error("unauthorized", 401)
            else:
                response = None
        elif (
            (path == "/api" or path.startswith("/api/")) and path != "/api/health"
            and not (self.android and path in DEVICE_ROUTES)
            and (len(auth) != 1 or not secrets.compare_digest(auth[0], self.authorization))
        ):
            response = error("unauthorized", 401)
        else:
            response = None

        download = None
        try:
            if response is None and download_namespace:
                if download_allowed:
                    download = await run_in_threadpool(self.downloads.open, path)
                response = _download_response(download, method)
            target = self.app if response is None else response
            await target(scope, receive, protected_send)
        except Exception:
            # An interrupted response cannot be replaced. The server's own
            # diagnostics also suppress exception text and request data.
            if not started:
                await error("internal_error", 500)(scope, receive, protected_send)
        finally:
            if download is not None:
                download.pins.close()


def _download_response(download, method):
    if download is None:
        return error("not_found", 404)
    headers = {"Content-Length": str(download.size)}
    media_type = "application/json"
    if download.name is not None:
        headers["Content-Disposition"] = f'attachment; filename="{download.name}"'
        media_type = {".json": "application/json", ".zip": "application/zip", "": "text/plain"}.get(
            Path(download.name).suffix, "application/octet-stream")
    if method == "HEAD" or download.data is not None:
        return Response(download.data if method == "GET" else b"", headers=headers, media_type=media_type)
    return StreamingResponse(download.chunks(), headers=headers, media_type=media_type)


def _number(value, minimum, maximum):
    if not value.isascii() or not value.isdecimal() or len(value) > 19:
        raise ValueError()
    result = int(value)
    if not minimum <= result <= maximum:
        raise ValueError()
    return result


def _disposition(name):
    safe = re.sub(r'[<>:"/\\|?*]', "_", name).rstrip(" .") or "download"
    if re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])", safe.split(".")[0].rstrip(), re.I):
        safe = "_" + safe
    encoded = quote(safe, safe="")
    return f'attachment; filename="download"; filename*=UTF-8\'\'{encoded}'


def create_app(store, port, token, *, web_root=WEB_ROOT, paperless=None, nextcloud=None, paperless_auto=False,
               connections=None, android_web_app=False, intranet=None, intranet_auth=None, mobile_tunnel=None,
               nextcloud_login_url=None, paperless_login_url=None, cleanup=None, cloudflare_access=None, import_review=None, downloads=None,
               cloudflare_desktop_owner=False, deletion_adapters=None, deletion_clock=None):
    if cloudflare_desktop_owner and (cloudflare_access is None or mobile_tunnel is None):
        raise ValueError("Desktop owner web requires an owner-only Cloudflare Access tunnel")
    if intranet is not None and mobile_tunnel is not None:
        raise ValueError("Use one protected mobile ingress")
    mobile_ingress = intranet is not None or mobile_tunnel is not None
    if cloudflare_access is not None and (mobile_tunnel is None or intranet_auth is not None):
        raise ValueError("Cloudflare Access requires a dedicated mobile tunnel and its own authentication")
    if mobile_ingress != (intranet_auth is not None or cloudflare_access is not None) or (mobile_ingress and not android_web_app):
        raise ValueError("The Android ingress requires authentication")
    if connections is not None and (paperless is not None or nextcloud is not None or paperless_auto):
        raise ValueError("Connector management modes cannot be mixed")
    if paperless_login_url is not None:
        if paperless is None and "paperless" not in getattr(connections, "ports", {}):
            raise ValueError("Paperless login requires a configured connector")
        paperless_login_url = login_url(paperless_login_url, loopback_http=True)
    connection_probes = {name: Lock() for name in NAMES}

    def paperless_browser_url(service=None, port=None):
        if paperless_login_url is not None:
            return paperless_login_url
        candidate = str(service.client.base_url) if service is not None and hasattr(service, "client") else (
            f"http://127.0.0.1:{port}/" if type(port) is int else None)
        if candidate is None:
            return None
        try:
            return login_url(candidate, loopback_http=True)
        except ValueError:
            return None

    @contextmanager
    def connector(name, *, wait=True):
        if connections is None:
            yield paperless if name == "paperless" else nextcloud
        else:
            with connections.use(name, wait=wait) as service:
                yield service

    def connection_view(name):
        if connections is not None:
            result = connections.view(name, include_identity=True)
            if name == "paperless" and result.get("state") in {"active", "paused", "unconfigured", "disconnected"}:
                target = paperless_browser_url(port=result.get("port"))
                if target is not None:
                    result["login_url"] = target
            return result
        managed = paperless if name == "paperless" else nextcloud
        if managed is not None:
            result = {"state": "server_managed"}
            result["username"] = managed.identity() if name == "paperless" else getattr(managed, "username", None)
            if name == "paperless":
                result["mode"] = "automatic" if paperless_auto else "manual"
                target = paperless_browser_url(service=managed)
                if target is not None:
                    result["login_url"] = target
            else:
                result["folder"] = managed.folder
                if nextcloud_login_url:
                    result["login_url"] = nextcloud_login_url
            return result
        return {"state": "unavailable"}

    def receive(staged, name, path, intake):
        if connections is not None:
            return connections.receive(staged, name, path, intake=intake)
        return store.receive(staged, name, path, intake=intake, queue_nextcloud=nextcloud is not None,
                             paperless_eligibility=paperless.eligible if paperless is not None and paperless_auto else None)

    def projected_receipts(items):
        receipts = store.processing_receipts([item["id"] for item in items])
        nextcloud_configured = nextcloud is not None if connections is None else bool(connections.mode("nextcloud"))
        paperless_configured = paperless is not None if connections is None else bool(connections.mode("paperless"))
        for item in items:
            receipt = receipts.get(item["id"])
            if not receipt:
                continue
            if nextcloud_configured and not receipt["nextcloud"]:
                receipt["nextcloud"] = {"state": "not_scheduled", "at": None}
            if paperless_configured and not receipt["paperless"] and Paperless.eligible(item) and \
                    "type_mismatch" not in item.get("reason_codes", ()):
                receipt["paperless"] = {"state": "not_scheduled", "at": None}
        return receipts

    web_root = web_root.resolve()
    mobile_origin = (mobile_tunnel or intranet).origin if mobile_ingress else "local"
    if intranet_auth is not None:
        intranet_auth.persist_sessions(store, mobile_origin)
    android = AndroidPairing(store, mobile_origin) if android_web_app else None
    archive_preview_slot = BoundedSemaphore(1)
    paperless_summary_slot = BoundedSemaphore(1)
    deletion_options = {} if deletion_clock is None else {"clock": deletion_clock}
    deletions = Deletions(store, adapters=deletion_adapters, **deletion_options)

    class ArchivePreviewResponse(Response):
        async def __call__(self, scope, receive, send):
            try:
                await super().__call__(scope, receive, send)
            finally:
                archive_preview_slot.release()

    async def http_error(_request, exc):
        code = "method_not_allowed" if exc.status_code == 405 else "not_found"
        return error(code, exc.status_code)

    async def storage_error(_request, _exc):
        return error("storage_unavailable", 503)

    async def original_error(_request, _exc):
        return error("original_unavailable", 503)

    async def unexpected_error(_request, _exc):
        return error("internal_error", 500)

    api = FastAPI(
        docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False,
        exception_handlers={
            HTTPException: http_error,
            OSError: storage_error,
            sqlite3.Error: storage_error,
            OriginalUnavailable: original_error,
            StoreBusy: storage_error,
            Exception: unexpected_error,
        },
    )
    if import_review is not None:
        add_import_review_routes(api, import_review, f"http://127.0.0.1:{port}", error)

    @api.get("/api/health")
    def health():
        return {
            "product": PRODUCT,
            "version": __version__,
            "readiness": "ready" if (web_root / "index.html").is_file() else "api_only",
        }

    @api.get("/api/capabilities")
    def capabilities(request: Request):
        nc_on = connections.mode("nextcloud") is not None if connections is not None else nextcloud is not None
        pl_mode = (connections.mode("paperless") if connections is not None else
                   ("automatic" if paperless_auto else "manual") if paperless is not None else None)
        return {
            "operations": ["upload", "list", "search", "download", "preview", "analyse"],
            "upload_limit_bytes": store.upload_limit,
            "import_review": {"enabled": import_review is not None, "demo": bool(import_review and import_review.demo)},
            **({"android_web_app": True} if android and not request.scope.get("inbox_remote_owner") else {}),
            "remote_owner": bool(request.scope.get("inbox_remote_owner")),
            "paperless_policy": {
                "mode": pl_mode or "manual",
                "suffixes": sorted(PAPERLESS_SUFFIXES),
                "limit_bytes": MAX_DOCUMENT_BYTES,
            },
            "routing_templates": {
                "active": False,
                "routes": ROUTING_TEMPLATES["routes"],
                "review_triggers": ROUTING_TEMPLATES["review_triggers"],
                "confidence": ROUTING_TEMPLATES["defaults"]["min_auto_route_confidence"],
            },
            "analysis": {
                "mode": "bounded_plain_text",
                "suffixes": sorted(PLAIN_TEXT_SUFFIXES),
                "input_limit_bytes": TEXT_BYTES,
                "preview_limit_chars": PREVIEW_CHARS,
                "documents": "metadata_only",
                "ocr": "disabled",
            },
            "connectors": {
                "paperless": "configured" if pl_mode else "unconfigured",
                "nextcloud": "configured" if nc_on else "unconfigured",
                "telegram": "unconfigured",
            },
        }

    @api.get("/api/connections")
    def connection_settings(request: Request):
        result = {name: connection_view(name) for name in NAMES}
        if request.query_params.get("activity") == "1":
            for name, config in result.items():
                if config["state"] in ("active", "server_managed"):
                    config["activity"] = store.connection_activity(name)
        return {"connections": result}

    @api.get("/api/connections/{name}/reachability")
    def connection_reachability(name: str):
        if name not in connection_probes:
            return error("not_found", 404)
        guard = connection_probes[name]
        if not guard.acquire(blocking=False):
            return {"status": "busy"}
        try:
            with connector(name, wait=False) as service:
                if service is None:
                    return {"status": "inactive"}
                check_service_access(name, service, bounded=True)
                return {"status": "ok"}
        except TimeoutError:
            return {"status": "busy"}
        except ConnectionProblem as exc:
            return {"status": exc.code}
        finally:
            guard.release()

    @api.post("/api/connections/{name}/{action}")
    async def change_connection(request: Request, name: str, action: str):
        managed = (paperless if name == "paperless" else nextcloud) if name in NAMES else None
        managed_test = connections is None and managed is not None and action == "test"
        if not managed_test and (connections is None or name not in connections.ports or action not in ACTIONS):
            return error("connection_unavailable", 403)
        if (request.query_params or request.headers.getlist("content-type") != ["application/json"]
                or request.headers.get("origin") != (request.scope["inbox_intranet_origin"] if request.scope.get("inbox_remote_owner") else f"http://127.0.0.1:{port}")):
            return error("invalid_settings", 400)
        body = bytearray()
        try:
            async for chunk in request.stream():
                if len(body) + len(chunk) > 4096:
                    return error("invalid_settings", 413)
                body.extend(chunk)
            def unique_fields(pairs):
                values = dict(pairs)
                if len(values) != len(pairs):
                    raise ValueError()
                return values

            values = json.loads(body.decode("utf-8"), object_pairs_hook=unique_fields)
            if not isinstance(values, dict):
                return error("invalid_settings", 400)
        except (ValueError, RecursionError, ClientDisconnect):
            return error("invalid_settings", 400)
        try:
            if request.scope.get("inbox_remote_owner") and values:
                return error("invalid_settings", 400)
            if managed_test:
                if values:
                    return error("invalid_settings", 400)
                await run_in_threadpool(check_service_access, name, managed)
                return {"verified": True}
            return await run_in_threadpool(connections.apply, name, action, values)
        except ConnectionProblem as exc:
            code = exc.code
            status = {
                "invalid_settings": 400, "connection_unavailable": 403, "target_locked": 409,
                "storage_unavailable": 503, "unavailable": 503,
            }.get(code, 422)
            return error(code, status)

    @api.get("/api/items")
    def items(request: Request):
        params = request.query_params
        query = params.get("q", "").strip()
        status = params.get("status")
        try:
            limit = _number(params.get("limit", "100"), 1, 100)
            offset = _number(params.get("offset", "0"), 0, 2**63 - 1)
            if len(query) > 255 or (status and status not in STATUSES):
                raise ValueError()
        except ValueError:
            return error("invalid_request", 400)
        result, total = store.list(query, status, limit, offset)
        if result and params.get("receipt") == "1":
            receipts = projected_receipts(result)
            statuses = store.provider_statuses([item["id"] for item in result])
            for item in result:
                item["receipt"] = receipts.get(item["id"])
                item["provider_status"] = statuses.get(item["id"])
        return {"items": result, "total": total}

    @api.get("/api/provider-status")
    def provider_status(request: Request):
        raw = request.query_params.get("ids", "")
        if not raw or len(raw) > 3299:
            return error("invalid_request", 400)
        ids = list(dict.fromkeys(raw.split(",")))
        if len(ids) > 100 or any(not ITEM_ID.fullmatch(item_id) for item_id in ids):
            return error("invalid_request", 400)
        return {"receipts": store.processing_receipts(ids), "statuses": store.provider_statuses(ids)}

    async def receive_upload(request, *, device_auth=None, size_limit=None):
        limit = store.upload_limit if size_limit is None else size_limit
        access_verified = request.scope["inbox_access_verified"]
        mobile_upload = device_auth is not None or access_verified
        try:
            intake = read_intake(request.headers.getlist("x-inbox-intake"))
        except ValueError:
            return error("invalid_request", 400)
        names = request.query_params.getlist("filename")
        paths = request.query_params.getlist("relative_path")
        if len(names) != 1 or not names[0] or len(names[0]) > 1024 or len(paths) > 1:
            return error("invalid_request", 400)
        if mobile_upload and (paths or set(request.query_params) != {"filename"}):
            return error("invalid_request", 400)
        if paths and len(paths[0]) > 4096:
            return error("invalid_request", 400)
        lengths = request.headers.getlist("content-length")
        if lengths:
            try:
                if len(lengths) != 1:
                    raise ValueError()
                declared = _number(lengths[0], 0, 2**63 - 1)
            except ValueError:
                return error("invalid_request", 400)
            if declared > limit:
                return error("upload_too_large", 413)
        else:
            declared = None

        staged = await run_in_threadpool(store.new_upload)
        try:
            async for chunk in request.stream():
                if chunk:
                    if staged.size + len(chunk) > limit:
                        return error("upload_too_large", 413)
                    await run_in_threadpool(staged.append, chunk)
            if declared is not None and staged.size != declared:
                return error("upload_interrupted", 400)
            if mobile_upload:
                def publish_android():
                    headers = request.scope["headers"]
                    principal = request.scope["inbox_access_principal"]
                    with ExitStack() as guards:
                        if access_verified:
                            if principal != cloudflare_access.principal(headers):
                                raise DeviceUnauthorized()
                        else:
                            # Take the LAN password lock before the pairing lock.
                            # Both guards cover the item and its optional receipt.
                            if request.scope["inbox_intranet"]:
                                guards.enter_context(intranet_auth.publish(headers))
                            device, credential = device_auth
                            guards.enter_context(device.publish(credential))
                            principal = device_principal(credential)
                        item, duplicate = receive(staged, names[0], None, intake)
                        receipt = ({"item": item, "duplicate": duplicate} if request.scope.get("inbox_remote_owner")
                                   else {"saved": True, "duplicate": duplicate})
                        if intake and item.get("intake") != intake:
                            receipt["intake_saved"] = False
                        elif request.headers.getlist("x-inbox-history") == ["1"]:
                            receipt["history_receipt"] = store.issue_android_receipt(item["id"], principal)
                        return receipt

                return await run_in_threadpool(publish_android)
            item, duplicate = await run_in_threadpool(receive, staged, names[0], paths[0] if paths else None, intake)
            response = {"item": item, "duplicate": duplicate}
            if intake and item.get("intake") != intake:
                response["intake_saved"] = False
            return response
        except IntranetUnauthorized:
            return error("login_required", 401)
        except DeviceUnauthorized:
            return error("login_required" if access_verified else "unauthorized", 401)
        except UploadTooLarge:
            return error("upload_too_large", 413)
        except ClientDisconnect:
            return error("upload_interrupted", 400)
        finally:
            await run_in_threadpool(staged.close)

    @api.post("/api/items")
    async def upload(request: Request):
        return await receive_upload(request)

    @api.get("/api/intake/paperless-tags")
    def available_paperless_tags():
        if not paperless_summary_slot.acquire(blocking=False):
            return {"state": "busy", "tags": []}
        try:
            with connector("paperless") as service:
                return service.tag_catalog() if service is not None else {"state": "unconfigured", "tags": []}
        finally:
            paperless_summary_slot.release()

    if android is not None:
        add_android_routes(api, android, port, web_root, store, receive_upload, error,
                           available_paperless_tags, access_managed=cloudflare_access is not None,
                           desktop_owner=cloudflare_desktop_owner)

    @api.get("/api/items/{item_id}")
    def item(item_id: str):
        found = store.get(item_id)
        return {"item": found} if found is not None else error("not_found", 404)

    @api.get("/api/items/{item_id}/preview")
    def preview(item_id: str):
        found = store.preview(item_id)
        return found if found is not None else error("not_found", 404)

    @api.get("/api/items/{item_id}/deletion")
    def deletion_readiness(item_id: str):
        found = deletions.capability(item_id)
        return found if found is not None else error("not_found", 404)

    @api.get("/api/deletions")
    def deletion_queue(request: Request):
        pairs = list(request.query_params.multi_items())
        if len({key for key, _ in pairs}) != len(pairs) or any(key not in {"limit", "offset"} for key, _ in pairs):
            return error("invalid_request", 400)
        try:
            limit = _number(request.query_params.get("limit", "100"), 1, 100)
            offset = _number(request.query_params.get("offset", "0"), 0, 2**31 - 1)
            return deletions.list(limit, offset)
        except ValueError:
            return error("invalid_request", 400)

    async def deletion_command(request, item_id, *, restore=False):
        if request.scope.get("query_string") or request.headers.getlist("content-type") != ["application/json"]:
            return error("invalid_request", 400)
        body = bytearray()
        try:
            async for part in request.stream():
                if len(body) + len(part) > 4096:
                    return error("invalid_request", 400)
                body.extend(part)
        except ClientDisconnect:
            return error("upload_interrupted", 400)
        def unique_object(pairs):
            if len(dict(pairs)) != len(pairs):
                raise ValueError()
            return dict(pairs)
        try:
            value = json.loads(body, object_pairs_hook=unique_object)
            if not isinstance(value, dict) or (bool(value) if restore else set(value) != {"confirm"} or value["confirm"] is not True):
                return error("invalid_request", 400)
            operation = deletions.restore if restore else deletions.schedule
            return await run_in_threadpool(operation, item_id)
        except (ValueError, TypeError, UnicodeError, RecursionError):
            return error("invalid_request", 400)
        except DeletionUnavailable:
            return error("deletion_unavailable", 409)

    @api.post("/api/items/{item_id}/deletion")
    async def schedule_deletion(request: Request, item_id: str):
        return await deletion_command(request, item_id)

    @api.post("/api/items/{item_id}/deletion/restore")
    async def restore_deletion(request: Request, item_id: str):
        return await deletion_command(request, item_id, restore=True)

    @api.get("/api/items/{item_id}/download")
    def download(item_id: str):
        found = store.get(item_id)
        if found is None:
            return error("not_found", 404)
        path, info = store.original(item_id, found["size_bytes"])
        return FileResponse(
            path, stat_result=info, media_type="application/octet-stream",
            headers={"content-disposition": _disposition(found["filename"])},
        )

    @api.post("/api/items/{item_id}/analyse")
    def analyse(item_id: str):
        found = store.analyse(item_id)
        return {"item": found} if found is not None else error("not_found", 404)

    @api.get("/api/items/{item_id}/nextcloud")
    def nextcloud_status(item_id: str):
        if store.get(item_id) is None:
            return error("not_found", 404)
        return {"transfer": store.nextcloud_status(item_id)}

    @api.get("/api/items/{item_id}/nextcloud/verify")
    def verify_nextcloud(item_id: str):
        item = store.get(item_id)
        if item is None:
            return error("not_found", 404)
        transfer = store.nextcloud_status(item_id)
        with connector("nextcloud") as service:
            verified = bool(service is not None and transfer and transfer["state"] == "verified"
                            and service.verify_existing(item))
        return {"verified": verified}

    @api.get("/api/items/{item_id}/paperless")
    def paperless_status(item_id: str):
        if connections is not None and store.paperless_scheduled(item_id):
            item = store.get(item_id)
            if item is None:
                return error("not_found", 404)
            # Scheduled status is a ledger read, even if the worker is busy with its upstream call.
            return {"available": connections.mode("paperless") is not None and Paperless.eligible(item),
                    "job": store.paperless_job(item_id), "automatic": True}
        with connector("paperless") as service:
            if service is None and connections is None:
                return error("paperless_unconfigured", 503)
            item = store.get(item_id)
            if item is None:
                return error("not_found", 404)
            auto_mode = connections.mode("paperless") == "automatic" if connections is not None else paperless_auto
            automatic = (auto_mode or connections is not None) and store.paperless_scheduled(item_id)
            job = store.paperless_job(item_id) if service is None or automatic else service.status(store, item)
            result = {"available": service is not None and service.eligible(item), "job": job}
            if auto_mode or connections is not None:
                result["automatic"] = automatic
            return result

    @api.get("/api/items/{item_id}/receipt")
    def processing_receipt(item_id: str):
        item = store.get(item_id)
        receipt = projected_receipts([item]).get(item_id) if item else None
        if receipt is None:
            return error("not_found", 404)
        return {"receipt": receipt, "provider_status": store.provider_statuses([item_id]).get(item_id)}

    @api.get("/api/items/{item_id}/paperless/summary")
    def paperless_summary(item_id: str):
        if store.get(item_id) is None:
            return error("not_found", 404)
        job = store.paperless_job(item_id)
        if not job or job["state"] != "archived":
            return {"summary": None}
        if not paperless_summary_slot.acquire(blocking=False):
            return {"summary": None}
        try:
            with connector("paperless") as service:
                return {"summary": service.document_summary(job["document_id"]) if service is not None else None}
        finally:
            paperless_summary_slot.release()

    @api.get("/api/items/{item_id}/paperless/preview")
    def paperless_preview(item_id: str):
        with connector("paperless") as service:
            if service is None:
                return error("paperless_unconfigured", 503)
            item = store.get(item_id)
            if item is None:
                return error("not_found", 404)
            job = store.paperless_job(item_id)
            if not job or job["state"] != "archived":
                return error("archive_preview_unavailable", 404)
            if not archive_preview_slot.acquire(blocking=False):
                return error("archive_preview_unavailable", 503)
            transfer_slot = False
            try:
                pdf = service.archive_pdf(job["document_id"], item["size_bytes"], item["sha256"])
                if pdf is None:
                    return error("archive_preview_unavailable", 404)
                response = ArchivePreviewResponse(pdf, media_type="application/octet-stream",
                                                  headers={"content-disposition": 'attachment; filename="archive.pdf"'})
                transfer_slot = True
                return response
            finally:
                if not transfer_slot:
                    archive_preview_slot.release()

    @api.post("/api/items/{item_id}/paperless")
    def paperless_submit(item_id: str):
        with connector("paperless") as service:
            if service is None:
                return error("paperless_unconfigured", 503)
            item = store.get(item_id)
            if item is None:
                return error("not_found", 404)
            if not service.eligible(item):
                return error("paperless_ineligible", 422)
            if connections is not None and store.paperless_scheduled(item_id):
                return {"available": True, "job": store.paperless_job(item_id), "automatic": True}
            return {"available": True, "job": service.submit(store, item)}

    @api.get("/")
    def index(request: Request):
        if request.scope.get("inbox_remote_owner"):
            return FileResponse(web_root / "surface.html", media_type="text/html")
        if request.scope.get("inbox_intranet"):
            return RedirectResponse("/android/", status_code=303)
        path = web_root / "index.html"
        if not path.is_file():
            return error("ui_unavailable", 503)
        return FileResponse(path, media_type="text/html")

    @api.get("/desktop/")
    def desktop(request: Request):
        if not request.scope.get("inbox_remote_owner"):
            return error("not_found", 404)
        body = (web_root / "index.html").read_text(encoding="utf-8").replace('="./', '="/')
        body = body.replace("<body>", '<body data-remote-owner>')
        body = body.replace('<nav class="header-navigation"', '<a class="button outline" href="/android/">Mobile Ansicht</a><nav class="header-navigation"', 1)
        return Response(body, media_type="text/html")

    @api.get("/manifest.webmanifest")
    def intranet_manifest(request: Request):
        if not request.scope.get("inbox_intranet"):
            return error("not_found", 404)
        manifest = json.loads((web_root / "android" / "manifest.webmanifest").read_bytes())
        manifest.update(id="/", start_url="/", scope="/")
        if mobile_tunnel is not None or request.scope["inbox_intranet_origin"] != intranet.origin:
            # Android's WebAPK installer refetches icons without Access cookies.
            for icon in manifest["icons"]:
                png = (web_root / icon["src"].lstrip("/")).read_bytes()
                icon["src"] = "data:image/png;base64," + b64encode(png).decode("ascii")
        return JSONResponse(manifest, media_type="application/manifest+json")

    @api.get("/inbox-worker.js")
    def intranet_worker(request: Request):
        if not request.scope.get("inbox_intranet"):
            return error("not_found", 404)
        # Classic worker requests retain the same-origin Access cookie.
        # Inline the shared draft helpers so installation makes no module requests.
        scripts = web_root / "android"
        drafts = (scripts / "drafts.mjs").read_text(encoding="utf-8")
        drafts = re.sub(r"(?m)^export (?=(?:async )?function |const )", "", drafts)
        worker = (scripts / "worker.js").read_text(encoding="utf-8")
        _, _, handler = worker.partition("\n")
        return Response(f"'use strict';\n{drafts}\n{handler}", media_type="text/javascript")

    @api.get("/{asset_path:path}")
    def asset(asset_path: str):
        pieces = asset_path.split("/")
        if (pieces[0] == "api" or (pieces[0] == "android" and android is None)) or any(not piece or piece.startswith(".") or "\\" in piece for piece in pieces):
            return error("not_found", 404)
        path = web_root.joinpath(*pieces).resolve()
        media_type = ASSET_TYPES.get(path.suffix.lower())
        if not media_type or not path.is_relative_to(web_root) or not path.is_file():
            return error("not_found", 404)
        return FileResponse(path, media_type=media_type)

    providers = [name for name, service in (("nextcloud", nextcloud), ("paperless", paperless))
                 if service is not None or connections is not None]
    if cleanup is not None and providers:
        cleanup.callback(ProviderMonitor(store, lambda name: connector(name, wait=False)).start(providers))
    if cleanup is not None and deletion_adapters is not None:
        cleanup.callback(deletions.start())
    return LocalBoundary(api, port, token, android=android_web_app, intranet=intranet,
                         intranet_auth=intranet_auth, mobile_tunnel=mobile_tunnel, cloudflare_access=cloudflare_access,
                         downloads=downloads, cloudflare_desktop_owner=cloudflare_desktop_owner)
