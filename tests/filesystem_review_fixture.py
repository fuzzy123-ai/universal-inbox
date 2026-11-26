"""Run the real Inbox CLI with an isolated synthetic local source."""

from argparse import ArgumentParser
from contextlib import ExitStack
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from universal_inbox import __main__ as cli
from universal_inbox import import_filesystem as filesystem
from universal_inbox.import_review import _demo_pdf


ARCHIVE_FILES = 1601
FOLDER_LIST_SIZE = 201
PARTIAL_FOLDER = "Teilweise lesbar"
UNREADABLE_ENTRY = "Nicht geprüft.txt"
MARKER = b"Synthetic filesystem review fixture.\n"
METRIC_KEYS = ("list", "nested_list", "preview", "content_open")


def text_bytes(number):
    return f"Synthetischer lokaler Text {number:04}.\n".encode()


def create_source(root):
    marker = root / ".sync_fixture.db"
    if root.exists() and any(root.iterdir()):
        if root.is_symlink() or marker.is_symlink() or not marker.is_file() or marker.read_bytes() != MARKER:
            raise ValueError("synthetic fixture directory required")
        return
    root.mkdir(parents=True, exist_ok=True)
    for parts in ("Archiv/Unterordner", "Leer", "Ohne Zugriff", "Ordnerliste", PARTIAL_FOLDER):
        (root / parts).mkdir(parents=True)
    (root / "Kurzanleitung.txt").write_bytes(b"Synthetische lokale Anleitung.\n")
    for number in range(1, ARCHIVE_FILES + 1):
        (root / "Archiv" / f"Datei {number:04}.txt").write_bytes(text_bytes(number))
    (root / "Archiv" / "Vorschau.pdf").write_bytes(_demo_pdf())
    (root / "Archiv" / "Unterordner" / "Ungesehen.txt").write_bytes(b"Synthetische Datei im Unterordner.\n")
    for number in range(1, FOLDER_LIST_SIZE + 1):
        (root / "Ordnerliste" / f"Ordner {number:04}").mkdir()
        (root / PARTIAL_FOLDER / f"Teilordner {number:04}").mkdir()
    partial = root / PARTIAL_FOLDER
    (partial / "Lesbar.txt").write_bytes(b"Synthetic direct file.\n")
    (partial / UNREADABLE_ENTRY).write_bytes(b"Synthetic unavailable entry.\n")
    (partial / ".sync_partial.db").write_bytes(b"Synthetic operational metadata.\n")
    (partial / f"Teilordner {FOLDER_LIST_SIZE:04}" / "Nachweis.txt").write_bytes(b"Synthetic child file.\n")
    (root / ".sync_fixture.db-wal").write_bytes(b"Synthetic sync sidecar.\n")
    marker.write_bytes(MARKER)


def install_fixture(metrics_file, cleanup):
    counts = dict.fromkeys(METRIC_KEYS, 0)
    if metrics_file is not None and metrics_file.is_file():
        saved = json.loads(metrics_file.read_text(encoding="utf-8"))
        counts.update({key: saved.get(key, 0) for key in METRIC_KEYS})

    def flush_metrics():
        if metrics_file is not None:
            staged = metrics_file.with_name(metrics_file.name + ".part")
            staged.write_text(json.dumps(counts, separators=(",", ":")), encoding="utf-8")
            staged.replace(metrics_file)

    flush_metrics()

    class Fixture(filesystem.FilesystemImport):
        def list_folder(self, folder):
            counts["list"] += 1
            if len(folder.parts) > 1:
                counts["nested_list"] += 1
            flush_metrics()
            return super().list_folder(folder)

        def _scan(self, directory, folder, end):
            if folder.parts == ("Ohne Zugriff",):
                raise PermissionError()
            return super()._scan(directory, folder, end)

        def preview(self, folder, item):
            counts["preview"] += 1
            try:
                return super().preview(folder, item)
            finally:
                # The atomic metric write can share ancestors with the
                # source. Wait until the adapter releases its Windows pins.
                flush_metrics()

    native = filesystem._NATIVE
    open_data = native.data_file
    stat_entry = native.stat
    original_data = vars(native)["data_file"]
    original_stat = vars(native)["stat"]

    def measured_data_file(*args):
        handle = open_data(*args)
        counts["content_open"] += 1
        return handle

    def stat_partially_readable(directory, name):
        if directory.path.name == PARTIAL_FOLDER and name == UNREADABLE_ENTRY:
            raise PermissionError()
        return stat_entry(directory, name)

    native.data_file = staticmethod(measured_data_file)
    native.stat = staticmethod(stat_partially_readable)
    cleanup.callback(setattr, native, "data_file", original_data)
    cleanup.callback(setattr, native, "stat", original_stat)
    cleanup.callback(setattr, cli, "FilesystemImport", cli.FilesystemImport)
    cli.FilesystemImport = Fixture


def main():
    parser = ArgumentParser(add_help=False)
    parser.add_argument("--source-dir", type=Path)
    parser.add_argument("--metrics-file", type=Path)
    args, options = parser.parse_known_args()
    with ExitStack() as cleanup:
        source = args.source_dir
        if source is None:
            source = Path(cleanup.enter_context(TemporaryDirectory())) / "Lokale Nextcloud"
        if args.metrics_file is not None and args.metrics_file.absolute().is_relative_to(source.absolute()):
            raise ValueError("fixture metrics must be outside the source")
        create_source(source)
        install_fixture(args.metrics_file, cleanup)
        cleanup.callback(setattr, sys, "argv", sys.argv)
        sys.argv = [sys.argv[0], *options, "--import-review", "--import-local-root", str(source), "--no-browser"]
        return cli.main()


if __name__ == "__main__":
    raise SystemExit(main())
