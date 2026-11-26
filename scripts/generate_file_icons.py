"""Original neutral file-type badges for Universal Inbox (AGPL-3.0-or-later)."""
from pathlib import Path
import argparse

ICON_NAMES = ('7z', 'avi', 'blank', 'bmp', 'css', 'csv', 'doc', 'docx', 'dwg', 'dxf', 'eml', 'exe', 'flac', 'gif', 'gz', 'html', 'jpeg', 'jpg', 'js', 'json', 'mkv', 'mov', 'mp3', 'mp4', 'msg', 'ods', 'odt', 'ogg', 'pdf', 'png', 'ppt', 'pptx', 'psd', 'py', 'rar', 'step', 'stl', 'svg', 'tar', 'tif', 'tiff', 'txt', 'wav', 'webp', 'xls', 'xlsx', 'xml', 'zip')
ROOT = Path(__file__).resolve().parents[1] / "src/universal_inbox/web/file-icons"


def render_icon(name):
    if name not in ICON_NAMES:
        raise ValueError("Unknown file icon")
    label = "FILE" if name == "blank" else name.upper()
    color = "#526fc7"
    if name in {"jpg", "jpeg", "png", "gif", "bmp", "tiff", "tif", "webp", "svg", "ico"}:
        color = "#31806b"
    elif name in {"zip", "7z", "rar", "tar", "gz"}:
        color = "#946a30"
    elif name in {"mp3", "wav", "ogg", "mp4", "avi", "mov", "mkv"}:
        color = "#865ca0"
    elif name in {"stl", "obj", "dxf", "dwg", "step", "stp"}:
        color = "#397d94"
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 48 48">\n'
            f'  <path d="M9 4h20l10 10v30H9Z" fill="none" stroke="{color}" stroke-width="2" stroke-linejoin="round"/>\n'
            f'  <path d="M29 4v10h10" fill="none" stroke="{color}" stroke-width="2" stroke-linejoin="round"/>\n'
            f'  <rect x="4" y="24" width="40" height="15" rx="3" fill="{color}"/>\n'
            f'  <text x="24" y="34.5" text-anchor="middle" font-family="monospace" font-size="9" font-weight="700" fill="#ffffff">{label}</text>\n'
            '</svg>\n').encode("ascii")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Regenerate the original SVGs; default only checks.")
    options = parser.parse_args()
    for name in ICON_NAMES:
        target = ROOT / (name + ".svg")
        body = render_icon(name)
        if options.write:
            target.write_bytes(body)
        elif target.read_bytes() != body:
            raise SystemExit("File-type icon differs from the original generator")
    print(str(len(ICON_NAMES)) + " original file-type icons verified")


if __name__ == "__main__":
    main()
