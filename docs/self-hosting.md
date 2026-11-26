# Self-hosting Universal Inbox

The connections view identifies service credentials separately from personal browser logins. Paperless reads only `user.username` from `GET /api/ui_settings/`. A denied response does not trigger a user enumeration or a permission grant. For a socket deployment with deliberately restricted service permissions, the operator may place a private `account-identity.json` beside `paperless.sock`. It must be a regular owner-only file with exactly `username` and `token_sha256`, populated from a trusted token-owner lookup. Its binding is compared internally with the loaded service token; a different token invalidates the name. Do not log or publish the sidecar. Authentication failures still show an unavailable identity. This is display metadata, not an account or permission change.

The application has three entry points. The default command opens a single-user session on loopback. A private HTTPS listener accepts Android uploads in a trusted LAN. A separate authenticated Unix socket can serve the Android app through a protected Cloudflare tunnel in a rootless Podman deployment. Keep the main owner API on loopback in all cases.

## Private Podman deployment on Debian

Install rootless Podman and systemd Quadlet support on a Linux host, then run the build from the repository root.

```sh
podman build -t localhost/ui-pilot-inbox:0.1.0 -f ops/debian/Containerfile .
```

Copy these files to `~/.config/containers/systemd/` for the dedicated service user.

- `ops/debian/quadlet/ui-pilot-inbox.network`
- `ops/debian/quadlet/ui-pilot-inbox.pod`
- `ops/debian/quadlet/ui-pilot-inbox.container`

Create the data volume, start the generated service, and check the health endpoint.

```sh
podman volume create ui-pilot-inbox-data
systemctl --user daemon-reload
systemctl --user start ui-pilot-inbox.service
curl --fail http://127.0.0.1:18765/api/health
```

The pod publishes `127.0.0.1:18765` on the host. To reach the owner interface from another computer, forward this port through a trusted SSH session. The running container writes a private launch descriptor to `/run/inbox/session.json`. The owner login uses the startup token in that descriptor. Open the forwarded origin with the token as a URL fragment `#token=â€¦` in your own browser. Keep the descriptor inside the private management path and out of logs, screenshots and terminal transcripts. The token changes with each service restart.

For unattended startup, add `[Install]` with `WantedBy=default.target` to the container Quadlet and configure the systemd user manager to remain available after logout. Test a reboot on the target system. The Podman recipe has no default mobile access or provider credentials.

## Android on a trusted LAN

Use a private IP and subnet for the server, a DNS name resolvable by the phone, and a TLS certificate trusted by the phone. Choose a separate Inbox data directory and create the password record through the interactive prompt.

```sh
install -d -m 0700 "$HOME/.config/universal-inbox"
.venv/bin/python -m universal_inbox --init-intranet-password "$HOME/.config/universal-inbox/intranet-password.json"
```

Replace the placeholder values with your server address, network, DNS name, and TLS files.

```sh
.venv/bin/python -m universal_inbox \
  --android-web-app --data-dir "$HOME/inbox-lan-data" \
  --intranet-bind "<private-server-ip>" --intranet-subnet "<private-network-cidr>" \
  --intranet-hostname "<inbox-dns-name>" \
  --intranet-cert "<certificate-chain-file>" --intranet-key "<private-key-file>" \
  --intranet-password-file "$HOME/.config/universal-inbox/intranet-password.json"
```

Open the HTTPS hostname on port 19443 and sign in. The local owner can issue a pairing code in **Verbindungen** for the supported LAN mode. Install on Android in a normal Chromium browser for sharing to the app. Check the exact device and browser before assuming share-menu support.

## Android with Cloudflare Access

This is an advanced setup for the Podman process. Create an Access application for your mobile hostname using a narrowly scoped Allow policy and enable verification at the tunnel connector. Configure its origin to the dedicated `unix:` mobile socket path on the tunnel host. Keep the mobile origin separate from the owner loopback port.

The Inbox arguments are `--android-web-app`, `--pod-mobile-hostname`, `--pod-mobile-access-team`, `--pod-mobile-access-audience`, and `--pod-mobile-access-keys`. Set the pod to mount a private `/run/inbox-mobile` directory that the process owns with mode `0700`. The private socket is `/run/inbox-mobile/mobile.sock`; the tunnel process needs access to its corresponding host socket. Supply the Access team slug, the application's AUD, and a current local JWKS snapshot from the Access teamâ€™s `/cdn-cgi/access/certs` endpoint. Refresh the snapshot atomically from the documented team endpoint. Confirm that authentication checks at the tunnel and app enforce the same audience. With Access verified by the app, mobile use does not need a separate pairing-code exchange.

Test the unauthenticated redirect or rejection, authenticated app launch, install on Android, and a synthetic share with the expected history item. A redirect proves that the Access edge responds. Successful access to the app behind it proves that the tunnel and the app respond.

## Serve the approved app download

Prepare the catalogue using the [release instructions](releasing.md#download-catalogue). Keep the canonical tree in a dedicated directory owned by the trusted operator. For Debian, mount it read-only in the Inbox container, for example as `/run/inbox-downloads`. Keep the backing files immutable during service. The operator alone may change the backing directory during a release operation. Do not serve it directly from a proxy or generic file server.

The normal Inbox command accepts these two arguments together.

```sh
--downloads-dir /run/inbox-downloads \
--downloads-manifest-sha256 APPROVED_MANIFEST_SHA256
```

Obtain the lowercase 64-character digest from the separately approved build receipt. `/downloads/latest.json` and the exact `/downloads/versions/VERSION/` artifact URLs use the same Cloudflare Access or intranet session as the web app. On loopback they follow the static app asset policy. With both flags omitted, or when the catalogue is unavailable or stale, the Windows option shows that there is no download. After promotion or rollback, restart with the corresponding manifest digest and verify the authenticated catalogue and the downloaded EXE checksum. Confirm that an unauthenticated request is rejected on the protected ingress.

**App herunterladen** also shows Android installation. When the browser offers an install prompt, users confirm it in the browser. Otherwise the menu explains how to find the browser's installation option when available. Check install and sharing on the target Android device.

## Nextcloud and Paperless-ngx

Use dedicated limited accounts. Personal sign-in and Windows or phone sync are configured separately in each provider. There are two connector modes.

| Mode | Setup |
| --- | --- |
| Loopback services | Start the normal Inbox with one or both of `--local-nextcloud-port PORT` and `--local-paperless-port PORT`. These endpoints must already be reachable at `127.0.0.1` on the same machine, possibly via a private SSH forward. Use **Verbindungen** to enter and test the service credentials, and enable the desired mode. Use `--local-nextcloud-folder NAME` to pre-approve a different shared folder. |
| Server-managed Podman services | Mount narrowly scoped local proxy sockets and private credential files. Start with `--nextcloud-link`, `--paperless-link`, or both. Add `--paperless-auto` to archive eligible new items automatically; otherwise the owner initiates archival. This action applies to new accepted items, so review older items explicitly. |

In server-managed mode mount the socket and credential file for each enabled connector.

| Connector | Unix socket in the Inbox container | Private file in the Inbox container |
| --- | --- | --- |
| Nextcloud | `/run/nextcloud-link/nextcloud.sock` | `/run/secrets/ui-pilot-nextcloud-dav`, a JSON object with `username` and `app_password` |
| Paperless | `/run/paperless-link/paperless.sock` | `/run/secrets/ui-pilot-paperless-token`, a plain ASCII API token |

Grant the service process read access to only its actual secret file and restrict group and other permissions. The code verifies the file owner and mode. Forward each private socket to the corresponding service HTTP endpoint. A supervised Unix socket proxy can provide this boundary. Validate the endpoint, credentials, and permissions before enabling any automatic delivery.

Share a folder named **Universal Inbox** with the Nextcloud service account for reading and creating files. Run a connector check that can create and read back a synthetic test file if write testing is enabled. The Inbox uses WebDAV to create names containing the Inbox item ID and checks the stored bytes before reporting success.

Grant the Paperless account the ability to create and read its imported documents and read tags needed by the picker. Verify which users can view the imported documents in Paperless using its own sharing facilities. The Inbox filters by supported suffix, excludes dangerous file families, and limits files sent to Paperless to 50 MiB. Office conversion and OCR depend on the Paperless configuration. The optional example Quadlets provide separate PostgreSQL, Valkey, Tika and Gotenberg services. Set all necessary Podman secrets and obtain the images before starting those examples. Use [Paperless-ngx setup](https://docs.paperless-ngx.com/setup/) for supported deployment and worker options.

On a new setup, upload a synthetic PDF and an Office file. Verify the first status in the Inbox, the copy in Nextcloud and the document in Paperless, including the original download. Review the file detail panel on failure.

## Backups and updates

Use an isolated backup account or backup service. Stop writes or use a consistent SQLite backup to capture the catalogue and its originals together. Back up the Nextcloud and Paperless stores and databases according to their own restore procedures. Keep credentials and recovery keys out of Git and regular logs, and handle them as sensitive backup material.

Before replacing an image, check that a backup can restore into a temporary location. After an update, check local health, the owner session, an Android test upload when enabled, and an end-to-end connector transfer. See [storage and ownership](architecture.md).


### Desktop browser and mobile views behind Access

The owner-only desktop web mode is opt-in. Add `--cloudflare-desktop-owner`
only alongside the existing dedicated Podman socket and validated Cloudflare
Access team, audience and JWKS options. Startup rejects this flag without
Cloudflare Access. **Before enabling it, restrict the Access application policy
to the Inbox owner. Every identity admitted by that policy receives this owner
web capability; this flag does not add per-user roles.** Do not enable it for a
shared upload-only application or a service-token policy.

The root page chooses the existing desktop or mobile interface. Desktop browsers,
including narrow desktop windows, open `/desktop/`; phones (including their installed web apps)
open `/android/`. The links on each view allow switching presentation. Neither
screen size, user agent nor selecting a view grants access. Each request still
requires a verified Access assertion. The local Electron interface and its
loopback authorization are unchanged.

Desktop web supports files, upload progress, previews, search, rules, service
status and bounded service-access checks. Browser-selected folder review uses
only local-file metadata and saved choices; binary transfer remains explicit.
Server filesystem and remote-provider import sources are excluded, including
when their source IDs are already known. Watchdog folder monitoring requires
the Windows app. Service credentials and connection administration remain on
the local owner/server boundary. Existing mobile scan, share, queue and history
routes remain available and installation starts through the same authenticated device selector.

No loopback bearer is embedded in the desktop page or sent by its JavaScript.
The browser uses its existing Access session; mutations require the exact Origin
and same-origin Fetch Metadata. Upload authorization is checked again before
committing the file. Keep the default upload-only mode when owner-only policy
is not appropriate.


## Personal Paperless browser login

The API transport and the address a person opens in a browser are separate settings. `--paperless-login-url https://archive.example.test/` selects the personal sign-in page without changing the Paperless API destination, credentials or permissions. Use this flag with `--paperless-link` or an explicitly approved `--local-paperless-port`.

For a local endpoint, for example `--local-paperless-port 18888`, the default browser link follows that approved port. A server-managed service derives its fallback from its actual base URL. For a Unix-socket deployment the virtual loopback base may not be reachable from another computer: configure the real HTTPS browser address explicitly, or use the corresponding private SSH forward.

HTTPS is allowed. Plain HTTP is accepted only for the literal address `127.0.0.1` with a valid port. User information, queries, fragments, whitespace, control characters and backslashes are rejected. The Electron app opens only an exact validated address returned by the authenticated Inbox connection API, in the system browser. It never forwards the service API token to that browser. A personal login may still be needed if the browser has no session; this setting is not SSO.
