# Automatic photo capture dates

This optional Debian worker keeps Nextcloud Photos and Memories aligned for one configured account. It uses rootless Podman and the existing Nextcloud container.

Every five minutes after the preceding run finishes, it discovers files in configured photo folders, asks Memories to index new or changed files, and saves the resulting capture dates through Nextcloud's metadata API. The initial run starts shortly after timer activation.

Photo contents stay in their existing storage. Capture dates come from the EXIF metadata already extracted by Memories. Files without a usable capture date are counted separately in the run receipt.

Install worker.py, sync.php, and a private settings.json under ~/.local/share/universal-inbox/photo-dates/. The settings contain a user ID and a list of folders, such as Photos and InstantUpload. Configure folders that exist.

Keep settings and receipts readable by the Podman service account. Install the supplied user service and timer under ~/.config/systemd/user/, then enable inbox-photo-dates.timer. The account's user manager must run after boot, as required by the existing rootless Podman deployment.

The private last-run.json records completion, updated dates, verified dates, and files without a capture date. Failed runs report a fixed phase without exposing filenames, credentials, or provider responses. The next timer activation retries the work.

The worker also registers newly unpacked files in the configured folders. Publish a complete extracted directory before the next scan, or write individual files to a temporary suffix and rename them after extraction.

Rollback consists of disabling the timer and restoring the previous worker and unit files, if any. The worker uses Nextcloud's existing metadata interfaces and preserves the photo files.
