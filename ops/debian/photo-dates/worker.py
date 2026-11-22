"""Register imported photos, index Memories, and synchronize capture dates."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parent
phase = "settings"


def command(args, *, data=None, timeout=600):
    result = subprocess.run(args, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=timeout, check=False)
    if result.returncode != 0:
        raise RuntimeError("command_failed")
    return result.stdout


def report_file(report):
    path = ROOT / "last-run.json"
    temp = ROOT / (".receipt-" + str(os.getpid()))
    with temp.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, sort_keys=True)
    temp.replace(path)


def main():
    global phase
    os.umask(0o077)
    settings = json.loads((ROOT / "settings.json").read_bytes())
    assert set(settings) == {"user", "folders"}
    user = settings["user"]
    assert isinstance(user, str) and 0 < len(user) <= 512 and not any(c in user for c in "/\\\r\n\x00")
    folders = settings["folders"]
    assert isinstance(folders, list) and 1 <= len(folders) <= 4
    for folder in folders:
        assert isinstance(folder, str) and 0 < len(folder) <= 512 and "\\" not in folder
        assert all(part not in {"", ".", ".."} for part in folder.split("/"))
    base = ["/usr/bin/podman", "exec", "--user", "www-data", "nextcloud-app", "php", "/var/www/html/occ"]
    phase = "discover"
    for folder in folders:
        command([*base, "files:scan", "--path=" + user + "/files/" + folder,
                 "--home-only", "--quiet", "--no-interaction"], timeout=300)
    phase = "index"
    command([*base, "memories:index", "--user=" + user, "--skip-cleanup", "--quiet", "--no-interaction"], timeout=900)
    phase = "dates"
    code = (ROOT / "sync.php").read_text(encoding="utf-8")
    assert code.startswith("<?php\n") and len(code) < 20000
    output = command(["/usr/bin/podman", "exec", "-i", "--user", "www-data", "nextcloud-app",
                      "php", "-r", code[6:]], data=user.encode(), timeout=300)
    assert len(output) < 4096
    values = json.loads(output)
    assert set(values) == {"inspected", "dates_updated", "dates_verified", "without_capture_date"}
    assert all(type(n) is int and 0 <= n <= 1000000 for n in values.values())
    assert values["dates_verified"] + values["without_capture_date"] == values["inspected"]
    report = {"schema": "photo_date_automation.v1", "status": "passed",
              "finished_at": datetime.now(timezone.utc).isoformat(), **values}
    report_file(report)
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (AssertionError, OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError):
        failure = {"schema": "photo_date_automation.v1", "status": "failed", "phase": phase,
                   "finished_at": datetime.now(timezone.utc).isoformat()}
        try:
            report_file(failure)
        except OSError:
            pass
        print(json.dumps(failure))
        raise SystemExit(1) from None
