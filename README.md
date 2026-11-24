# Universal Inbox

**Drop a file once. Keep the original. See where it went.**

Universal Inbox is a self-hostable drop zone for files, scans, and documents. Use it in your browser, run it as a portable Windows app, or share a file from Android. Start with a private local inbox. Connect Nextcloud for file copies and Paperless-ngx for document archiving when you need them.

The desktop browser and Windows app use the full workspace. Phones use a compact scanner, upload queue and history. The protected desktop web mode requires explicit owner-only setup; see [self-hosting](docs/self-hosting.md#desktop-browser-and-mobile-views-behind-access).

## What you can do

- **Collect files in one place.** Drop files across the whole window or choose files and folders. Follow upload progress, retry failures, and keep links, notes, or tags with each upload. Identical bytes share one stored original.
- **Open what you just received.** Check a PDF, photo, spreadsheet extract, drawing, or 3D model in the sidebar or in a larger preview. Search all Inbox views and download the exact original at any time.
- **Scan and share from Android.** Take several pages with the camera, adjust crop and rotation, and queue them as one PDF. The web app keeps a local queue and shows uploads and their details in the history.
- **Watch a folder on Windows.** Pick an explicit drop folder and preview what the Watchdog rule would pick up. See what was copied or skipped in its history. A direct desktop drop can move the source to the Windows Recycle Bin after a verified Nextcloud copy when that option is configured.
- **Prepare large folders locally.** With import review enabled, open one folder at a time and browse 100 entries per page. Chrome/Edge's directory picker and dropped folders avoid recursively loading the entire archive. Select up to 1,500 files per review package; only selected metadata is saved to the Inbox for review. File contents are not sent to Nextcloud by this step. Browsers without the directory API warn before using the recursive picker; dropping one folder still uses paged preparation. Legacy folder-drop APIs may enumerate all immediate children internally, especially in WebKit; the display remains paged and no subfolder traversal is performed. Use Chrome/Edge for very large flat archives. Local handles and unsubmitted selections last for the current session.
- **Follow the file to storage.** Nextcloud receives a copy and the Inbox checks the result. Paperless-ngx can archive eligible files, run OCR on its side, and return archive status, titles, and tags. The Inbox shows which step is complete and where a file needs attention.
- **Undo a mistaken intake.** With the optional native deletion bridge installed, the desktop file menu can schedule removal of the exact Inbox, Nextcloud and Paperless copies. Undo remains available for 24 hours. Changed or shared targets block deletion instead of risking someone else's work. Source folders, unrelated copies and backups retain their own policies; see the [deletion contract](docs/deletion-contract.md).

The connection indicators and **Verbindungen** page identify the configured service account. This may differ from your personal Nextcloud or Paperless browser login. Paperless resolves its token owner through the read-only UI settings endpoint; if that endpoint is unavailable, the UI says the user could not be determined instead of guessing.

An optional [Debian photo worker](ops/debian/photo-dedup/README.md) can also keep Nextcloud Photos and Memories free of exact camera/archive duplicates. It prefers camera originals and provides a 24-hour recovery quarantine; it requires explicit operator setup and is separate from the Inbox upload interface.

The current interface is in German. **Open the local version first** to try the workflow with a few sample files.

## Quick start

Install Python 3.12 or newer and open a terminal in the repository root.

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

The command opens a browser session on this computer. Drop in a file, select it to preview it, or use the download icon to get the original back. Keep the command running while you use the Inbox. Use the newly opened tab after restarting.

For the portable Windows build, Node.js and build instructions are in the [development guide](docs/development.md#portable-windows-build). For Android and network deployment, see [self-hosting](docs/self-hosting.md).

## Where it fits today

Universal Inbox works best as a **single-user intake desk**. You can keep the bytes even when a format cannot be previewed, use an explicit watched folder instead of sending every download, and see whether a copy or archive really reached its destination.

The default search covers Inbox items. Searching the whole Nextcloud and Paperless libraries together, an English interface, and better CAD and Office previews are areas for future work. General document editing and an iPhone share target are outside the current scope. Native cross-service deletion requires separate operator setup and currently supports only the pinned provider versions. See the [feature and format guide](docs/guide.md) for limits and supported workflows.

## Documentation

| I want to… | Start here |
| --- | --- |
| Understand previews, scanning, Watchdog, and file status | [User guide](docs/guide.md) |
| Run a private Podman instance or configure Android and connectors | [Self-hosting](docs/self-hosting.md) |
| Understand storage, backups, and the local API | [Architecture and API](docs/architecture.md) |
| Run tests or build the Windows app | [Development](docs/development.md) |
| Prepare a tested release and download catalogue | [Release workflow](docs/releasing.md) |
| Report a bug or a vulnerability | [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) |

## License

Universal Inbox is licensed under [AGPL-3.0-or-later](LICENSE). Bundled fonts, PDF rendering components, and decoders carry their own notices. See [third-party notices](THIRD_PARTY_NOTICES.md) and [source provenance](docs/source-provenance.json).
