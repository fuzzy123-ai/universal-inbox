"""Run the audited v0.1.2 filesystem gate and report its public test frame."""

from hashlib import sha256
import importlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile


VERSION = "0.1.2"
COMMIT = "51ce0847a7b676d1aaed0100737a42aa4e5efcf5"
SOURCE_SHA = "c8f777ea60ad682ad67caeba3563d896cdeb8258e7c4ef56ae4d456cf7bb7512"
HARNESS = "tests/filesystem-review.e2e.cjs"
HARNESS_SHA = "c26f5955b0365c54a579ccdef0b306dfe363bf4981a7dd89608c0ded028891f0"
ENGINES = ("chromium", "firefox", "webkit")

MAIN_LOG = b'    console.error("FAIL filesystem review E2E (" + step + ", " + name + ")");'
CLEANUP_LOG = b'    } catch {\n      console.error("FAIL filesystem review E2E (cleanup)");'
REPORT_FUNCTION = rb'''
function recordFilesystemFailure(error) {
  try {
    const stack = typeof error?.stack === "string" ? error.stack : "";
    let line = 0;
    for (const frame of stack.split(/\r?\n/).slice(1)) {
      const location = /:([1-9][0-9]{0,4}):[1-9][0-9]{0,4}(\))?$/.exec(frame);
      if (!location) continue;
      const start = frame.slice(0, location.index);
      const wrapped = location[2] === ")" && /^    at [^()]+ \(/.test(start)
        && start.endsWith(" (" + __filename);
      const bare = !location[2] && (start === "    at " + __filename
        || start === "    at async " + __filename);
      if (wrapped || bare) {
        line = Number(location[1]);
        break;
      }
    }
    if (["chromium", "firefox", "webkit"].includes(engine)) {
      fs.writeFileSync(path.join(root, ".filesystem-review-frame-" + engine), String(line), {flag: "wx"});
    }
  } catch {
    // Missing diagnostic data leaves the failed gate failed.
  }
}
'''


def instrument(harness):
    if sha256(harness).hexdigest() != HARNESS_SHA:
        raise ValueError("diagnostic preimage mismatch")
    if harness.count(MAIN_LOG) != 1 or harness.count(CLEANUP_LOG) != 1:
        raise ValueError("diagnostic catch mismatch")
    # The two inserts preserve all original test line numbers.
    source = harness.replace(MAIN_LOG, b"    recordFilesystemFailure(error); " + MAIN_LOG.lstrip())
    source = source.replace(CLEANUP_LOG, b'    } catch (error) {\n'
                            b'      recordFilesystemFailure(error); console.error("FAIL filesystem review E2E (cleanup)");')
    return source + REPORT_FUNCTION


def print_report(value):
    print(json.dumps(value, ensure_ascii=True, separators=(",", ":")), flush=True)


def read_frame(release, work, engine, line_count):
    if engine not in ENGINES:
        return None
    try:
        raw = release.read_bytes(work / (".filesystem-review-frame-" + engine), 5)
    except (OSError, release.ReleaseError):
        return None
    if not re.fullmatch(rb"[1-9][0-9]{0,4}", raw):
        return None
    line = int(raw)
    return {"path": HARNESS, "line": line} if line <= line_count else None


def run_gates(release, work, env, line_count):
    commands = dict(release.gate_commands(str(work / ".venv/Scripts/python.exe")))["filesystem_review"]
    if commands != [["node.exe", HARNESS, "--browser=" + engine, "--skip-screenshots"] for engine in ENGINES]:
        raise ValueError("filesystem gate mismatch")
    passed = True
    for engine, command in zip(ENGINES, commands, strict=True):
        try:
            release.run_step("filesystem_review", command, work, env)
        except release.ReleaseError:
            passed = False
            print_report({"engine": engine, "status": "failed", "frame": read_frame(release, work, engine, line_count)})
        else:
            print_report({"engine": engine, "status": "passed", "frame": None})
    return 0 if passed else 1


def main():
    phase = "source-preflight"
    try:
        if len(sys.argv) != 2:
            raise ValueError("expected source checkout")
        source = Path(sys.argv[1]).resolve(strict=True)
        sys.path.insert(0, str(source / "scripts"))
        release = importlib.import_module("release")
        if not release.hosted_ci() or release.source_commit(source) != COMMIT:
            raise ValueError("diagnostic source or host mismatch")

        report = {}
        files = release.preflight(source, VERSION, SOURCE_SHA, report)
        if report["source_commit"] != COMMIT:
            raise ValueError("source changed during preflight")
        original = files[HARNESS][1]
        diagnostic = instrument(original)

        phase = "workspace"
        runner_temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
        output = runner_temp / "universal-inbox-release"
        output.mkdir()
        with release.pinned_directory(output) as pinned_output:
            with tempfile.TemporaryDirectory(prefix=".build-", dir=pinned_output) as staging:
                stage = Path(staging)
                env = release.build_environment(stage)
                work = stage / "source"
                work.mkdir()
                release.materialize(work, files)
                release.verify_materialized(work, files)

                python = str(work / ".venv/Scripts/python.exe")
                phase = "venv"
                release.run_step("venv", [sys.executable, "-I", "-m", "venv", ".venv"], work, env)
                phase = "install-python"
                release.run_step("install_python", [python, "-I", "-m", "pip", "install",
                                 ".[test,cloudflare-access,desktop-build,extraction]"], work, env)
                phase = "install-node"
                release.run_step("install_node", ["npm.cmd", "ci", "--no-audit", "--no-fund"], work, env)
                phase = "install-browsers"
                release.run_step("install_browsers", ["npm.cmd", "run", "test:browser:install"], work, env)

                phase = "filesystem-review"
                release.verify_materialized(work, files)
                (work / HARNESS).write_bytes(diagnostic)
                result = run_gates(release, work, env, len(original.splitlines()))
                phase = "cleanup"
            return result
    except Exception:
        print_report({"status": "blocked", "phase": phase})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
