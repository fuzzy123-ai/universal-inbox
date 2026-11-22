# Import source contract

An import adapter exposes `open_catalog()` and translates its current source
metadata into a `CatalogSnapshot`. The snapshot holds one revision per source
item and keeps its original order. Call `page()` on the same snapshot with the
returned `next_cursor` to continue browsing. A cursor belongs to its connection
and that specific snapshot, and is valid only within the process.

Keep provider keys stable and assign a distinct, opaque application connection
ID to each configured connection within a provider. Within that connection,
each item has an opaque ID and revision. The revision must change when the source
content or import-relevant item metadata changes. Treat ETags as opaque provider
metadata. Source identity is the combination of provider, connection ID, item
ID, and revision.

Use `BinaryContent` for a file's original byte stream. Byte length and a reported
checksum are optional metadata. A reported checksum identifies its algorithm and
reporting connection. The Dropbox content hash is derived from per-block SHA-256
digests and has its own algorithm identifier. Use `NativeDocument` for an item
that needs export. Its media types describe available representations. A take
decision must select one media type supported by both the item and connection.
Binary takes require the connection's binary download capability.

Create an `ImportDecision` for the exact revision the owner reviewed. Take
specifies an explicit forward-slash relative target. Skip and later record only
the source revision and choice. Treat target paths as literal filename components.
Plan against freshly opened catalogs and ask for a new decision if an item was
removed or its revision changed.

~~~python
from universal_inbox.import_contract import ImportChoice, ImportDecision, plan_import

catalog = adapter.open_catalog()
page = catalog.page(page_size=20)
# The owner selects a binary item from this page.
choice = ImportDecision(page.items[0].source, ImportChoice.TAKE, "scans/report.pdf")
plan = plan_import([adapter.open_catalog()], [choice])
~~~

For a binary take, matching reported checksum algorithms, digests, and known
byte lengths across distinct catalog entries surface a duplicate candidate. The
plan preserves the explicit choice and leaves equivalence unverified. Byte
confirmation belongs to a later step that can obtain the full, revision-bound
byte streams. Cataloging and planning are in-memory metadata operations.


## Durable metadata and decisions

`ImportCatalog` in `universal_inbox.import_catalog` stores normalized snapshots
and exact-revision choices in `import-catalog.sqlite3`. Supply an existing private
directory controlled by the trusted application. It must not be a provider path,
an arbitrary server path supplied by a client, or a directory concurrently writable
by another actor. Database and parent identities, reparse points, hard links,
sidecars, application ID and schema version are checked. An interrupted first
initialization with an unrecognizable header fails closed for manual inspection;
the component does not delete the file or guess how to repair it. A rollback journal,
WAL or shared-memory sidecar found during preflight also blocks opening the
database. This includes legitimate journals left after an interrupted write.
The component does not infer ownership from a header and provides no automatic
recovery workflow for such files; they require separate manual inspection. A
trusted concurrent SQLite writer can create a genuine journal after preflight,
so SQLite's own transaction behavior still applies in that interval. A concurrent
operation may also fail closed until the active writer finishes.

~~~python
from universal_inbox.import_catalog import ImportCatalog

# private_directory is managed by the application, not supplied by a web request.
catalogs = ImportCatalog(private_directory)
catalogs.publish(adapter.open_catalog())  # Only publish a complete snapshot.
view = catalogs.browse(connection, page_size=20)
catalogs.save_decisions([choice])
manifest = catalogs.selection_manifest([choice.source])
~~~

Every successful publication creates a new durable publication UUID. A cursor
can continue the same publication after reopening the catalog, but a refresh
invalidates earlier cursors. Repeated publication replaces the connection's
catalog rather than accumulating duplicate entries.

On an unsuccessful refresh, call `record_unavailable(connection, status)` with
`UNAVAILABLE`, `INCOMPLETE` or `ACCESS_DENIED` from `CatalogStatus`. Browsing keeps
the last known metadata and returns that status. If no snapshot has ever been
published, the page is absent; this differs from a successful empty snapshot.
Selection changes and manifest creation require an available current catalog.

Choices are saved atomically. A changed or removed revision marks its saved
decision stale. Old choices remain visible through `decisions()` and cannot
silently reactivate if the source later reports the same revision again. The
owner must explicitly save a new decision. Manifests take an explicit list of
saved revisions, so an unrelated stale choice does not select or block other
files. Metadata checksum hints remain unverified candidates.

Limits are 32 connections, 10,000 items per snapshot, 200 items per page, 8 MiB
per serialized snapshot, 32 MiB of aggregate snapshot metadata, and 10,000 saved
decision rows including stale history. A transaction exceeding a limit rolls
back. There is no automatic pruning policy. Start real review in a separate private
data directory; the bounded pilot stops at these caps. Retention and owner-managed
removal remain necessary before expanding to broad inventories.

The catalog opens and closes SQLite connections per operation. Committed
transactions are tested by reopening it. These tests do not establish power-loss
durability or a production backup/restore procedure. Reopening an intact catalog
is not evidence of a full provider scan resuming halfway through pagination.

The opt-in local owner review interface below now uses this catalog. The core
remains metadata-only and stores no provider credentials, copying jobs or automatic
Paperless processing. The optional read-only Nextcloud adapter below adds bounded
folder reads and explicit previews. Incremental inventory, other providers,
a transfer queue and real-provider acceptance remain separate work. A
selection manifest is an instruction for later work, not evidence that a file
has been transferred.

## Local import review

The review interface is opt-in. From the repository root, start an isolated demo:

```powershell
.\.venv\Scripts\python.exe -I -m universal_inbox --import-review --import-demo --data-dir .work\import-review-demo
```

The command opens the local interface when run by the operator. Automated tests
use `--no-browser` and temporary data directories. `--import-demo` requires
`--import-review`; it supplies synthetic project fixtures and does not connect to
Nextcloud, Paperless, Dropbox or Google Drive. The ordinary data directory and
existing desktop launcher are not changed by the command above.

In **Import**, choose a test source or select a folder. Inspect its hierarchy,
filter files and open previews. Select files or a folder and choose **Übernehmen**,
**Überspringen** or **Später**. A folder/batch choice saves
individual file decisions; a later single-file choice overrides that file's
decision. The interface reports saving, saved and failed states. Its one-step
undo applies to the most recent successful change in the open interface, not
to a persistent version history.

Whole-folder drops anywhere in the Inbox and the folder picker open import
review. A drop containing both a directory and loose files reviews the entire
selection. A new drop creates a new review source. Explicitly reselect a current
local folder to restore previews or refresh its inventory. Incomplete traversal,
limits, unsupported directory reading and unavailable review do not fall back
to uploading the folder's files. Loose single or multiple files retain their
normal upload behavior.

This stage stores normalized metadata and decisions in the private local
catalog. It does not copy reviewed files, enqueue Paperless, modify a source,
or start a transfer. Planned target paths and collision warnings describe the
selection. They do not prove that a destination file exists. Native documents
with unavailable download/export support remain reviewable without pretending
that they can be transferred.

Local folder previews use the browser's explicitly selected File objects only
when requested. File contents and absolute desktop paths are not sent to the
catalog. File references and preview URLs are not persisted: after reloading,
reselect the folder to view its files again. Synthetic fixture previews remain
available from their fixed owner-only endpoint. Stored choices survive reload
and reopening the application with the same data directory.

Folder revisions at this stage use relative path, reported byte length and
last-modified time. This is a metadata identity, not a content digest: changed
bytes with unchanged metadata cannot yet be detected. Any future transfer must
read, hash and verify its actual contents before claiming success or equality.
Changed revisions invalidate old choices; stale views or concurrent selection
changes are rejected rather than silently overwritten.

The interface and endpoints use the existing private owner session. They are not
added to mobile/LAN route allowlists. Responsive headless browser tests are not
proof of installation, sharing or camera behavior on a physical Android phone.
Only the explicitly configured Nextcloud source below can be read. Other
providers, transfer jobs and live rollout remain separately gated.

If a browser cannot classify part of a drop, the selection is refused rather
than partially uploaded. Without a reliable directory-entry API, a zero-byte,
unknown-type File can be ambiguous with a directory placeholder. In that case
use the explicit file picker for an empty file or the folder picker for a folder.

## Read-only Nextcloud source

Start a separate local review process with an explicitly allowed source hostname:

```powershell
.\.venv\Scripts\python.exe -I -m universal_inbox --import-review --import-nextcloud-host old-cloud.example.com --data-dir .work\nextcloud-review
```

Replace the example hostname with the authorized source. This flag enables one
HTTPS hostname on port 443; it does not publish the Inbox or configure a target
cloud. The ordinary local data directory and existing desktop launcher need not
be changed. The feature is off without the flag.

In Import, enter the source account's login name and app password directly in
the local form. With two-factor authentication, use a Nextcloud app password
rather than the browser's one-time login code. An app password is a credential;
it does not itself give the client fewer server permissions. This adapter limits
its requests to GET and PROPFIND. It has no upload, move, rename, copy, delete,
property-write, token-creation or target-storage operation.

Credentials remain only in the running process. They are not saved in the
catalog, browser storage or configuration and are not echoed in API responses.
Disconnecting or restarting requires a new login; stored catalog decisions
remain. Cached sources are not presented as fresh authenticated provider state.
The implementation does not promise to securely zero Python string memory.

Open folders through the navigator. It requests one directory level when needed,
not an automatic crawl of the whole account. The server verifies the actual DAV
principal instead of guessing from the account's display name. Directory and
file identifiers are account and origin scoped. Navigation IDs belong to the
current login and cannot request arbitrary paths or URLs.

The explicit review action selects the **direct files** in the opened folder.
Subfolders remain separate; opening or reviewing a parent does not silently
include an unvisited subtree. Source and navigator pages are limited to 200
entries. Batch decisions refer to the currently displayed files, with all-scope
counts shown separately. Browsing alone does not consume durable catalog slots.
Complete folder reviews remain subject to the catalog's 10,000-item, 8 MiB
snapshot and 32-source limits. A response or listing exceeding a limit fails
visibly rather than publishing a truncated successful inventory.

Clicking an individual file may read its bytes for a bounded local preview.
This is viewing, not migration: it does not publish the file in the Inbox or a
target Nextcloud and does not enqueue Paperless. Previews are not proactively
downloaded. Remote PDF and raster-image previews are limited to 8 MiB, text to
128 KiB; a known size and strong ETag are required. Other formats remain visible
without a preview. Conditional reads bind the preview to the recorded revision/ETag;
changed, inaccessible, too-large or unverifiable files explain why a preview
cannot be displayed. No preview body or app password is written to the catalog.

This is a point-in-time review, with no background account monitoring. Reopening
a folder refreshes its direct listing; changing pages keeps that complete listing.
A folder response permits at most 10,000 direct entries, including subfolders.
Saved metadata is not proof that the remote file still exists unchanged; any later
transfer must verify the source revision again.

Selection still means a plan, not a completed transfer. Authentication failures,
rights loss, incomplete listings and changed revisions remain distinct from a
successful empty folder. Re-login to another account cannot reuse the first
account's reviewed identities or selections.

Sources: [Nextcloud WebDAV basics](https://docs.nextcloud.com/server/stable/developer_manual/client_apis/WebDAV/basic.html)
and [current-user-principal](https://www.rfc-editor.org/rfc/rfc5397).
The source adapter uses the documented DAV protocol; it does not bundle Nextcloud
implementation code. Tests use synthetic responses and an injected mock transport.
They do not establish compatibility with every hosted Nextcloud configuration.

## Existing local data folders

For a local Nextcloud copy, use the filesystem source instead of a WebDAV login:

```powershell
.\.venv\Scripts\python.exe -I -m universal_inbox --import-review --import-local-root "D:\Importquelle" --data-dir .work\local-review
```

The configured root remains the source. No Nextcloud login or server is needed.
Keep the review data directory outside the source tree; startup rejects overlapping
locations. There are no personal default roots in the product.

Import opens one directory level when you request it and shows its direct files
and subfolders. It does not scan the whole tree or start uploads. Review direct
files explicitly, then save per-file choices or a batch on the current page.
The normal browser folder picker remains useful for small selections; it is
still bounded to 1,500 files. The fixed-root navigator is intended for a large
local collection whose individual folders can be reviewed separately.

Each directory permits up to 10,000 direct files and 10,000 child folders,
with at most 20,000 entries examined, including excluded entries. Navigation and
file pages contain up to 200 rows. Complete snapshots also have the existing
8 MiB metadata limit. The root navigator does not turn a collection spanning
many directories into one flat shelf or one automatic recursive import.

Local scope IDs bind the configured root's filesystem identity. Clients receive
opaque navigation IDs and cannot submit another absolute path. Links and reparse
points are not traversed. Sync journals and their sidecars are operational
metadata, not import documents. Exclusions and incomplete or inaccessible listings
are reported; an incomplete result is not published as a complete selection.

If a single entry cannot be examined, a verified partial folder list may still
provide navigation to readable child folders, together with an aggregate unreadable
count. Its direct-file snapshot and review action remain unavailable. The adapter
does not change permissions. Whole-directory or post-scan verification failures
remain closed; they do not provide a guessed successful empty listing.

A preview reads only the chosen file, with bounded size and identity/version
checks. File bytes are not stored in the review catalog. Metadata revisions are
not a content digest, so later transfers must read and verify bytes again.
Choices survive reopening; source metadata must be explicitly read again after
restarting. This is point-in-time review rather than background monitoring.

The source adapter never writes, moves or deletes source files, modifies sync
settings, or sends them to Paperless or another cloud. The local owner-session
boundary applies; this does not expose arbitrary server folders to mobile clients.
