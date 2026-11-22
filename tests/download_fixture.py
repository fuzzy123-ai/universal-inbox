"""Produce bounded synthetic bytes in the same format as the release publisher."""

from hashlib import sha256
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from release_catalog import AUDIT_KEYS, GATES, MANIFEST, SUMS, json_bytes, latest_record, names, sums_bytes


VERSION = "1.2.3"
WINDOWS_BYTES = b"synthetic Windows download\n"


def create_catalogue(root, version=VERSION):
    directory = root / "versions" / version
    directory.mkdir(parents=True, exist_ok=True)
    files = dict(zip(names(version)[:2], (WINDOWS_BYTES, b"opaque synthetic source download\n"), strict=True))

    def record(name, payload):
        return {"name": name, "size": len(payload), "sha256": sha256(payload).hexdigest()}

    artifacts = [record(name, payload) for name, payload in files.items()]
    files[SUMS] = sums_bytes(artifacts)
    artifacts.append(record(SUMS, files[SUMS]))
    manifest = {
        "schema_version": 1, "version": version, "source_commit": "a" * 40, "source_sha256": "b" * 64,
        "privacy_source_sha256": "b" * 64, "web_sha256": "c" * 64, "gates": dict.fromkeys(GATES, "passed"),
        "audit": dict.fromkeys(AUDIT_KEYS, 1), "artifacts": artifacts,
    }
    files[MANIFEST] = json_bytes(manifest)
    approval = sha256(files[MANIFEST]).hexdigest()
    latest = latest_record(manifest, approval)
    for name, data in files.items():
        (directory / name).write_bytes(data)
    (root / "latest.json").write_bytes(json_bytes(latest))
    return approval, latest, directory, files


if __name__ == "__main__":
    approval, *_ = create_catalogue(Path(sys.argv[1]))
    print(approval)
