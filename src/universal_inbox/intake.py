"""Validate optional upload information before reading file bytes."""
import base64
import binascii
import json
from urllib.parse import urlsplit


def read_intake(headers):
    if not headers:
        return {}
    if len(headers) != 1 or len(headers[0]) > 5500:
        raise ValueError("invalid_intake")
    try:
        data = json.loads(base64.b64decode(headers[0], validate=True).decode("utf-8"))
        if not isinstance(data, dict) or set(data) - {"link", "note", "tags", "paperless_tags"}:
            raise ValueError()
        result = {}
        link = clean(data.get("link", ""), 1024)
        note = clean(data.get("note", ""), 1000, multiline=True)
        if link:
            parsed = urlsplit(link)
            if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
                    or parsed.password is not None or "\\" in link or any(c.isspace() for c in link)):
                raise ValueError()
            result["link"] = link
        if note:
            result["note"] = note
        tags = data.get("tags", [])
        chosen = data.get("paperless_tags", [])
        if not isinstance(tags, list) or not isinstance(chosen, list) or len(tags) + len(chosen) > 12:
            raise ValueError()
        labels = [clean(tag, 48) for tag in tags]
        picked = {}
        for tag in chosen:
            if not isinstance(tag, dict) or set(tag) != {"id", "name"} or type(tag["id"]) is not int or not 0 < tag["id"] < 2**31:
                raise ValueError()
            name = clean(tag["name"], 80)
            if not name:
                raise ValueError()
            picked[tag["id"]] = name
        if labels := list(dict.fromkeys(tag for tag in labels if tag)):
            result["tags"] = labels
        if picked:
            result["paperless_tags"] = [{"id": key, "name": name} for key, name in picked.items()]
        return result
    except (ValueError, TypeError, UnicodeError, binascii.Error, RecursionError):
        raise ValueError("invalid_intake") from None


def clean(value, limit, *, multiline=False):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError()
    value = value.replace("\r\n", "\n") if multiline else value
    if any((ord(c) < 32 and not (multiline and c in "\t\n")) or ord(c) == 127 for c in value):
        raise ValueError()
    value.encode("utf-8")
    return value.strip()
