"""Build a Windows candidate in hosted CI and publish approved bytes locally."""

import argparse
import ast
from contextlib import ExitStack
from hashlib import sha256
import io
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib

from release_audit import (
    MAX_FILE, MAX_FILES, MAX_SOURCE, audit_package, audit_source, digests, record,
    validate_paths, verify_source_zip, write_source_zip,
)
from release_catalog import (
    GATES, MANIFEST, SUMS, ReleaseError, absent, artifact_metadata, checked_stat, json_bytes,
    names, parse_json, pinned_directory, promote, read_bytes, require, rollback,
    schema, sums_bytes, sync_directory, valid_hash, valid_version, validate_candidate, write_new, COMMIT,
)


PROJECT = Path(__file__).absolute().parents[1]
# The build receives toolchain and OS settings, never provider/site credentials.
CHILD_ENV = (
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "USERPROFILE",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES", "HOMEDRIVE", "HOMEPATH", "HOME", "LANG", "LC_ALL",
)
REF_ENTRY = re.compile(rb"(100644|100755) blob ([0-9a-f]{40}|[0-9a-f]{64}) +([0-9]{1,9})")
PORTABLE_CHECKS = (
    "portable_wrapper", "isolated_profile", "loopback_backend", "owner_api_protected",
    "upload", "text_preview", "exact_stored_original", "wrapper_exit", "backend_shutdown",
)
PORTABLE_CHECK_COUNTS = {"launch": 0, "upload_preview": 4, "shutdown": 7, "cleanup": 9}


def child_environment():
    env = {key: os.environ[key] for key in CHILD_ENV if key in os.environ}
    env.update({
        "CI": "true",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "PIP_CONFIG_FILE": os.devnull,
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PYTHONNOUSERSITE": "1",
    })
    return env


def build_environment(stage):
    env = child_environment()
    # npm rejects loading the same path as both the user and global config.
    for layer in ("user", "global"):
        config = stage / f"npm-{layer}.rc"
        write_new(config, b"")
        env[f"NPM_CONFIG_{layer.upper()}CONFIG"] = str(config)
    env["NPM_CONFIG_CACHE"] = str(stage / "npm-cache")
    return env


def git(root, *arguments, payload=None):
    return subprocess.run(
        ["git", "--no-optional-locks", "--no-replace-objects", "-c", "core.fsmonitor=false",
         "-c", "safe.directory=" + root.as_posix(),
         "-C", str(root), *arguments],
        input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=child_environment(), timeout=90, check=False,
    )


def git_output(root, code, *arguments, payload=None):
    result = git(root, *arguments, payload=payload)
    require(result.returncode == 0, code)
    return result.stdout


def source_commit(root):
    prefix = git_output(root, "git-repository", "rev-parse", "--show-prefix")
    require(prefix in (b"\n", b"\r\n"), "git-repository")
    commit = git_output(root, "unborn-head", "rev-parse", "--verify", "HEAD^{commit}")
    result = commit.strip().decode("ascii")
    require(valid_hash(result, COMMIT), "invalid-commit")
    return result


def clean_index(root, commit):
    status = git(root, "diff", "--cached", "--quiet", "--no-ext-diff", "--no-textconv", commit, "--")
    require(status.returncode == 0, "dirty-index" if status.returncode == 1 else "git-index")
    untracked = git_output(root, "git-untracked", "ls-files", "--others", "--exclude-standard", "-z")
    require(not untracked, "untracked-worktree")


def git_tag(root, version, commit):
    ref = "refs/tags/v" + version
    tag = git_output(root, "version-tag", "rev-parse", "--verify", ref + "^{commit}")
    require(tag.strip().decode("ascii") == commit, "version-tag")


def tracked_tree(root, commit):
    output = git_output(root, "git-tree", "ls-tree", "-r", "-l", "-z", "--full-tree", commit)
    require(output.endswith(b"\0") and len(output) <= MAX_FILES * 400, "git-tree")
    entries = []
    size = 0
    for row in output[:-1].split(b"\0"):
        spec, separator, raw_name = row.partition(b"\t")
        match = REF_ENTRY.fullmatch(spec)
        require(separator and match, "source-file-mode")
        length = int(match[3])
        size += length
        require(length <= MAX_FILE and size <= MAX_SOURCE, "source-size")
        entries.append((raw_name.decode("utf-8"), int(match[1], 8), match[2], length))
    validate_paths(name for name, _, _, _ in entries)
    return entries


def worktree_matches(path, data, mode):
    info = checked_stat(path)
    actual = read_bytes(path, MAX_FILE + MAX_FILE // 2)
    is_crlf = b"\0" not in data and b"\r\n" not in data and actual.replace(b"\r\n", b"\n") == data
    require(actual == data or is_crlf, "dirty-worktree")
    if os.name != "nt":
        require(bool(info.st_mode & 0o100) == (mode == 0o100755), "dirty-worktree")


def tracked_files(root, entries):
    batch = b"".join(blob + b"\n" for _, _, blob, _ in entries)
    payload = git_output(root, "git-blobs", "cat-file", "--batch", payload=batch)
    stream = io.BytesIO(payload)
    files = {}
    # Tree paths can share whole subtrees. Validate each directory once for
    # normal read-only preflight while holding the source root pinned.
    with ExitStack() as pins:
        pinned = set()
        for name, mode, blob, length in entries:
            expect = blob + b" blob " + str(length).encode("ascii") + b"\n"
            require(stream.readline() == expect, "git-blob")
            data = stream.read(length)
            require(len(data) == length and stream.read(1) == b"\n", "git-blob")
            path = root / name
            if path.parent not in pinned:
                pins.enter_context(pinned_directory(path.parent))
                pinned.add(path.parent)
            try:
                worktree_matches(path, data, mode)
            except FileNotFoundError:
                raise ReleaseError("dirty-worktree") from None
            files[name] = (mode, data)
    require(not stream.read(1), "git-blob")
    return files


def source_versions(files, version):
    try:
        package = parse_json(files["package.json"][1], limit=MAX_FILE)
        lock = parse_json(files["package-lock.json"][1], limit=MAX_FILE)
        project = tomllib.loads(files["pyproject.toml"][1].decode("utf-8"))
        module = ast.parse(files["src/universal_inbox/__init__.py"][1])
        assignments = [node for node in module.body if isinstance(node, ast.Assign) and
                       any(isinstance(target, ast.Name) and target.id == "__version__"
                           for target in node.targets)]
        require(len(assignments) == 1 and isinstance(assignments[0].value, ast.Constant),
                "version-mismatch")
        versions = (package["version"], lock["version"], lock["packages"][""]["version"],
                    project["project"]["version"], assignments[0].value.value)
    except (KeyError, TypeError, UnicodeError, SyntaxError, ValueError):
        raise ReleaseError("version-metadata") from None
    require(all(item == version for item in versions), "version-mismatch")


def preflight(root, version, approval, report):
    require(valid_version(version), "invalid-version")
    require(approval is None or valid_hash(approval), "invalid-privacy-digest")
    report["version"] = version
    with pinned_directory(root) as root:
        commit = source_commit(root)
        report["source_commit"] = commit
        clean_index(root, commit)
        git_tag(root, version, commit)
        files = tracked_files(root, tracked_tree(root, commit))
        source_versions(files, version)
        records = [record(name, mode, data) for name, (mode, data) in files.items()]
        report["source_sha256"], report["web_sha256"] = digests(records)
        report["audit"] = audit_source(files)
        require(source_commit(root) == commit, "source-changed")
        git_tag(root, version, commit)
        clean_index(root, commit)
    require(approval is not None, "privacy-ack-required")
    require(approval == report["source_sha256"], "privacy-digest")
    return files


def hosted_ci():
    return (
        os.name == "nt" and os.environ.get("GITHUB_ACTIONS") == "true" and
        os.environ.get("RUNNER_OS") == "Windows" and
        os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted" and
        os.environ.get("UNIVERSAL_INBOX_RELEASE_CI") == "1"
    )


CHECK_FILES = frozenset({
    "tests/ui.e2e.cjs", "tests/desktop-web.e2e.cjs",
    "tests/file-actions.e2e.cjs", "tests/deletion-flow.e2e.cjs",
})


def check_identity(label, command):
    """Only public fixed check identifiers enter CI output; never command values."""
    allowed = {*GATES, "venv", "install_python", "install_node", "install_browsers", "bundle", "portable"}
    return {
        "schema": "inbox.release_check.v1", "gate": label if label in allowed else "other",
        "script": next((value for value in command if value in CHECK_FILES), None),
        "engine": next((value.removeprefix("--browser=") for value in command
                        if value in {"--browser=chromium", "--browser=firefox", "--browser=webkit"}), None),
    }


def run_step(label, command, work, env):
    identity = check_identity(label, command)
    print(json_bytes({**identity, "state": "started"}).decode("ascii"), end="", flush=True)
    try:
        result = subprocess.run(
            command, cwd=work, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20 * 60, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ReleaseError("step-" + label) from None
    print(json_bytes({**identity, "state": "passed" if result.returncode == 0 else "failed"}).decode("ascii"),
          end="", flush=True)
    require(result.returncode == 0, "step-" + label)


def portable_smoke_failure(work, portable_sha):
    """Read before staging teardown and emit only fixed failure-report fields."""
    limit = 1024
    invalid = "invalid-portable-smoke-report"
    try:
        with pinned_directory(work / ".impeccable" / "review") as review:
            raw = read_bytes(review / "portable-smoke.json", limit)
        report = parse_json(raw, limit=limit)
        schema(report, ("schema_version", "status", "stage", "checks", "portable_sha256", "cleanup"), invalid)
        require(type(report["schema_version"]) is int and report["schema_version"] == 1 and
                report["status"] == "failed", invalid)
        stage = report["stage"]
        require(type(stage) is str and stage in PORTABLE_CHECK_COUNTS, invalid)
        checks = list(PORTABLE_CHECKS[:PORTABLE_CHECK_COUNTS[stage]])
        cleanup = report["cleanup"]
        digest = report["portable_sha256"]
        require(report["checks"] == checks and cleanup in ("failed", "retained_on_failure") and
                (stage != "cleanup" or cleanup == "failed") and
                (digest == portable_sha or (stage == "launch" and digest is None)), invalid)
    except (OSError, ReleaseError):
        return {"status": "unavailable"}
    return {"status": "failed", "stage": stage, "checks": checks, "cleanup": cleanup}


def materialize(work, files):
    for name, (mode, data) in files.items():
        destination = work / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("xb") as target:
            target.write(data)
        if os.name != "nt":
            destination.chmod(mode & 0o777)


def verify_materialized(work, files):
    with ExitStack() as pins:
        directories = set()
        for name, (_, data) in files.items():
            path = work / name
            if path.parent not in directories:
                pins.enter_context(pinned_directory(path.parent))
                directories.add(path.parent)
            require(read_bytes(path, MAX_FILE) == data, "build-source-changed")


def gate_commands(python):
    npm = "npm.cmd"
    node = "node.exe"
    commands = [
        ("python", [[python, "-I", "-m", "pytest", "-q"]]),
        ("desktop", [[npm, "test"]]),
        ("browser_matrix", [[npm, "run", "test:browser"]]),
        ("baseline_ui", [[node, "tests/ui.e2e.cjs", "--skip-screenshots"],
                         *[[node, "tests/desktop-web.e2e.cjs", "--browser=" + engine, "--skip-screenshots"]
                           for engine in ("chromium", "firefox", "webkit")],
                         *[[node, harness, "--browser=" + engine]
                           for harness in ("tests/file-actions.e2e.cjs", "tests/deletion-flow.e2e.cjs")
                           for engine in ("chromium", "firefox", "webkit")]]),
        ("connections", [[node, "tests/connections.e2e.cjs"]]),
        ("android", [[node, "tests/android.e2e.cjs"]]),
        ("app_download", [[node, "tests/app-download.e2e.cjs"]]),
    ]
    for gate in ("import_review", "filesystem_review", "nextcloud_review"):
        harness = "tests/" + gate.replace("_", "-") + ".e2e.cjs"
        checks = [[node, harness, "--browser=" + engine, "--skip-screenshots"]
                  for engine in ("chromium", "firefox", "webkit")]
        if gate == "import_review":
            checks.extend([[node, "tests/local-folder.e2e.cjs", "--browser=" + engine]
                           for engine in ("chromium", "firefox", "webkit")])
        commands.append((gate, checks))
    return commands


def build_candidate(output, files, report):
    require(hosted_ci(), "hosted-windows-ci-required")
    version = report["version"]
    exe_name, archive_name, _ = names(version)
    gates = {"privacy": "passed", "notices": "passed"}
    with pinned_directory(output) as output:
        require(not output.is_relative_to(PROJECT), "build-output-in-checkout")
        output_candidate = output / ("candidate-" + version)
        require(absent(output_candidate), "candidate-exists")
        with tempfile.TemporaryDirectory(prefix=".build-", dir=output) as staging:
            stage = Path(staging)
            env = build_environment(stage)
            work = stage / "source"
            work.mkdir()
            materialize(work, files)
            python = str(work / ".venv/Scripts/python.exe")
            run_step("venv", [sys.executable, "-I", "-m", "venv", ".venv"], work, env)
            run_step("install_python", [
                python, "-I", "-m", "pip", "install", ".[test,cloudflare-access,desktop-build,extraction]",
            ], work, env)
            run_step("install_node", ["npm.cmd", "ci", "--no-audit", "--no-fund"], work, env)
            run_step("install_browsers", ["npm.cmd", "run", "test:browser:install"], work, env)
            for gate, commands in gate_commands(python):
                for command in commands:
                    run_step(gate, command, work, env)
                gates[gate] = "passed"

            verify_materialized(work, files)
            require(absent(work / "dist"), "build-output-exists")
            run_step("bundle", ["npm.cmd", "run", "package:win:unpacked"], work, env)
            run_step("packaged_electron", ["node.exe", "scripts/smoke_packaged.cjs"], work, env)
            gates["packaged_electron"] = "passed"
            portable = work / "dist" / exe_name
            require(absent(portable), "build-output-exists")
            run_step("portable", ["npm.cmd", "run", "package:win:portable"], work, env)
            verify_materialized(work, files)
            report["audit"].update(audit_package(work / "dist/win-unpacked", files, portable))
            gates["package_inventory"] = "passed"
            accepted_portable = artifact_metadata(portable, exe_name)
            smoke_env = {**env, "GITHUB_ACTIONS": "true", "RUNNER_OS": "Windows",
                         "RUNNER_ENVIRONMENT": "github-hosted", "UNIVERSAL_INBOX_RELEASE_CI": "1"}
            try:
                run_step("portable_electron", ["node.exe", "scripts/smoke_portable.cjs"], work, smoke_env)
            except ReleaseError:
                report["portable_smoke"] = portable_smoke_failure(work, accepted_portable["sha256"])
                raise
            verify_materialized(work, files)
            gates["portable_electron"] = "passed"

            candidate = stage / "candidate"
            candidate.mkdir()
            with (candidate / exe_name).open("xb") as target:
                exe = artifact_metadata(portable, exe_name, copy=target)
                require(exe == accepted_portable, "portable-changed-after-smoke")
                target.flush()
                os.fsync(target.fileno())
            archive = candidate / archive_name
            write_source_zip(archive, files)
            with archive.open("r+b") as member:
                os.fsync(member.fileno())
            source = artifact_metadata(archive, archive_name)
            write_new(candidate / SUMS, sums_bytes([exe, source]))
            manifest = {
                "schema_version": 1,
                **{key: report[key] for key in ("version", "source_commit", "source_sha256",
                                                "web_sha256", "audit")},
                "privacy_source_sha256": report["source_sha256"],
                "gates": gates,
                "artifacts": [exe, source, artifact_metadata(candidate / SUMS, SUMS)],
            }
            verify_source_zip(archive, manifest)
            gates["source_archive"] = "passed"
            require(gates.keys() == set(GATES), "missing-gate")
            payload = json_bytes(manifest)
            approval = sha256(payload).hexdigest()
            write_new(candidate / MANIFEST, payload)
            validate_candidate(candidate, approval)
            sync_directory(candidate)
            require(absent(output_candidate), "candidate-exists")
            candidate.rename(output_candidate)
            sync_directory(output)
    return approval


class SafeParser(argparse.ArgumentParser):
    def error(self, _):
        raise ReleaseError("invalid-arguments")


def cli():
    parser = SafeParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    for action in ("preflight", "build"):
        command = commands.add_parser(action)
        command.add_argument("--version", required=True)
        command.add_argument("--privacy-source-sha256", required=action == "build")
        if action == "build":
            command.add_argument("--output-dir", type=Path, required=True)
    for action in ("promote-local", "rollback-local"):
        command = commands.add_parser(action)
        command.add_argument("--site-root", type=Path, required=True)
        command.add_argument("--approved-manifest-sha256", required=True)
        if action == "promote-local":
            command.add_argument("--candidate-dir", type=Path, required=True)
        else:
            command.add_argument("--version", required=True)
    return parser


def main(argv=None):
    report = {
        "schema_version": 1, "operation": None, "status": "blocked", "code": None,
        "version": None, "source_commit": None, "source_sha256": None, "web_sha256": None,
        "audit": None, "manifest_sha256": None, "warnings": [],
    }
    try:
        args = cli().parse_args(argv)
        report["operation"] = args.operation
        if args.operation in ("preflight", "build"):
            if args.operation == "build":
                require(hosted_ci(), "hosted-windows-ci-required")
            files = preflight(PROJECT, args.version, args.privacy_source_sha256, report)
            if args.operation == "build":
                report["manifest_sha256"] = build_candidate(args.output_dir, files, report)
        else:
            approval = args.approved_manifest_sha256
            require(valid_hash(approval), "invalid-approval")
            if args.operation == "promote-local":
                manifest, report["warnings"] = promote(args.candidate_dir, args.site_root, approval)
            else:
                manifest, report["warnings"] = rollback(args.version, args.site_root, approval)
            for key in ("version", "source_commit", "source_sha256", "web_sha256", "audit"):
                report[key] = manifest[key]
            report["manifest_sha256"] = approval
        if report["warnings"]:
            report["status"], report["code"] = "committed-with-warning", "pointer-committed"
        else:
            report["status"], report["code"] = "passed", "ok"
    except ReleaseError as error:
        report["code"] = error.args[0]
    except Exception:
        report["code"] = "operation-failed"
    print(json_bytes(report).decode("ascii"), end="")
    return 1 if report["status"] == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
