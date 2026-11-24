"""Client for the optional private, native-provider deletion broker."""
import json
import os
from pathlib import Path
import stat

import httpx

SOCKET = Path("/run/inbox-delete/bridge.sock")

class DeletionLink:
    def __init__(self, socket, *, transport=None):
        if transport is None:
            if socket != SOCKET or os.name != "posix":
                raise ValueError("Deletion link unavailable")
            parent = socket.parent.lstat()
            info = socket.lstat()
            if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid()
                    or stat.S_IMODE(parent.st_mode) != 0o700 or not stat.S_ISSOCK(info.st_mode)
                    or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600):
                raise ValueError("Deletion link unavailable")
            transport = httpx.HTTPTransport(uds=os.fspath(socket), retries=0, trust_env=False)
        self.client = httpx.Client(base_url="http://inbox-delete", transport=transport,
                                   timeout=httpx.Timeout(180, connect=3), trust_env=False, follow_redirects=False)

    def request(self, action, data):
        with self.client.stream("POST", "/" + action, json=data) as response:
            if response.status_code != 200 or response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ValueError("Deletion link unavailable")
            raw = bytearray()
            for chunk in response.iter_bytes():
                if len(raw) + len(chunk) > 65536:
                    raise ValueError("Deletion link unavailable")
                raw.extend(chunk)
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("Deletion link unavailable")
                result[key] = value
            return result
        result = json.loads(raw, object_pairs_hook=unique)
        if type(result) is not dict:
            raise ValueError("Deletion link unavailable")
        return result

    def close(self):
        self.client.close()

    def adapters(self):
        return {name: LinkedProvider(self, name) for name in ("nextcloud", "paperless")}

class LinkedProvider:
    def __init__(self, link, provider):
        self.link, self.provider = link, provider

    def binding_for(self, item):
        result = self.link.request("bind", {"provider": self.provider, "item_id": item["id"]})
        if set(result) != {"binding"} or type(result["binding"]) is not dict:
            raise ValueError("Deletion link unavailable")
        return result["binding"]

    def check(self, binding):
        result = self.link.request("check", {"provider": self.provider, "item_id": binding["item_id"], "binding": binding})
        return set(result) == {"matches"} and result["matches"] is True

    def absent(self, binding, operation_id):
        try:
            result = self.link.request("absent", {"provider": self.provider, "item_id": binding["item_id"], "binding": binding, "operation_id": operation_id})
            return set(result) == {"matches"} and result["matches"] is True
        except (httpx.HTTPError, ValueError, OSError):
            return False

    def purge(self, binding, operation_id):
        result = self.link.request("purge", {"provider": self.provider, "item_id": binding["item_id"], "binding": binding, "operation_id": operation_id})
        if set(result) != {"matches"} or result["matches"] is not True:
            raise ValueError("Deletion link unavailable")
