# Development and builds

Use Python 3.12 or later and Node.js 22 or later. Run these commands from the repository root. Create `.venv` as shown in the [quick start](../README.md#quick-start).

```sh
python -m pip install -e ".[test,extraction]"
npm ci
python -m pytest -q
npm test
```

Here `python` refers to the interpreter in the activated project virtual environment. Activate it first (`.\.venv\Scripts\Activate.ps1` on Windows, or `. .venv/bin/activate` on Linux/macOS), or use its full interpreter path. Run each test command to completion before starting the next; concurrent browser/process-lifecycle suites can exhaust readiness and cleanup budgets. The optional extraction extra is needed for full parser tests.

## Web and Android test lanes

```sh
npm run test:browser:install
npm run test:browser
node tests/ui.e2e.cjs --skip-screenshots
node tests/connections.e2e.cjs
node tests/android.e2e.cjs
node tests/intranet.e2e.cjs
```

The browser matrix runs Chromium, Firefox and WebKit with desktop and mobile profiles. It uses synthetic files and temporary state. Run `npm run test:browser -- --list` for profiles and pass names after `--` to select a subset. Emulation checks browser behavior and responsive layout. Physical camera use, Android PWA installation and the Android share sheet require a real device.

## Portable Windows build

Use the project environment on Windows for the portable build.

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[desktop-build]"
npm ci
npm run build:backend
npx --no-install electron-builder --win portable --x64 --publish never --config.win.signExecutable=false
```

The unsigned portable EXE is written under `dist/`. It can run without an installer. Use `npm run package:win` for an NSIS installer build. `npm start` runs Electron from the source tree. The desktop command is tested on Windows; standalone browser support on other systems is separate.

For a release, test the final EXE on a clean Windows environment with synthetic inputs. Verify lifecycle, the Watchdog Copy action, opening the preview, and shutdown. Include the full third-party notices and verify licensing for the embedded browser and Python distribution before distributing a binary.

## Preparing a release

Use the [release workflow](releasing.md) for a candidate that binds the portable EXE and server/source archive to one reviewed source revision. Its required test and privacy gates must pass before local catalogue promotion. The manual build commands above are development commands; they do not approve a download or publish to GitHub.

## Repository layout

| Path | Contains |
| --- | --- |
| `src/universal_inbox` | CLI, API, storage, processing, connectors and web assets. |
| `desktop` | Electron shell, backend lifecycle, Watchdog and source recycling. |
| `tests` | Unit tests, browser flows and synthetic fixtures. |
| `ops/debian` | Optional Podman build and Quadlet examples. |
| `licenses` | Notices for independently bundled fonts. |

Keep a development data directory outside Git and take screenshots using synthetic data. Use a GitHub-provided no-reply email if you want your contributor identity to appear only via your account.

The file-type SVGs are original project artwork. Run `python scripts/generate_file_icons.py` to verify their reproducibility; use `--write` only when deliberately regenerating them and update the provenance hashes in the same change.

`tests/intranet.e2e.cjs` is a self-contained HTTPS/authentication entry point using the synthetic browser-matrix fixture. It does not accept a real server URL or depend on operator CA/launch files.
