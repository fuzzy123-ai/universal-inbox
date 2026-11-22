"""Build the standalone Windows backend used by the desktop package."""

from importlib.util import find_spec
from pathlib import Path
import os
import subprocess
import sys


def main():
    if os.name != "nt":
        print("BACKEND_BUILD_REQUIRES_WINDOWS")
        return 1
    project = Path(__file__).resolve().parents[1]
    package = project / "src" / "universal_inbox"
    build = project / "build"
    arguments = [
        sys.executable, "-I", "-m", "PyInstaller",
        "--noconfirm", "--onedir", "--console", "--noupx",
        "--name", "universal-inbox-backend", "--paths", str(project / "src"),
        "--collect-submodules", "uvicorn", "--distpath", str(build / "backend"),
        "--workpath", str(build / "pyinstaller"), "--specpath", str(build),
    ]
    python_license = Path(sys.base_prefix) / "LICENSE.txt"
    if not python_license.is_file():
        print("BACKEND_BUILD_PYTHON_LICENSE_MISSING")
        return 1
    arguments.extend(["--add-data", f"{python_license}:runtime-notices"])
    for dependency in ("fastapi", "uvicorn", "httpx"):
        arguments.extend(["--recursive-copy-metadata", dependency])
    for dependency in ("pyinstaller", "packaging"):
        arguments.extend(["--copy-metadata", dependency])
    for module, dependency in (("jwt", "PyJWT"), ("pygments", "Pygments"), ("setuptools", "setuptools")):
        if find_spec(module) is not None:
            arguments.extend(["--copy-metadata", dependency])
    for module in ("pytest", "_pytest"):
        arguments.extend(["--exclude-module", module])
    web = package / "web"
    if (web / "index.html").is_file():
        arguments.extend(["--add-data", f"{web}:universal_inbox/web"])
    arguments.extend(["--add-data", f"{package / 'config'}:universal_inbox/config"])
    arguments.append(str(package / "__main__.py"))
    result = subprocess.run(
        arguments, cwd=project, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        print("BACKEND_BUILD_FAILED")
        return 1
    print("BACKEND_BUILD_READY")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
