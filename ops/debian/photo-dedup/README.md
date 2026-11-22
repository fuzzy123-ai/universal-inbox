# Automatic photo duplicate protection

Optional single-account Debian worker for a rootless Podman Nextcloud deployment.
It is independent of the Inbox web interface. The operator explicitly selects the
camera folder; the other managed scope is `Photos`. Other users, external mounts,
documents and visually similar but byte-different photographs are not deduplicated.

## Behavior

The five-minute timer first runs the existing capture-date worker. That registers
unpacked files and updates Photos and Memories. This worker builds a SHA-256 index
of new or changed photos, reuses unchanged entries, and requires a stable observation
of at least 60 seconds. A photo may therefore remain duplicated until a later run.
Partial uploads are never candidates. It prefers the camera folder, then the older
Nextcloud file ID. A direct/ancestor share, Photos album membership, favorite or
assigned tag makes a duplicate a review case. Keepers retain their path and file ID.

Before removing a duplicate through Nextcloud's normal File API, the worker locks
the source for reading and the keeper exclusively, rechecks both contents, writes a verified private backup and
records its recovery metadata. A scoped filesystem pre-delete hook hands the source's shared lock to Nextcloud's own delete operation after its shared lock is held; a missing hook fails the native lock upgrade without deleting the source. The private quarantine is outside the user's files
tree, under their Nextcloud data directory, so it is not a second gallery copy.
No global trash-bin retention or other user's files are changed. Quarantined bytes
still consume disk until expiry. Existing storage backups remain independently retained.

The recovery deadline starts after successful removal, never earlier than 86,400
seconds. Purging happens on the next successful timer run after that deadline, and
only if the retained keeper still has the same content. If the keeper changed or
disappeared, the backup is held for review. Recovery protects the returned file from
immediate automatic deduplication. A user can deliberately keep such a restored copy.

## Operations

Install `worker.py`, `core.php`, `entry.php` and private `settings.json` under
`~/.local/share/universal-inbox/photo-dedup/`. The settings have exactly `user` and
`camera`. Install the two user units under `~/.config/systemd/user/`, then enable
`inbox-photo-dedup.timer`. Rootless Podman and the existing
`inbox-photo-dates.service` must be available and the user's manager must linger.

The worker emits only fixed-schema aggregate diagnostics. Detailed private history
is stored in `.inbox-photo-dedup/events.jsonl` next to that user's `files` directory.
Each quarantine record has an opaque token, original relative path, keeper ID,
content hash and recovery deadline. These paths and hashes are never public logs.

On Debian, with the Podman service account:

```
python3 ~/.local/share/universal-inbox/photo-dedup/worker.py list
python3 ~/.local/share/universal-inbox/photo-dedup/worker.py restore TOKEN
python3 ~/.local/share/universal-inbox/photo-dedup/worker.py import 'Photos/archive.zip' 'Photos/Imported'
```

Recovery tokens are retrieved by the administrator from the private history. A
recovery menu in the Inbox frontend is not included in this optional backend worker.
If the original filename is occupied, recovery chooses a distinct filename.

The import command validates ZIP entry paths, symlinks, encryption, counts and size
limits. Each image is streamed into private staging and CRC-checked and hashed.
Identical existing contents and repeated ZIP contents are skipped before publishing
to Photos. Unique images are created through Nextcloud. The ZIP is kept. Arbitrary
ZIP files are not automatically unpacked. Photos extracted by other tools are
discovered and deduplicated by the timer after they are registered and stable.
Camera uploads finish normally before their content can be compared server-side;
this does not avoid transmission of bytes from an unchanged third-party camera app.

## Verification and rollback

Use isolated synthetic images to exercise native file creation, raw ZIP extraction,
pre-publication archive skipping, camera preference, protected favorites, recovery,
and keeper validation at expiry. Only fixture records may be aged for an expiry
test. Never backdate real recovery records. A simulated expiry is not evidence of a
real-time 24-hour wait or an upload from a physical Android device.

Disable `inbox-photo-dedup.timer` to stop future deduplication and purging. Keep the
runtime code, private index, quarantine and history for recovery. The existing date
worker can continue. Do not delete the quarantine to roll back the service.

Implementation uses Nextcloud public Files, Lock, Tag and event interfaces and
read-only application queries for shares and Photos album membership. No third-party
implementation source or assets are bundled. The host/container identity is supplied
by deployment, not by personal credentials in these source files.
