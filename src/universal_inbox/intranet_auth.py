"""Password gate for the HTTPS home-network listener."""

from collections import deque
from contextlib import contextmanager
from getpass import GetPassWarning, getpass
from hashlib import scrypt
from hmac import digest as hmac_digest
from html import escape
import os
import re
import stat
from secrets import compare_digest, token_bytes, token_urlsafe
from threading import Lock
from time import monotonic, time
from urllib.parse import parse_qs
import warnings

from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.responses import HTMLResponse, RedirectResponse


COOKIE = "__Host-inbox-lan"
SESSION_SECONDS = 12 * 60 * 60
ATTEMPTS_PER_MINUTE = 8
MAX_PASSWORD_BYTES = 256
LOGIN_PATH = "/auth/login"
LOGOUT_PATH = "/auth/logout"
FORM_PATHS = frozenset({"/", "/android/", LOGIN_PATH})
FORM_TYPE = "application/x-www-form-urlencoded"


def derive(password, salt):
    return scrypt(password, salt=salt, n=2**17, r=8, p=1, maxmem=160 * 1024**2)


def initialize_password(path):
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        password = getpass("Neues Passwort fÃ¼r die Inbox im Heimnetz: ").encode("utf-8")
        repeat = getpass("Passwort wiederholen: ").encode("utf-8")
    save_password(path, password, repeat)


def save_password(path, password, repeat):
    if len(password.decode("utf-8")) < 15 or len(password) > MAX_PASSWORD_BYTES or not compare_digest(password, repeat):
        raise ValueError()
    salt = token_bytes(16)
    record = f"scrypt${salt.hex()}${derive(password, salt).hex()}\n".encode("ascii")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as output:
        output.write(record)
        output.flush()
        os.fsync(output.fileno())


def initialize_password_window(path):
    import tkinter as tk
    from tkinter import ttk

    window = tk.Tk()
    window.title("Universal Inbox – Passwort einrichten")
    window.resizable(False, False)
    panel = ttk.Frame(window, padding=22)
    panel.grid()
    ttk.Label(panel, text="Passwort für die Inbox im Heimnetz").grid(sticky="w")
    ttk.Label(panel, text="Mindestens 15 Zeichen. Leerzeichen sind möglich.").grid(sticky="w", pady=(3, 13))
    password = ttk.Entry(panel, width=43, show="•")
    repeat = ttk.Entry(panel, width=43, show="•")
    ttk.Label(panel, text="Neues Passwort").grid(sticky="w")
    password.grid(sticky="ew", pady=(3, 9))
    ttk.Label(panel, text="Passwort wiederholen").grid(sticky="w")
    repeat.grid(sticky="ew", pady=(3, 9))
    message = tk.StringVar()
    ttk.Label(panel, textvariable=message, wraplength=330).grid(sticky="w", pady=(3, 9))

    def submit(_event=None):
        first, second = password.get(), repeat.get()
        if len(first) < 15:
            message.set("Das Passwort braucht mindestens 15 Zeichen.")
            password.focus_set()
            return
        first_bytes, second_bytes = first.encode("utf-8"), second.encode("utf-8")
        if len(first_bytes) > MAX_PASSWORD_BYTES:
            message.set("Diese Passphrase ist zu lang. Verwende eine kürzere.")
            return
        if not compare_digest(first_bytes, second_bytes):
            message.set("Die Eingaben stimmen nicht überein.")
            repeat.delete(0, "end")
            repeat.focus_set()
            return
        try:
            save_password(path, first_bytes, second_bytes)
        except FileExistsError:
            message.set("Ein Passwort ist bereits eingerichtet. Du kannst das Fenster schließen.")
        except (OSError, ValueError):
            message.set("Windows konnte das Passwort nicht speichern. Melde mir diese Meldung.")
        else:
            window.destroy()

    ttk.Button(panel, text="Passwort speichern", command=submit).grid(sticky="e")
    window.bind("<Return>", submit)
    password.focus_set()
    window.mainloop()


class IntranetUnauthorized(Exception):
    pass


class IntranetAuth:
    def __init__(self, salt, verifier):
        self.salt = salt
        self.verifier = verifier
        self.lock = Lock()
        self.verifying = Lock()
        self.attempts = deque()
        self.sessions = {}
        self.store = None
        self.scope = None

    def persist_sessions(self, store, origin):
        self.store = store
        self.scope = "mobile-password:" + origin
        self.sessions = store.mobile_sessions(self.scope, time())

    def _session_key(self, token):
        # Changing the configured password verifier invalidates existing cookies.
        return hmac_digest(self.verifier, token, "sha256")

    def _save_sessions(self, sessions):
        if self.store is not None:
            self.store.save_mobile_sessions(self.scope, sessions)
        self.sessions = sessions

    @classmethod
    def from_file(cls, path):
        info = path.lstat()
        reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        if not stat.S_ISREG(info.st_mode) or reparse:
            raise ValueError()
        if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError()
        with path.open("rb") as source:
            record = source.read(200)
        match = re.fullmatch(rb"scrypt\$([0-9a-f]{32})\$([0-9a-f]{128})\n", record)
        if match is None:
            raise ValueError()
        return cls(*(bytes.fromhex(value.decode("ascii")) for value in match.groups()))

    def cookie_key(self, headers):
        cookies = [value for name, value in headers if name == b"cookie"]
        if len(cookies) != 1:
            return None
        prefix = COOKIE.encode("ascii") + b"="
        values = [part.strip()[len(prefix):] for part in cookies[0].split(b";")
                  if part.strip().startswith(prefix)]
        if len(values) != 1 or not re.fullmatch(rb"[A-Za-z0-9_-]{43}", values[0]):
            return None
        return self._session_key(values[0])

    def _valid(self, key):
        return time() < self.sessions.get(key, 0)

    def valid(self, headers):
        key = self.cookie_key(headers)
        with self.lock:
            return self._valid(key)

    @contextmanager
    def publish(self, headers):
        key = self.cookie_key(headers)
        with self.lock:
            if not self._valid(key):
                raise IntranetUnauthorized()
            yield

    def revoke(self, headers):
        with self.lock:
            key = self.cookie_key(headers)
            if key in self.sessions:
                self._save_sessions({session: expiry for session, expiry in self.sessions.items() if session != key})

    def authenticate(self, password, headers):
        if not self.verifying.acquire(blocking=False):
            return 429, None
        try:
            now = monotonic()
            while self.attempts and self.attempts[0] <= now - 60:
                self.attempts.popleft()
            if len(self.attempts) >= ATTEMPTS_PER_MINUTE:
                return 429, None
            self.attempts.append(now)
            if not compare_digest(derive(password, self.salt), self.verifier):
                return 401, None
            token = token_urlsafe(32)
            with self.lock:
                now = time()
                old_key = self.cookie_key(headers)
                sessions = {key: expiry for key, expiry in self.sessions.items()
                            if key != old_key and expiry > now}
                if len(sessions) >= 32:
                    del sessions[min(sessions, key=sessions.get)]
                sessions[self._session_key(token.encode("ascii"))] = now + SESSION_SECONDS
                self._save_sessions(sessions)
            return 303, token
        finally:
            self.verifying.release()


def login_page(destination, status=200):
    destination = escape("/android/" if destination == "/android/" else "/", quote=True)
    message = {400: "Die Anfrage war ungültig.", 401: "Das Passwort stimmt nicht.",
               429: "Zu viele Anmeldeversuche. Warte eine Minute."}.get(status, "")
    content = f"""<!doctype html>
<html lang="de" class="ui"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Anmelden · Universal Inbox</title>
<link rel="stylesheet" href="/app.css"><link rel="stylesheet" href="/android/style.css">
<script type="module" src="/intranet.mjs"></script>
</head><body class="android-page">
<header class="android-bar"><div class="android-wrap android-brand">
<svg class="poststelle-mark" aria-hidden="true" viewBox="0 0 26 18"><rect x="1" y="1" width="24" height="16" rx="3"/><path d="M6 9h14"/></svg>
<span class="kopf">Universal Inbox</span></div></header>
<main class="android-wrap android-main">
<section class="android-panel login-panel" aria-labelledby="login-title">
<h1 id="login-title">Inbox öffnen</h1>
<p class="login-error" role="status">{message}</p>
<form id="inbox-login-form" method="post" action="{LOGIN_PATH}">
<input type="hidden" name="destination" value="{destination}">
<label for="inbox-password">Passwort</label>
<div class="android-actions">
<input id="inbox-password" type="password" name="password" autocomplete="current-password" maxlength="256" required>
<button type="submit" class="button primary">Anmelden</button>
</div></form></section></main></body></html>"""
    headers = {"Retry-After": "60"} if status == 429 else {}
    return HTMLResponse(content, status_code=status, headers=headers)


async def login(scope, receive, auth):
    request = Request(scope, receive)
    if request.headers.getlist("content-type") != [FORM_TYPE] or request.query_params:
        return login_page("/", 400)
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > 1024:
                return login_page("/", 400)
            body.extend(chunk)
        fields = parse_qs(body.decode("ascii"), strict_parsing=True, errors="strict", max_num_fields=2)
        if set(fields) != {"password", "destination"} or any(len(v) != 1 for v in fields.values()):
            return login_page("/", 400)
        password = fields["password"][0].encode("utf-8")
        destination = fields["destination"][0]
        if not 0 < len(password) <= MAX_PASSWORD_BYTES or destination not in {"/", "/android/"}:
            return login_page("/", 400)
    except (ValueError, ClientDisconnect):
        return login_page("/", 400)
    status, token = await run_in_threadpool(auth.authenticate, password, scope["headers"])
    if token is None:
        return login_page(destination, status)
    response = RedirectResponse(destination, status_code=303)
    response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, secure=True, httponly=True, samesite="strict")
    return response


def logout(scope, auth):
    auth.revoke(scope["headers"])
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict")
    return response


LOGOUT_BUTTON = (
    '<form method="post" action="/auth/logout" aria-label="Inbox-Sitzung">'
    '<button class="mobile-quiet" type="submit">Abmelden</button></form>'
)
