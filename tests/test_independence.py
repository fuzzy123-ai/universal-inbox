from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
from threading import Event
from time import monotonic, sleep

import httpx
import pytest

from universal_inbox import __main__ as cli
from universal_inbox.store import Store, StoreBusy


@contextmanager
def launch(tmp_path, descriptor_name, command=None):
    descriptor = tmp_path / descriptor_name
    entry = ["-c", command, str(tmp_path)] if command else ["-m", "universal_inbox"]
    proc = subprocess.Popen(
        [
            sys.executable, "-I", *entry, "--no-browser", "--parent-pipe",
            "--data-dir", str(tmp_path / "data"), "--launch-file", str(descriptor),
        ],
        cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = monotonic() + 15
        while monotonic() < deadline:
            if proc.poll() is not None:
                pytest.fail("BACKEND_EXITED_BEFORE_READY")
            try:
                launch_data = json.loads(descriptor.read_text(encoding="utf-8"))
                break
            except (FileNotFoundError, PermissionError, json.JSONDecodeError):
                sleep(0.05)
        else:
            pytest.fail("BACKEND_READINESS_TIMEOUT")
        url, token = launch_data.get("url"), launch_data.get("token")
        if not isinstance(url, str) or not re.fullmatch(r"http://127\.0\.0\.1:\d{1,5}/", url):
            pytest.fail("BACKEND_ENDPOINT_INVALID")
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            pytest.fail("BACKEND_SESSION_INVALID")
        with httpx.Client(base_url=url, trust_env=False, timeout=5.0) as client:
            yield client, token, proc
    finally:
        proc.stdin.close()
        try:
            code = proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
            pytest.fail("BACKEND_PARENT_PIPE_SHUTDOWN_TIMEOUT")
        finally:
            descriptor.unlink(missing_ok=True)
        assert code == 0


def test_own_install_launches_outside_checkout_and_persists(tmp_path):
    original = b"\x00\xff arbitrary fixture"
    with launch(tmp_path, "first.json") as (client, first_token, _proc):
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["product"] == "universal-inbox"
        assert health.json()["readiness"] in {"ready", "api_only"}
        assert client.get("/api/items").status_code == 401
        headers = {"Authorization": "Bearer " + first_token}
        response = client.post("/api/items", params={"filename": "original.custom"}, content=original, headers=headers)
        assert response.status_code == 200
        item = response.json()["item"]

        contender = subprocess.run(
            [
                sys.executable, "-I", "-m", "universal_inbox", "--no-browser",
                "--data-dir", str(tmp_path / "data"), "--launch-file", str(tmp_path / "second.json"),
            ],
            cwd=tmp_path, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
        )
        assert contender.returncode == 1
        assert not (tmp_path / "second.json").exists()

    with launch(tmp_path, "restart.json") as (client, fresh_token, _proc):
        if secrets.compare_digest(first_token, fresh_token):
            pytest.fail("BACKEND_SESSION_DID_NOT_ROTATE")
        assert client.get("/api/items", headers={"Authorization": "Bearer " + first_token}).status_code == 401
        response = client.get(
            f"/api/items/{item['id']}/download", headers={"Authorization": "Bearer " + fresh_token},
        )
        assert response.status_code == 200
        assert response.content == original


def test_packaged_routing_config_is_local():
    from universal_inbox.core.universal_inbox_routing import DEFAULT_RULES_PATH

    package = Path(__import__("universal_inbox").__file__).parent
    assert DEFAULT_RULES_PATH.is_relative_to(package)
    assert DEFAULT_RULES_PATH.is_file()


def test_launch_descriptor_appears_only_after_real_fsync_and_close(tmp_path, monkeypatch):
    target = tmp_path / "launch.json"
    token = secrets.token_urlsafe(32)
    url = "http://127.0.0.1:38179/"
    entered = Event()
    release = Event()
    fsync = cli.os.fsync

    def delayed_fsync(fd):
        entered.set()
        if not release.wait(timeout=6):
            raise TimeoutError()
        fsync(fd)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as worker:
        patch.setattr(cli.os, "fsync", delayed_fsync)
        future = worker.submit(cli.write_launch_file, target, url, token)
        try:
            assert entered.wait(timeout=3)
            assert not target.exists()
        finally:
            release.set()
        future.result(timeout=3)
    descriptor = json.loads(target.read_text(encoding="utf-8"))
    assert descriptor["url"] == url
    if not secrets.compare_digest(descriptor["token"], token):
        pytest.fail("LAUNCH_DESCRIPTOR_TOKEN_CHANGED")
    assert not target.with_suffix(".json.part").exists()
    with pytest.raises(FileExistsError):
        cli.write_launch_file(target, url, secrets.token_urlsafe(32))
    if not secrets.compare_digest(json.loads(target.read_text(encoding="utf-8"))["token"], token):
        pytest.fail("EXISTING_LAUNCH_DESCRIPTOR_REPLACED")
    assert not target.with_suffix(".json.part").exists()


SLOW_PROMOTION = """
from pathlib import Path
import sys
from time import monotonic, sleep
from universal_inbox import __main__, store

fixture = Path(sys.argv.pop(1))
promote = store._promote

def delayed(source, target):
    (fixture / "promotion.started").touch()
    deadline = monotonic() + 20
    while not (fixture / "promotion.release").exists():
        if monotonic() >= deadline:
            raise TimeoutError()
        sleep(0.025)
    promote(source, target)

store._promote = delayed
raise SystemExit(__main__.main())
"""


def test_shutdown_keeps_store_locked_until_slow_upload_finishes(tmp_path):
    entered = tmp_path / "promotion.started"
    release = tmp_path / "promotion.release"
    original = b"slow-promotion fixture"
    with launch(tmp_path, "slow.json", SLOW_PROMOTION) as (client, token, proc):
        with ThreadPoolExecutor(max_workers=1) as worker:
            upload = worker.submit(
                client.post, "/api/items?filename=slow.txt", content=original,
                headers={"Authorization": "Bearer " + token}, timeout=18,
            )
            try:
                deadline = monotonic() + 5
                while not entered.exists() and monotonic() < deadline:
                    sleep(0.025)
                assert entered.exists()
                proc.stdin.close()
                # The earlier Uvicorn cancellation fired after five seconds,
                # returning while the Python worker still owned this upload.
                sleep(5.6)
                with pytest.raises(StoreBusy), Store(tmp_path / "data"):
                    pytest.fail("STORE_UNLOCKED_WHILE_UPLOAD_ACTIVE")
            finally:
                release.touch()
            assert upload.result(timeout=8).status_code == 200
    with Store(tmp_path / "data") as store:
        items, total = store.list("", "", 100, 0)
        assert total == 1
        path, _info = store.original(items[0]["id"], len(original))
        assert path.read_bytes() == original
