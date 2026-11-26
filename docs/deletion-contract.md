# Delayed deletion across connected services

## Availability and authorization

`GET /api/items/{id}/deletion` reports owner-only readiness. A separately installed
private Unix-socket broker provides native provider adapters. `--deletion-link`
is accepted only in the owner-only Podman deployment with both provider links.
Without this installation, scheduling stays disabled. Browser settings and
environment variables cannot enable destructive privileges. Inbox receives no
administrator credentials or general provider DELETE permission.

The broker checks the Unix peer UID, private directories, exact provider images
and helper hashes. It obtains the canonical item and provider receipts itself
from the fixed Inbox catalog. Caller-supplied file paths or document IDs are
never authority. Purge additionally requires the exact persisted request ID,
state `purging`, real UTC deadline reached, and the corresponding durable target
intent. Its private configuration and receipts live in a dedicated Podman volume
covered by the existing volume backup scope.

## Grace period and recovery

A request in the existing Inbox SQLite database expires exactly 86,400 seconds
later. During that period no provider file is moved or deleted. The item leaves
ordinary Inbox lists and Android receipt lookup; the owner queue preserves the
filename, target status, deadline and undo action. The original stays readable
by the owner. Undo is an atomic transition allowed only while pending and
`now < delete_after`. It resumes existing job eligibility without duplicate work.

Complete analysis, transfer, archive, readback and duplicate-receive operations
use the same item admission. Scheduling requires exclusive admission. Store's
OS owner lock excludes other Store processes; shutdown drains admitted work.
Stale scheduler rows, absent items and already deleted receipt aliases cannot
recreate work. Expiry rechecks request generation, fresh time and backoff after
admission and requires a successful pending-to-purging compare-and-swap.

## Exact provider bindings

Bindings are immutable and can only be enrolled by the trusted adapter. They
contain the item, provider instance, owner, container, stable object ID, revision,
size and digest. Existing bindings are never silently refreshed.

For Nextcloud, `managed_for_item` means the owner's exact verified copy in the
pinned native Inbox folder at the generated item-UUID name. It does not falsely
claim all legacy copies were created by Inbox. The broker verifies the effective
mount and accepted, unexpired direct READ|CREATE share, native owner storage,
file ID/ETag/bytes, earlier observations and no outside leaf share or recoverable
version/trash. Former recipients' known matching trash blocks the operation;
their data is never deleted. A name, digest or active-path 404 alone cannot pass.
The owner's explicit confirmation authorizes this particular managed copy.

For Paperless, `created_for_item` requires the original captured POST task UUID,
unique successful API consume result, expected service owner, exact active
standalone root and original size/digest. The configured personal reader's exact
view grant is allowed. Outside writers, group grants, notes, versions, share
links, bundles, document links and competing Inbox references block deletion.
Legacy records can enroll only when this complete authoritative proof passes.

Native helpers are pinned to Nextcloud 33.0.5.1 and Paperless 3.4.2. The host-owner
installation and explicit Inbox request provide authority. The service share is
checked on every native invocation and defensively before unlink; an already
admitted native operation is not advertised as instantly cancellable by share
revocation.

## Purge, absence and cleanup

Adapter `check(binding)` verifies current identity, revision and scope.
`purge(binding, operation_id)` must itself enforce the exact binding atomically
and be idempotent. `absent(binding, operation_id)` proves permanent authoritative
absence, including provider trash, media, document lineage and index. A successful
HTTP response or path 404 is not proof.

The coordinator persists target intent before effects and reuses its operation
ID after crashes or uncertain responses. Once intent exists, conditional native
purge can resume after a committed Paperless row deletion without requiring the
missing row to pass a new live-object check. Per-target state is durable. Bounded
backoff prevents failed requests starving later work. Raw provider errors are
never exposed; only fixed reason codes cross the API.

After all targets are absent, every absence proof is rechecked. The generated
Inbox original is verified, an unlink intent is committed, the original is
unlinked and its directory synced. Catalog cleanup then explicitly removes the
item, OCR text, intake notes, provider records and Android aliases. SQLite
secure-delete is enabled; this is logical deletion, not forensic media erasure.

Private broker snapshots and proofs use atomic no-replace publication. After
provider completion and independent authoritative catalog absence, bounded GC
removes its snapshots, operation/completion receipts and item locks. This resumes
after restart. Errors never count as catalog absence. Native provider task and
activity history follows provider retention; Paperless consume-task provenance
remains available for retry until that native history expires. Existing backups
retain their established policy. Source/import folders, manual copies and backup
snapshots are not deletion targets. No content-hash tombstone is kept after
completed cleanup; a later explicit upload of the same bytes is new intake.

## Owner API

- `GET /api/deletions?limit=100&offset=0`: bounded queue and total; no unknown or
  duplicate query keys.
- `POST /api/items/{id}/deletion`: exact JSON `{ "confirm": true }`.
- `POST /api/items/{id}/deletion/restore`: exact JSON `{}`.

Commands use existing owner authorization and origin protections, exact JSON
content type, unique keys and a 4 KiB body limit. Mobile/paired devices gain no
deletion permission. Bindings, provider paths, task IDs and credentials do not
cross these APIs.

## Acceptance

Local tests cover exact deadline, undo, restart, in-flight work, stale generation,
duplicate intake, unknown/shared targets, drift, retry fairness, orphan prevention,
metadata cleanup, strict parsing and owner/mobile boundaries. Native execution
requires exact-image synthetic acceptance of positive deletion, undo, restart,
negative holds and permanent absence. The presence of code or unit tests alone
is not production verification. Never exercise these checks on personal files.
