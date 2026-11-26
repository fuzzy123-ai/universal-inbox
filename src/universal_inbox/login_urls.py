"""Validate personal browser login destinations, never service credentials."""
from ipaddress import ip_address
import re
from urllib.parse import urlsplit, urlunsplit


def login_url(value, *, loopback_http=False):
    if (not isinstance(value, str) or not 1 <= len(value) <= 2048
            or any(ord(c) <= 32 or ord(c) >= 127 for c in value)
            or any(c in value for c in "\\?#") or re.search(r"%(?:0[0-9a-f]|1[0-9a-f]|7f|5c)", value, re.I)):
        raise ValueError("Invalid personal login URL")
    parsed = urlsplit(value)
    host, port = parsed.hostname, parsed.port
    if (not host or parsed.username is not None or parsed.password is not None
            or parsed.netloc.endswith(":") or (port is not None and not 1 <= port <= 65535)):
        raise ValueError("Invalid personal login URL")
    if parsed.scheme == "http":
        if not loopback_http or not re.fullmatch(r"127\.0\.0\.1(?::[0-9]+)?", parsed.netloc):
            raise ValueError("HTTP login requires literal loopback")
    elif parsed.scheme != "https":
        raise ValueError("HTTPS login required")
    try:
        address = ip_address(host)
        authority = "[" + address.compressed + "]" if address.version == 6 else str(address)
    except ValueError:
        labels = host.removesuffix(".").split(".")
        if (len(host) > 253 or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label, re.I) for label in labels)):
            raise ValueError("Invalid login hostname")
        authority = host.lower()
    if port is not None and port != (443 if parsed.scheme == "https" else 80):
        authority += ":" + str(port)
    return urlunsplit((parsed.scheme, authority, parsed.path or "/", "", ""))
