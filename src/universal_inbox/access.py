"""Validate Cloudflare's user assertions on the dedicated mobile ingress."""
import json
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
from threading import Lock


ASSERTION = b"cf-access-jwt-assertion"
MAX_ASSERTION_BYTES = 8192
MAX_KEY_BYTES = 64 * 1024


class CloudflareAccess:
    def __init__(self, team, audience, key_path):
        if (not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", team)
                or not re.fullmatch(r"[a-f0-9]{64}", audience)):
            raise ValueError("Invalid Cloudflare Access settings")
        try:
            import jwt
        except ImportError:
            raise ValueError("Cloudflare Access support is unavailable") from None
        self.jwt = jwt
        self.issuer = f"https://{team}.cloudflareaccess.com"
        self.audience = audience
        self.path = Path(key_path)
        self.lock = Lock()
        self.stamp = None
        self.keys = {}
        try:
            self.load_keys()
        except (self.jwt.exceptions.PyJWTError, OSError, ValueError, TypeError, RecursionError, OverflowError):
            raise ValueError("Invalid Cloudflare Access key file") from None

    @staticmethod
    def file_stamp(info):
        if (not stat.S_ISREG(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or (os.name != "nt" and info.st_mode & 0o022)
                or not 0 < info.st_size <= MAX_KEY_BYTES):
            raise ValueError("Invalid Access key file")
        # On Windows lstat and fstat can report different creation times after an atomic replace.
        changed_at = info.st_ctime_ns if os.name != "nt" else None
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed_at

    def load_keys(self):
        with self.lock:
            stamp = self.file_stamp(self.path.lstat())
            if stamp == self.stamp:
                return self.keys
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(self.path, flags), "rb") as source:
                if self.file_stamp(os.fstat(source.fileno())) != stamp:
                    raise ValueError("Access key file changed")
                payload = json.loads(source.read(MAX_KEY_BYTES + 1))
            rows = payload.get("keys") if isinstance(payload, dict) else None
            if not isinstance(rows, list) or not 1 <= len(rows) <= 16:
                raise ValueError("Invalid Access keys")
            keys = {}
            for row in rows:
                if not isinstance(row, dict) or row.get("kty") != "RSA" or row.get("alg", "RS256") != "RS256":
                    continue
                key = self.jwt.PyJWK.from_dict(row, algorithm="RS256")
                kid = key.key_id
                if not isinstance(kid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", kid) or kid in keys:
                    raise ValueError("Invalid Access key identifier")
                if key.key.key_size < 2048 or key.public_key_use not in (None, "sig") or "d" in row:
                    raise ValueError("Invalid Access signing key")
                keys[kid] = key
            if not keys:
                raise ValueError("Missing Access signing keys")
            self.keys = keys
            self.stamp = stamp
            return self.keys

    def valid(self, headers):
        return self.principal(headers) is not None

    def principal(self, headers):
        assertions = [value for name, value in headers if name == ASSERTION]
        if len(assertions) != 1 or not 0 < len(assertions[0]) <= MAX_ASSERTION_BYTES:
            return None
        try:
            token = assertions[0].decode("ascii")
            header = self.jwt.get_unverified_header(token)
            if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
                return None
            key = self.load_keys().get(header["kid"])
            if key is None:
                return None
            claims = self.jwt.decode(token, key, algorithms=["RS256"], issuer=self.issuer, audience=self.audience,
                                     options={"require": ["exp", "iat", "nbf", "iss", "aud", "sub", "email", "type"]})
            email = claims["email"]
            subject = claims["sub"]
            if (claims["type"] == "app" and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", subject)
                    and isinstance(email, str) and re.fullmatch(r"[^\s@]+@[^\s@]+", email)):
                return sha256(f"access\0{self.issuer}\0{self.audience}\0{subject}".encode("ascii")).digest()
        except (self.jwt.exceptions.PyJWTError, OSError, ValueError, TypeError, RecursionError, OverflowError):
            return None
        return None
