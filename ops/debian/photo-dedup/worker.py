"""Bounded incremental photo duplicate protection using native Nextcloud APIs."""
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
PHASE = "settings"


def call(args, *, data=None, timeout=1000):
    result = subprocess.run(args, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if result.returncode:
        raise RuntimeError("command_failed")
    return result.stdout


def validate(report):
    status = report.get("status")
    if status == "passed":
        fields = {"status", "photos", "hashed", "cached", "unstable", "duplicate_candidates", "quarantined", "review", "pending", "purged", "blocked", "prepared"}
        assert set(report) == fields
        assert all(type(report[k]) is int and 0 <= report[k] <= 1000000 for k in fields - {"status"})
    elif status == "photo_dedup_failed":
        assert set(report) == {"status", "phase", "detail", "kind"}
        assert report["detail"] in {"none", "rows", "protect", "retention", "scan", "lock", "hash", "copy", "native_delete"}
        assert report["kind"] in {"locked", "guard", "php_error", "other"}
        assert report["phase"] in {"request", "bootstrap", "scan", "restore", "import", "list", "preflight"}
    elif status == "restored":
        assert report == {"status": "restored", "restored": 1}
    elif status == "archive_imported":
        assert set(report) == {"status", "imported", "skipped"}
        assert all(type(report[k]) is int and 0 <= report[k] <= 20000 for k in ("imported", "skipped"))
    elif status == "quarantine_status":
        assert set(report) == {"status", "pending", "held_bytes", "retention_seconds"}
        assert report["retention_seconds"] == 86400
        assert type(report["pending"]) is int and 0 <= report["pending"] <= 50000
        assert type(report["held_bytes"]) is int and 0 <= report["held_bytes"] <= 10**15
    elif status == "preflight_passed":
        assert set(report) == {"status", "photos", "protection_checked", "quarantine_outside_gallery", "retention_seconds"}
        assert report["quarantine_outside_gallery"] is True and report["retention_seconds"] == 86400
        assert type(report["photos"]) is int and 0 <= report["photos"] <= 100000
        assert report["protection_checked"] in {0, 1}
    else:
        raise AssertionError("invalid_report")
    return report


def execute(action="scan", params=None):
    global PHASE
    os.umask(0o077)
    settings = json.loads((ROOT / "settings.json").read_bytes())
    assert set(settings) == {"user", "camera"}
    assert all(isinstance(v, str) and v and len(v) < 2048 and not re.search(r"[\x00-\x1f\\]", v) for v in settings.values())
    assert "/" not in settings["user"]
    assert all(part not in {"", ".", ".."} for part in settings["camera"].split("/"))
    assert action in {"scan", "restore", "import", "list", "preflight"}
    if action == "scan":
        PHASE = "dates"
        call(["/usr/bin/systemctl", "--user", "start", "inbox-photo-dates.service"])
    request = settings | {"action": action}
    if params:
        assert (action == "restore" and set(params) == {"token"}) or (action == "import" and set(params) == {"archive", "destination"})
        request |= params
    PHASE = action
    podman = "/usr/bin/podman"
    container_root = "/tmp/inbox-photo-dedup-auto-" + __import__("hashlib").sha256((ROOT / "core.php").read_bytes() + (ROOT / "entry.php").read_bytes()).hexdigest()[:16]
    # Unique content-addressed directory: concurrent jobs never overwrite executable code.
    exists = subprocess.run([podman, "exec", "nextcloud-app", "test", "-d", container_root], capture_output=True).returncode == 0
    if not exists:
        call([podman, "exec", "nextcloud-app", "mkdir", "-m", "0755", container_root])
        for name in ("core.php", "entry.php"):
            call([podman, "cp", str(ROOT / name), "nextcloud-app:" + container_root + "/" + name])
            call([podman, "exec", "nextcloud-app", "chmod", "0444", container_root + "/" + name])
    result = subprocess.run([podman, "exec", "-i", "--user", "www-data", "nextcloud-app", "php", container_root + "/entry.php"], input=json.dumps(request).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1000)
    raw = result.stdout
    assert len(raw) <= 4096
    return validate(json.loads(raw))


def main():
    os.umask(0o077)
    action = sys.argv[1] if len(sys.argv) > 1 else "scan"
    params = None
    if action == "restore":
        assert len(sys.argv) == 3 and re.fullmatch(r"[a-f0-9]{32}", sys.argv[2])
        params = {"token": sys.argv[2]}
    elif action == "import":
        assert len(sys.argv) == 4
        params = {"archive": sys.argv[2], "destination": sys.argv[3]}
    else:
        assert len(sys.argv) <= 2
    with (ROOT / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report = execute(action, params)
    if action == "scan":
        receipt = {"schema": "photo_dedup_automation.v1", "finished_at": datetime.now(timezone.utc).isoformat(), **report}
        tmp = ROOT / (".last-run-" + str(os.getpid()))
        with tmp.open("x", encoding="ascii") as handle:
            json.dump(receipt, handle, sort_keys=True)
        tmp.replace(ROOT / "last-run.json")
    print(json.dumps(report, sort_keys=True))
    if report["status"] == "photo_dedup_failed":
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except (AssertionError, OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError):
        # No provider output, exception message, pathname or credential enters diagnostics.
        print(json.dumps({"status": "worker_failed", "phase": PHASE}))
        raise SystemExit(1) from None
