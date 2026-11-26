# Releasing Universal Inbox

The release workflow prepares a tested candidate. It does not publish a GitHub release, deploy a server, change DNS, or replace a running Inbox. Those actions need a separate operator decision.

A release has one version and one source revision. The Windows portable executable and the server/source archive travel together. Keep the exact archive that matches each executable; do not combine a new website with an older executable and describe them as the same release.

## Before the first release

A source archive does not contain Git author/committer metadata, but publishing a repository does. Review every reachable commit and tag as well as the files. Prepare publication from a reviewed clean history with an account handle and the account's GitHub no-reply address. Keep any private operations or CI history private. Rebuild releases from the exact clean publication commit; do not silently associate artifacts with a different exported history. Configure private vulnerability reporting before the public launch. Publication is always a separate explicit operator action.


- Review the complete source tree and Git history for personal information. Check commit names and email addresses, hostnames, screenshots, sample documents, logs, fixtures, configuration defaults, and binary assets. Automated pattern checks are assistance, not a privacy clearance.
- Commit only reviewed source files. Keep credentials, runtime data, private plans, local catalogues, backups, and release output outside version control. A dirty tree or an uncommitted project cannot become a release candidate.
- Set the same stable `MAJOR.MINOR.PATCH` version in `package.json`, `pyproject.toml`, `src/universal_inbox/__init__.py`, and both root version entries in `package-lock.json`. The release tag is `vMAJOR.MINOR.PATCH` at the exact source commit.
- Review dependencies and the bundled Electron, Python, font, decoder, and rendering licenses. Preserve `LICENSE`, `THIRD_PARTY_NOTICES.md`, and their referenced notices with redistributed source and binaries. Source availability obligations apply to the distributed version. The release gate checks notice presence and bundle inventory; a maintainer still needs to review license compatibility and obligations for changed dependencies.
- Use a clean Windows build environment with the project virtual environment and locked npm dependencies. Top-level Python pins do not make the entire build byte-for-byte reproducible. The executable is unsigned unless a separate signing process is configured.

## Candidate and approval

Run a read-only preflight from the checkout root using the activated project environment (Python 3.12 or newer). The CI workflow selects Python 3.12 explicitly:

```powershell
python scripts/release.py preflight --version 0.1.0
```

Once source identity and audit can be checked, the report includes `source_sha256`. After the human privacy review, repeat with `--privacy-source-sha256 REVIEWED_SOURCE_SHA256`. Missing approval, a mismatched version or tag, uncommitted files, and failed checks remain errors.

On the clean hosted Windows CI runner, the workflow invokes:

```powershell
python scripts/release.py build --version 0.1.0 --privacy-source-sha256 REVIEWED_SOURCE_SHA256 --output-dir EXISTING_EMPTY_OUTPUT_DIRECTORY
```

Build creates its own isolated virtual environment and output and returns `manifest_sha256` for the completed `candidate-0.1.0` directory. It builds the EXE afresh. The unpacked Electron check and the final portable EXE launch run on the hosted Windows CI machine. Local unit tests and preflight leave the desktop untouched.

Tests use synthetic data. Required gates include the complete Python and Node suites, browser regressions, the desktop and Android download controls, and two hosted Windows acceptance checks. CI first tests the unpacked Electron app, then launches the freshly wrapped portable EXE and checks the synthetic Inbox workflow and shutdown. The candidate uses the same bytes as the tested EXE. The PE header, checksum, and unpacked inventory checks also run. Before approving the manifest for distribution, review the distribution inventory and the remaining opaque content. A failed required gate blocks the candidate. Android hardware and the live Debian route still require their own acceptance.

The privacy acknowledgement refers to the digest of the complete tracked source, not a moving branch name. Recompute it after any source change. Source identifiers and checksums prove correspondence and detect accidental changes; they do not prove that an artifact came from a trusted publisher. Obtain the approved manifest digest through a trusted build/operator channel.

The candidate contains a versioned portable EXE, matching source archive, checksums, and a strict manifest binding them to source and successful gates. The scan reports text matches and opaque binary counts; resolve every match and review the uninspected binary inventory before approving distribution. Review generated artifacts as well as source. Keep candidate directories immutable after approval. Do not manually edit a manifest to turn a failed gate into a pass.

## Download catalogue

After separately approving the manifest digest from the trusted build output:

```powershell
python scripts/release.py promote-local --candidate-dir CANDIDATE_DIRECTORY --site-root DEDICATED_EXISTING_DIRECTORY --approved-manifest-sha256 APPROVED_MANIFEST_SHA256
```

To select a retained version explicitly:

```powershell
python scripts/release.py rollback-local --version 0.1.0 --site-root DEDICATED_EXISTING_DIRECTORY --approved-manifest-sha256 RETAINED_MANIFEST_SHA256
```

The site root corresponds to the `/downloads/` URL prefix. Both commands act only on that local catalogue; neither uploads files nor updates an existing server.

Use a dedicated, operator-owned directory for this catalogue. Do not point the publisher at a home directory, an existing application tree, a sync folder, or a directory writable by other users. Version directories are immutable. Publication copies and verifies the candidate, installs it without replacing a retained version, and verifies the installed bytes before atomically changing `latest.json`. Older versions stay on disk for explicit rollback. Failures before that pointer change leave the prior pointer in place. If a durability or lock-cleanup problem occurs after the pointer has changed, the CLI reports `committed-with-warning` with `pointer-committed` and a fixed `warnings` list. It exits zero because the version is already selected; investigate the warning before announcing the release. Do not assume an ordinary failed attempt or repeat it blindly.

Rollback rechecks the separately approved retained version. A damaged or missing current pointer or damaged current artifact must not prevent this explicit recovery. When the active version is valid, rollback selects a lower version. Normal promotion continues to reject an inconsistent catalogue and implicit downgrades. A checksum is not a digital signature.

A stale `.publish.lock` is never expired automatically. After an interrupted publisher, first confirm that no publisher remains active and investigate the catalogue; only the operator may remove an empty stale lock. Do not delete retained versions to clear it. Atomic selection and file flushing do not replace backups or a real power-loss recovery test.

The catalogue layout is:

```text
downloads/
  latest.json
  versions/
    VERSION/
      Universal-Inbox-VERSION-win-x64-portable.exe
      Universal-Inbox-VERSION-source.zip
      SHA256SUMS
      manifest.json
```

The optional download service exposes `GET` and `HEAD` for `/downloads/latest.json` and the four named files under `/downloads/versions/VERSION/` for the selected, pinned version. It verifies metadata and bytes against the approved manifest digest. Catalogue responses use `Cache-Control: no-store`. The versioned files include attachment filenames and content lengths. The Android share worker handles only the share submission and leaves these downloads to the authenticated server.

To enable the service, follow the [self-hosting instructions](self-hosting.md#serve-the-approved-app-download). Confirm the catalogue requires the deployed login and verify a fresh Windows download's checksum through the actual authenticated route before announcing it. Cloudflare, reverse proxy and Debian configuration require separate deployment actions.

## Optional GitHub Actions

`.github/workflows/release-candidate.yml` is manually dispatched and has read-only repository permissions. Official actions are pinned to commit identifiers. It can prepare a CI artifact after the same gates pass; it cannot create a public GitHub release, change the local download pointer, or deploy to a server.

Review workflow changes before running them. Never put credentials or personal data into workflow inputs. Artifact upload to GitHub occurs only when an operator actually runs the workflow; adding the file locally does not activate publication. Review the exact source and candidate again before any public upload.

## Separate follow-up work

Desktop/web feature parity, code signing, and automatic updates are separate work. Update the portable EXE by downloading a new tested version. Real Android installation and sharing, physical scanner use, live server operation, and recovery after power loss require their own acceptance checks.
