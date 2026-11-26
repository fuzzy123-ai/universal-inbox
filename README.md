# Universal Inbox

**Drop a file once. Keep the original. See where it went.**

Universal Inbox is a self-hosted intake desk for files, photos and scans. Use the full workspace in a desktop browser or the portable Windows app, and a compact scan-and-share interface on Android. Add Nextcloud for verified file copies and Paperless-ngx for document archiving when you need them.

**Early preview, for a single owner.** The current interface is in German. There is no hosted service or automatic connection to somebody else's cloud.

## What it does

- **Collect:** drop files anywhere in the workspace, follow the upload queue, retry interrupted uploads, and add a link, note or tags.
- **Preview and find:** view supported PDFs, images, drawings and 3D models, search your Inbox, and download the unchanged original.
- **Scan on Android:** capture several pages, adjust crop and rotation, and submit one PDF. Recent uploads stay accessible in the history.
- **Watch an explicit Windows folder:** preview a Watchdog rule and see what was copied or skipped. Start with a dedicated drop folder in Copy mode.
- **Review a large folder locally:** browse and save your selections before transferring content. Selecting a source does not automatically send its files to Nextcloud.
- **Follow delivery:** see verified Nextcloud copies and Paperless import status, titles and tags, with file-specific errors when something needs attention.
- **Recover a mistaken intake:** the optional native deletion bridge offers a 24-hour undo window, then removes only the verified managed copies. Backups and source folders keep their own retention rules.

The stored original is immutable during ordinary processing. Identical bytes share one stored original. Source recycling on Windows is opt-in and requires confirmation of the Nextcloud copy.

## Choose your interface

| Platform | Available today | Important limit |
| --- | --- | --- |
| Windows | Portable Electron EXE, full workspace, folder Watchdog | Unsigned preview build; upgrades are manual downloads. |
| Desktop browser | Full owner workspace | Remote owner mode needs an explicit, owner-only authenticated deployment. |
| Android | Installable web app, camera scanner, sharing, upload queue/history | Requires trusted HTTPS and a compatible browser; hardware acceptance is separate from emulation. |
| iPhone/iPad browser | Browser upload interface | No native iOS share target is promised. |
| Linux/macOS | Python browser service | A packaged desktop app is not provided. |

The portable app normally starts its own local Inbox. Connecting a Windows client to an existing server needs a separately configured private transport; downloading the EXE does not pair it automatically. Browser and phone access to one server share that server's Inbox.

## Quick start

Install Python 3.12 or newer, then open a terminal in the repository root.

**Windows**

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m universal_inbox
```

**Linux and macOS**

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/python -m universal_inbox
```

A private local browser session opens. Drop a few sample files, preview them, and download an original. Keep the terminal running. After a restart, use the newly opened session.

To build the portable Windows app, follow [development](docs/development.md#portable-windows-build). For Podman, remote access, Android installation and service connections, follow [self-hosting](docs/self-hosting.md).

## Connecting your storage

Nextcloud receives original-file copies; Paperless-ngx archives eligible documents and performs its own OCR. Both are optional, independently operated services. Their API service accounts are separate from your personal browser logins. The Inbox identifies the service account when it can do so without granting additional permissions.

Set the personal Paperless sign-in address with `--paperless-login-url` when its browser address differs from the service transport. HTTPS and explicitly configured literal loopback HTTP are supported. See [personal service logins](docs/self-hosting.md#personal-paperless-browser-login). Opening a login link reuses your browser's own session; it does not copy service tokens or promise cross-service SSO.

## Scope and next steps

Search currently covers Inbox items, not the combined Nextcloud and Paperless libraries. General editing, an English UI, wider CAD/Office previews and native iOS sharing remain future work. Large-folder review is preparation and selection, not an automatic migration of a complete source archive.

Native deletion is an advanced, separately installed feature pinned to specific provider versions; it blocks changed or shared targets instead of guessing ownership. The optional [photo deduplication worker](ops/debian/photo-dedup/README.md) is also an operator-managed add-on, separate from the upload interface.

## Documentation

| I want to… | Start here |
| --- | --- |
| Understand formats, previews, scanning and Watchdog | [User guide](docs/guide.md) |
| Configure HTTPS, Android, Podman and connectors | [Self-hosting](docs/self-hosting.md) |
| Understand storage, trust boundaries and APIs | [Architecture](docs/architecture.md) |
| Run tests or build Windows binaries | [Development](docs/development.md) |
| Prepare a tested source/binary release | [Release workflow](docs/releasing.md) |
| Understand 24-hour deletion and retention | [Deletion contract](docs/deletion-contract.md) |
| Report a bug or security issue | [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) |

## License

Universal Inbox and its original neutral file-type icons use [AGPL-3.0-or-later](LICENSE). Bundled fonts, PDF components and runtimes keep their own notices. See [third-party notices](THIRD_PARTY_NOTICES.md) and [source provenance](docs/source-provenance.json).
