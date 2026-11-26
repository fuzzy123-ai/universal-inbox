"""One local, upload-only Android pairing per Inbox."""
from contextlib import contextmanager
from hashlib import sha256
from secrets import compare_digest, token_hex, token_urlsafe
from threading import BoundedSemaphore, Lock
from time import monotonic, time
import json
import re

from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.responses import FileResponse, HTMLResponse, JSONResponse

from .intranet_auth import LOGOUT_BUTTON
from .store import OriginalUnavailable

PATH = "/api/android/"
COOKIE = "inbox_android"
DEVICE_ROUTES = frozenset(PATH + name for name in ("pair", "session", "upload", "paperless-tags", "history", "history/file"))
LIMIT = 64 * 1024**2
CODE_SECONDS = 300
SESSION_SECONDS = 30 * 24 * 60 * 60
ATTEMPTS = 6


class DeviceUnauthorized(Exception):
    pass


class AndroidPairing:
    def __init__(self, store=None, origin="local"):
        self.lock = Lock()
        self.scope = "android-device:" + origin
        self.store = store
        self.code = ""
        self.code_deadline = 0
        sessions = store.mobile_sessions(self.scope, time()) if store is not None else {}
        self.session, self.session_deadline = next(iter(sessions.items()), (b"", 0))
        self.attempts = 0
        self.slots = BoundedSemaphore(2)

    def issue(self):
        with self.lock:
            self.code = token_hex(6).upper()
            self.code_deadline = monotonic() + CODE_SECONDS
            self.attempts = ATTEMPTS
            return self.code

    def pair(self, code):
        if not isinstance(code, str) or not re.fullmatch(r"[0-9A-Fa-f]{12}", code):
            return None
        with self.lock:
            if not self.code or monotonic() >= self.code_deadline or self.attempts < 1:
                return None
            self.attempts -= 1
            if not compare_digest(self.code, code.upper()):
                return None
            credential = token_urlsafe(32)
            self._save(sha256(credential.encode("ascii")).digest(), time() + SESSION_SECONDS)
            self.code = ""
            return credential

    def _save(self, digest, deadline):
        if self.store is not None:
            self.store.save_mobile_sessions(self.scope, {digest: deadline} if digest else {})
        self.session, self.session_deadline = digest, deadline

    def _valid(self, credential):
        return bool(self.session and time() < self.session_deadline
                    and compare_digest(self.session, sha256(credential.encode("ascii")).digest()))

    def valid(self, credential):
        with self.lock:
            return self._valid(credential)

    @contextmanager
    def publish(self, credential):
        # Revocation and committing a received file cannot race past one another.
        with self.lock:
            if not self._valid(credential):
                raise DeviceUnauthorized()
            yield

    def revoke(self):
        with self.lock:
            self._save(b"", 0)
            self.code = ""

    def owner_status(self):
        with self.lock:
            now = monotonic()
            return {
                "paired": bool(self.session and time() < self.session_deadline),
                "code_active": bool(self.code and self.attempts and now < self.code_deadline),
            }


def _credential(request):
    # No fallback to query strings or the owner bearer token.
    cookies = request.headers.getlist("cookie")
    if len(cookies) != 1:
        return ""
    values = [part.strip().removeprefix(COOKIE + "=") for part in cookies[0].split(";")
              if part.strip().startswith(COOKIE + "=")]
    return values[0] if len(values) == 1 and re.fullmatch(r"[A-Za-z0-9_-]{43}", values[0]) else ""


def device_principal(credential):
    return sha256(b"device\0" + credential.encode("ascii")).digest()


async def _small_json(request):
    if request.headers.getlist("content-type") != ["application/json"] or request.query_params:
        return None
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > 192:
                return None
            body.extend(chunk)
        def unique_fields(fields):
            result = dict(fields)
            if len(result) != len(fields):
                raise ValueError()
            return result
        parsed = json.loads(body.decode("utf-8"), object_pairs_hook=unique_fields)
        return parsed if isinstance(parsed, dict) else None
    except (ValueError, RecursionError, ClientDisconnect):
        return None


def add_android_routes(api, device, port, web_root, store, receive_upload, error, tag_catalog,
                       *, access_managed=False, desktop_owner=False):
    origin = f"http://127.0.0.1:{port}"
    limit = min(LIMIT, store.upload_limit)

    def local_post(request):
        expected = request.scope.get("inbox_intranet_origin") or origin
        return request.headers.getlist("origin") == [expected]

    def access_verified(request):
        return request.scope.get("inbox_access_verified", False)

    def lookup_history(request):
        principal = request.scope.get("inbox_access_principal")
        if principal is None:
            credential = _credential(request)
            if access_managed or not device.valid(credential):
                return None, error("unauthorized", 401)
            principal = device_principal(credential)
        values = request.headers.getlist("x-inbox-receipt")
        if request.query_params or len(values) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{43}", values[0]):
            return None, error("not_found", 404)
        row = store.android_receipt_item(values[0], principal)
        return row, None if row is not None else error("not_found", 404)

    @api.get(PATH + "history")
    def android_history(request: Request):
        row, failure = lookup_history(request)
        if failure is not None:
            return failure
        try:
            store.original(row["id"], row["size_bytes"])
            available = True
        except OriginalUnavailable:
            available = False
        return {"available": available, "size_bytes": row["size_bytes"]}

    @api.get(PATH + "history/file")
    def android_history_file(request: Request):
        row, failure = lookup_history(request)
        if failure is not None:
            return failure
        try:
            path, info = store.original(row["id"], row["size_bytes"])
        except OriginalUnavailable:
            return error("not_found", 404)
        return FileResponse(path, stat_result=info, media_type="application/octet-stream",
                            headers={"Content-Disposition": "attachment"})

    @api.get("/android/")
    def android_home(request: Request):
        path = web_root / "android" / "index.html"
        if request.scope.get("inbox_intranet"):
            sign_out = ('<a class="mobile-quiet" href="/cdn-cgi/access/logout">Abmelden</a>'
                        if access_managed else LOGOUT_BUTTON)
            desktop_link = ('<a class="mobile-quiet" href="/desktop/">Desktop-Ansicht</a>'
                            if desktop_owner else "")
            body = path.read_text(encoding="utf-8").replace(
                'href="/android/manifest.webmanifest"', 'href="/manifest.webmanifest" crossorigin="use-credentials"',
            ).replace('class="android-page"', 'class="android-page" data-intranet').replace(
                "<!-- session-menu -->",
                '<details class="session-menu"><summary aria-label="Sitzung" title="Sitzung">'
                '<svg class="mobile-icon" aria-hidden="true"><use href="#mobile-user"/></svg>'
                '</summary><div class="session-actions">' + desktop_link + sign_out + '</div></details>',
            )
            return HTMLResponse(body)
        return FileResponse(path, media_type="text/html")

    @api.post("/android/share")
    def android_share_without_worker():
        # Only the browser worker can accept this navigation. Do not read its body.
        return error("share_worker_required", 405)

    @api.get(PATH + "owner")
    def android_owner():
        if access_managed:
            return {"managed_by": "cloudflare", "paired": False, "code_active": False}
        return device.owner_status()

    @api.post(PATH + "pair-code")
    async def android_issue(request: Request):
        if access_managed:
            return error("not_found", 404)
        if not local_post(request) or await _small_json(request) != {}:
            return error("invalid_request", 400)
        return {"code": await run_in_threadpool(device.issue), "expires_in": CODE_SECONDS}

    @api.post(PATH + "revoke")
    async def android_revoke(request: Request):
        if access_managed:
            return error("not_found", 404)
        if not local_post(request) or await _small_json(request) != {}:
            return error("invalid_request", 400)
        await run_in_threadpool(device.revoke)
        return {"paired": False}

    @api.post(PATH + "pair")
    async def android_pair(request: Request):
        if access_managed:
            return error("not_found", 404)
        if not local_post(request):
            return error("invalid_origin", 403)
        data = await _small_json(request)
        if data is None or set(data) != {"code"}:
            return error("invalid_request", 400)
        credential = await run_in_threadpool(device.pair, data["code"])
        if not credential:
            return error("pairing_invalid", 403)
        response = JSONResponse({"paired": True, "limit_bytes": limit})
        response.set_cookie(COOKIE, credential, path=PATH, max_age=SESSION_SECONDS,
                            httponly=True, secure=True, samesite="strict")
        return response

    @api.get(PATH + "session")
    def android_session(request: Request):
        if access_verified(request):
            return {"managed_by": "cloudflare", "limit_bytes": limit}
        if access_managed or not device.valid(_credential(request)):
            return error("unauthorized", 401)
        return {"paired": True, "limit_bytes": limit}

    @api.get(PATH + "paperless-tags")
    def android_paperless_tags(request: Request):
        if not access_verified(request) and (access_managed or not device.valid(_credential(request))):
            return error("unauthorized", 401)
        return tag_catalog()

    @api.post(PATH + "upload")
    async def android_upload(request: Request):
        if not local_post(request):
            return error("invalid_origin", 403)
        device_auth = None
        if not access_verified(request):
            credential = _credential(request)
            if access_managed or not await run_in_threadpool(device.valid, credential):
                return error("unauthorized", 401)
            device_auth = (device, credential)
        if not device.slots.acquire(blocking=False):
            return error("upload_busy", 503)
        try:
            return await receive_upload(request, device_auth=device_auth, size_limit=limit)
        finally:
            device.slots.release()
