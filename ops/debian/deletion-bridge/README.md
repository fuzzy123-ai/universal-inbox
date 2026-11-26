# Optional native deletion bridge

This is a Linux, rootless Podman host component for an owner-only Inbox. It is
not installed by the desktop application. Keep scheduling disabled until its
native acceptance checks pass. See [the deletion contract](../../../docs/deletion-contract.md)
for scope, retention, authorization and recovery guarantees.

The Inbox service account keeps its existing read/create rights. No broad
Nextcloud DELETE permission, Paperless administrator token, host shell API or
Podman socket is exposed to the Inbox container. The host owner installs these
three reviewed scripts and explicitly grants the private capability socket.
The broker uses native APIs in the two fixed provider containers, as their
application users, to delete only an independently attested Inbox-managed copy.

## Installation contract

1. Back up the Inbox catalog/originals, both providers and their databases.
   Verify the repository and restore each database into an isolated instance.
2. Record the exact current provider image IDs. These helpers support
   Nextcloud **33.0.5.1** and Paperless **3.4.2** only; any image change blocks
   operations until revalidated. Do not substitute mutable image tags.
3. Create the rootless Podman volume `ui-pilot-inbox-deletion`. Its private
   `_data` directory must be owned by the host user, mode `0700`, and covered
   by backups. Copy `broker.py`, `nextcloud.php` and `paperless.py` there as
   regular, non-shared files with mode `0400`. Keep runtime state outside
   source archives and never mount this volume into the Inbox.
4. Create private `settings.json`, mode `0600`, with exactly the keys below.
   Resolve scope using each helper's fixed `scope` operation, privately. Do not
   put real identities, scope records or helper responses in source or logs.
   Pin both helper SHA-256 values. `peer_uid` is the host UID corresponding to
   the Inbox process in the rootless user namespace.
5. Install the supplied user systemd service and socket. Their volume path
   assumes the standard rootless Podman storage location; validate it locally.
   Enable the socket under `sockets.target`. Its runtime directory is `0700`
   and socket `0600`. Test real systemd socket activation, including restart.
6. Add a read-only mount of `%t/ui-pilot-inbox-delete` at `/run/inbox-delete`
   in the Inbox Quadlet, with an ordering/requirement on the socket. Add
   `--deletion-link` to the existing owner-only CLI. Both provider links and
   `--cloudflare-desktop-owner` are required. Preserve all authentication and
   existing provider-link options. Restart only the dedicated Inbox Pod.
7. Verify an isolated synthetic positive deletion, undo before the deadline,
   persistence across restart, outside-reference rejection, partial committed
   Paperless recovery, permanent native absence and broker receipt cleanup.
   Advance only an isolated fixture deadline when testing expiry; never change
   the host clock or a personal document's deadline.

Configuration shape (all values are deployment-private):

```text
inbox_container: ui-pilot-inbox-app
images: exact image IDs keyed by ui-pilot-inbox-app, nextcloud-app,
        ui-pilot-paperless-app
helpers: nextcloud and paperless helper SHA-256 values
peer_uid: mapped host integer UID
scopes:
  nextcloud: version, instance, owner, service_uid, folder_id, storage_id
  paperless: version, instance, owner, reader
```

The broker accepts only `bind`, `check`, `absent` and `purge` with strict JSON
schemas over the Unix socket. It reads item identity, provider task receipts,
deadline and durable target intent from the fixed Inbox SQLite catalog itself.
No request can choose a provider path, native document ID, command or scope.
HTTP errors are deliberately generic. A blocked deletion retains the Inbox
original and retries with bounded backoff; investigate through a separately
reviewed, redacted diagnostic rather than printing raw provider output.

## Rollback and maintenance

Remove `--deletion-link` and its socket mount/dependency using the saved Inbox
Quadlet, then restart the Inbox Pod. Disable the socket and stop the broker.
Preserve the volume, pending requests and private receipts for recovery. Do not
discard receipts to bypass a failed identity check or blindly refresh bindings.
Restore consistent provider/catalog backups only through a reviewed recovery.

After a successful purge the broker garbage-collects private bindings and
completion receipts once the catalog row is independently absent. Native task
history, activity logs and backups retain their own policies. This does not
erase unrelated copies, import source folders, provider logs or backups and is
not forensic storage erasure. Never advertise a release as native-tested when
only mock adapters or local lifecycle unit tests have run.
