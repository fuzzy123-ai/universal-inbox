# Universal Inbox release candidate

This checkout is the independent product implementation. The maintainer keeps
private delivery planning and live evidence outside the public candidate; use
the active coordinator's scoped task and preserve that planning boundary.

- Do not add runtime dependencies on a sibling checkout, a private operations
  repository, a shared virtual environment, or its data directory.
- Keep originals immutable. Treat filenames, archives, provider responses and
  preview content as untrusted data. Never execute uploaded files.
- Preserve the owner/mobile authorization boundary. New import sources are off
  until explicitly configured. Local implementation does not grant provider
  access, deployment, credential migration, deletion or publication authority.
- Keep credentials, personal identifiers, provider inventories and production
  evidence out of source files, logs and public artifacts.
- Use this checkout's own virtual environment and synthetic temporary test data.
  Inspect current claims and preserve unrelated changes before editing.
- Keep existing licenses, source provenance and third-party notices accurate.
- Never modify Codex configuration, installation, runtime or sandbox resources.
