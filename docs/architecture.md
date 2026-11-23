# Architecture and API

## Storage and processing

The Python service uses FastAPI and SQLite. Its browser interface uses packaged HTML, CSS, and JavaScript. Electron starts the same service for local desktop use. Android uses a dedicated mobile surface with a service worker and local browser storage.

The service streams uploads to private staging, calculates SHA‑256, saves the original under an opaque ID and associates its metadata in SQLite. Existing identical content is deduplicated. The classification and analysis state are stored separately from the original. Preview and download routes enforce item identity; original downloads preserve the bytes and use attachment responses. Nextcloud and Paperless jobs have individual status records so an external error can be reported without discarding the original.

The default data directory is `%LOCALAPPDATA%\UniversalInbox` on Windows, `~/Library/Application Support/UniversalInbox` on macOS, and `$XDG_DATA_HOME/UniversalInbox` or `~/.local/share/UniversalInbox` on Linux. Use `--data-dir` to override it. Keep the catalogue, private originals and any connector state under the same backup policy. One service holds the store lock at a time.

## Trust boundaries

The owner interface authenticates with a per-start bearer stored by the browser session. The service rejects unexpected owner hosts and checks the origin of browser writes. Mobile access uses a separate surface under its own TLS and authentication configuration. The default mobile route does not expose the private owner API. An explicit owner-only Cloudflare desktop option exposes a bounded remote owner API using verified Access authentication, exact-origin mutation checks and no loopback bearer. Device selection only chooses the interface; it never grants authority. Remote import review is limited to browser-selected local metadata sources; host-filesystem and provider administration remain private.

PDF rendering uses a packaged worker. Content from untrusted files is served as attachments or processed by format-specific preview code with limits. Uploaded HTML and SVG are not served as active same-origin content. Electron isolates its renderer and restricts native actions to its own IPC contract.

## Owner API

Except for health and public assets, use `Authorization: Bearer <session-token>`. In the optional owner-only web mode, the browser uses its existing Access session for the documented remote subset instead; never forward the local bearer to that listener. The API is used by the application and can change before a stable release. Browser writes must come from the canonical owner origin. Never paste a real authorization header in a report.

| Endpoint | Behavior |
| --- | --- |
| `GET /api/health` | Product, version and readiness. |
| `GET /api/capabilities` | Current limits, enabled integrations and analysis capabilities. |
| `GET /api/items` | Paged and filterable local item list with search. |
| `POST /api/items?filename=example.pdf` | Stream a raw file body. Optional relative path and validated submission metadata are recorded per upload. Returns the item and a duplicate indicator. |
| `GET /api/items/{id}` | Item metadata with status and its bounded reason codes. |
| `GET /api/items/{id}/preview` | Bounded stored text preview. The UI uses original bytes for supported client-side previews. |
| `GET /api/items/{id}/download` | Original bytes as an attachment. |
| `POST /api/items/{id}/analyse` | Bounded text analysis without altering the original. |
| `GET /api/provider-status` | Current linked delivery status for the owner interface. |
| `GET /api/items/{id}/receipt` | File-specific status across the Inbox and configured destinations. |
| `GET /api/items/{id}/nextcloud` | Nextcloud transfer status. |
| `GET /api/items/{id}/paperless` | Paperless import status. |
| `GET /api/items/{id}/paperless/summary` | Verified archive metadata such as title and tags when accessible. |
| `GET /api/items/{id}/paperless/preview` | Available archive PDF after verification. |
| `POST /api/items/{id}/paperless` | Request the configured Paperless import for this item. |
| `GET /api/intake/paperless-tags` | Suggested tag values from the configured service. |
| `GET /api/connections` | Connection status and public settings. |
| `POST /api/connections/{name}/{action}` | Supported connector setup and test actions for the owner profile. |

The Android app owns its internal `/api/android/` routes. Do not expose the primary port to make them available. See [self-hosting](self-hosting.md) for the dedicated listener.

## File placement

The current Rules view explains format policies and routing templates. The bundled routing core contains classification, policy, planning and discovery helpers. General rule-driven filesystem moves are not automatically applied by the current Inbox. Folder watching is a separate Electron feature.
