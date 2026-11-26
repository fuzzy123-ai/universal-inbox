"""Run the v0.1.3 portable smoke with bounded failure evidence in private CI."""

from hashlib import sha256
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile


VERSION = "0.1.3"
COMMIT = "514550e76e65bf372b586b81d8c017bea094d076"
SOURCE_SHA = "5c32cc0921a4e5ad7a97f3e8c815f06b51032b9b607e8d8352c07b6af6af8f68"
SOURCE_COUNT = 360
HARNESS = "scripts/smoke_portable.cjs"
HARNESS_SHA = "043451fcd584598e00e2612590345d098803a6137c78c9560961578375193e08"
HARNESS_LINES = 212
INSTRUMENTED = "scripts/smoke_portable_diagnostic.cjs"
REPORT_LIMIT = 2048

STEPS = {
    "launch": (
        ("package-metadata", b"const metadata ="),
        ("executable-file", b"const executableStat ="),
        ("executable-headers", b"const executableBytes ="),
        ("wrapper-spawn", b"child = spawn(executable,"),
        ("debugger-endpoint", b"const debuggerUrl ="),
        ("cdp-connect", b'const { chromium } = require("playwright");'),
        ("window-discovery", b"const context = browser.contexts()[0];"),
        ("renderer-ready", b'await page.waitForFunction(() => document.querySelector("#add-files")'),
        ("backend-origin", b"const endpoint = new URL(page.url());"),
        ("owner-api", b'assert.equal((await fetch(endpoint.origin + "/api/items"'),
    ),
    "upload_preview": (
        ("file-selection", b'await page.locator("#file-picker").setInputFiles('),
        ("row-discovery", b"await row.waitFor();"),
        ("details", b"await row.getByText("),
        ("analysis", b'await page.locator("#analyse").click();'),
        ("preview", b'await page.getByRole("tab", { name: "Vorschau"'),
        ("original-identity", b'const originals = await fs.readdir('),
        ("original-bytes", b'assert.deepEqual(await fs.readFile(path.join(data, "originals"'),
    ),
    "shutdown": (
        ("close-session", b"const cdp = await bounded("),
        ("wrapper-exit", b'void cdp.send("Browser.close")'),
        ("wrapper-exit-status", b"assert.equal(child.exitCode, 0);"),
        ("backend-shutdown", b"await until(async () => {\n      try {"),
    ),
}
CLEANUP_STEPS = (
    ("wrapper-stop", b"let cleanupPassed = await stopChild(child);"),
    ("browser-disconnect", b"try { await bounded(browser.close()"),
    ("temporary-identity", b"const resolved = await fs.realpath(temporary);"),
    ("temporary-removal", b"await fs.rm(temporary,"),
)
CHECKS = (
    "portable_wrapper", "isolated_profile", "loopback_backend", "owner_api_protected",
    "upload", "text_preview", "exact_stored_original", "wrapper_exit", "backend_shutdown",
)
CHECK_COUNTS = {"launch": 0, "upload_preview": 4, "shutdown": 7, "cleanup": 9, "complete": 9}

# Record only the first frame in the instrumented copy. The controller maps
# its unchanged line number to the versioned harness and never emits a stack.
FRAME_FUNCTION = rb'''
function firstPortableFrame(error) {
  try {
    const stack = error?.stack;
    if (typeof stack !== "string" || stack.length > 16384) return null;
    for (const frame of stack.split(/\r?\n/).slice(1, 32)) {
      const tail = /:([1-9][0-9]{0,3}):[1-9][0-9]{0,4}(\))?$/.exec(frame);
      if (!tail) continue;
      const head = frame.slice(0, tail.index);
      const wrapped = tail[2] && /^    at [^()]+ \(/.test(head) && head.endsWith(" (" + __filename);
      const bare = !tail[2] && (head === "    at " + __filename || head === "    at async " + __filename);
      if (wrapped || bare) return Number(tail[1]);
    }
  } catch {}
  return null;
}
'''


def instrument(original):
    if sha256(original).hexdigest() != HARNESS_SHA or len(original.splitlines()) != HARNESS_LINES:
        raise ValueError("diagnostic harness preimage mismatch")

    def replace_once(before, after):
        nonlocal original
        if original.count(before) != 1 or before.count(b"\n") != after.count(b"\n"):
            raise ValueError("diagnostic marker mismatch")
        original = original.replace(before, after, 1)

    for stage in STEPS.values():
        for name, anchor in stage:
            replace_once(anchor, f'report.detail = "{name}"; '.encode("ascii") + anchor)
    for name, anchor in CLEANUP_STEPS:
        replace_once(anchor, f'report.cleanup_detail = "{name}"; '.encode("ascii") + anchor)
    replace_once(b'cleanup: "not_started" };', b'cleanup: "not_started", detail: null, cleanup_detail: null, failure_frame: null, cleanup_frame: null };')
    replace_once(b"  } catch {\n    // Assertions and browser errors", b"  } catch (error) { report.failure_frame = firstPortableFrame(error);\n    // Assertions and browser errors")
    replace_once(b"catch { cleanupPassed = false; }", b"catch (error) { cleanupPassed = false; report.cleanup_frame = firstPortableFrame(error); }")
    replace_once(b'      } catch {\n        report.status = "failed";', b'      } catch (error) { report.cleanup_frame = firstPortableFrame(error) ?? report.cleanup_frame;\n        report.status = "failed";')
    return original + FRAME_FUNCTION


def enum(value, permitted):
    if type(value) is not str or value not in permitted:
        raise ValueError("invalid diagnostic enum")
    return value


def frame(value):
    if value is None:
        return None
    if type(value) is not int or not 1 <= value <= HARNESS_LINES:
        raise ValueError("invalid diagnostic frame")
    return {"path": HARNESS, "line": value}


def project(value, portable_sha, step_passed):
    fields = {"schema_version", "status", "stage", "checks", "portable_sha256", "cleanup",
              "detail", "cleanup_detail", "failure_frame", "cleanup_frame"}
    if type(value) is not dict or set(value) != fields or type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise ValueError("invalid diagnostic schema")
    stage = enum(value["stage"], CHECK_COUNTS)
    status = enum(value["status"], ("passed", "failed"))
    detail_stage = "shutdown" if stage in ("complete", "cleanup") else stage
    detail = enum(value["detail"], tuple(name for name, _ in STEPS[detail_stage]))
    cleanup = enum(value["cleanup"], ("passed", "failed", "retained_on_failure"))
    cleanup_detail = enum(value["cleanup_detail"], tuple(name for name, _ in CLEANUP_STEPS))
    expected_checks = list(CHECKS[:CHECK_COUNTS[stage]])
    if (value["checks"] != expected_checks or (status == "passed") != (stage == "complete") or
            (status == "passed") != step_passed or (cleanup == "passed") != step_passed or
            (stage == "cleanup" and cleanup != "failed")):
        raise ValueError("inconsistent diagnostic report")
    if value["portable_sha256"] != portable_sha and not (stage == "launch" and value["portable_sha256"] is None):
        raise ValueError("diagnostic artifact mismatch")
    return {"status": status, "stage": stage, "detail": detail, "checks": expected_checks,
            "cleanup": cleanup, "cleanup_detail": cleanup_detail,
            "frame": frame(value["failure_frame"]), "cleanup_frame": frame(value["cleanup_frame"])}


def run_smoke(release, work, env, diagnostic, portable_sha):
    release.write_new(work / INSTRUMENTED, diagnostic)
    smoke_env = {**env, "GITHUB_ACTIONS": "true", "RUNNER_OS": "Windows",
                 "RUNNER_ENVIRONMENT": "github-hosted", "UNIVERSAL_INBOX_RELEASE_CI": "1"}
    step_passed = True
    try:
        release.run_step("portable_electron", ["node.exe", INSTRUMENTED], work, smoke_env)
    except release.ReleaseError:
        step_passed = False
    try:
        with release.pinned_directory(work / ".impeccable" / "review") as review:
            raw = release.read_bytes(review / "portable-smoke.json", REPORT_LIMIT)
        return project(release.parse_json(raw, limit=REPORT_LIMIT), portable_sha, step_passed)
    except (OSError, ValueError, release.ReleaseError):
        return {"status": "unavailable"}


def main():
    phase = "source-preflight"
    source_verified = False
    smoke = None
    try:
        if len(sys.argv) != 2:
            raise ValueError("expected source checkout")
        source = Path(sys.argv[1]).resolve(strict=True)
        sys.path.insert(0, str(source / "scripts"))
        release = importlib.import_module("release")
        if not release.hosted_ci() or release.source_commit(source) != COMMIT:
            raise ValueError("diagnostic source or host mismatch")
        preflight = {}
        files = release.preflight(source, VERSION, SOURCE_SHA, preflight)
        if preflight["source_commit"] != COMMIT or len(files) != SOURCE_COUNT:
            raise ValueError("source changed during preflight")
        diagnostic = instrument(files[HARNESS][1])
        source_verified = True

        phase = "workspace"
        output = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True) / "universal-inbox-release"
        output.mkdir()
        with release.pinned_directory(output) as pinned_output:
            with tempfile.TemporaryDirectory(prefix=".build-", dir=pinned_output) as staging:
                stage = Path(staging)
                work = stage / "source"
                work.mkdir()
                env = release.build_environment(stage)
                release.materialize(work, files)
                python = str(work / ".venv/Scripts/python.exe")
                commands = (
                    ("venv", [sys.executable, "-I", "-m", "venv", ".venv"]),
                    ("install_python", [python, "-I", "-m", "pip", "install",
                                        ".[test,cloudflare-access,desktop-build,extraction]"]),
                    ("install_node", ["npm.cmd", "ci", "--no-audit", "--no-fund"]),
                    ("bundle", ["npm.cmd", "run", "package:win:unpacked"]),
                    ("portable", ["npm.cmd", "run", "package:win:portable"]),
                )
                exe_name = release.names(VERSION)[0]
                portable = work / "dist" / exe_name
                for phase, command in commands:
                    if phase == "bundle":
                        release.verify_materialized(work, files)
                        release.require(release.absent(work / "dist"), "build-output-exists")
                    if phase == "portable":
                        release.require(release.absent(portable), "build-output-exists")
                    release.run_step(phase, command, work, env)

                phase = "package-audit"
                release.verify_materialized(work, files)
                release.audit_package(work / "dist/win-unpacked", files, portable)
                artifact = release.artifact_metadata(portable, exe_name)

                phase = "portable-smoke"
                smoke = run_smoke(release, work, env, diagnostic, artifact["sha256"])
                phase = "verify-post-smoke"
                release.verify_materialized(work, files)
                if release.artifact_metadata(portable, exe_name) != artifact:
                    raise ValueError("portable changed during smoke")
                phase = "workspace-cleanup"
    except Exception:
        status = "blocked"
    else:
        phase = "portable-smoke"
        status = "passed" if smoke["status"] == "passed" else "failed"
    report = {"schema_version": 1, "status": status, "phase": phase, "source_verified": source_verified,
              "source_commit": COMMIT if source_verified else None, "source_sha256": SOURCE_SHA if source_verified else None,
              "smoke": smoke}
    print(json.dumps(report, ensure_ascii=True, separators=(",", ":")), flush=True)
    return 0 if status == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
