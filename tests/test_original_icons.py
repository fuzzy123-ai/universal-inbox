from hashlib import sha256
from pathlib import Path
import importlib.util
import json
import xml.etree.ElementTree as ET


def test_original_icon_inventory_is_reproducible_and_inert():
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("original_icons", root / "scripts/generate_file_icons.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    inventory = json.loads((root / "docs/source-provenance.json").read_text())["file_type_icons"]
    assert inventory["license"] == "AGPL-3.0-or-later"
    assert len(inventory["files"]) == len(module.ICON_NAMES) == 48
    for icon in inventory["files"]:
        data = (root / "src/universal_inbox/web/file-icons" / (icon["name"] + ".svg")).read_bytes()
        assert data == module.render_icon(icon["name"])
        assert sha256(data).hexdigest() == icon["sha256"] and len(data) == icon["size"]
        for element in ET.fromstring(data).iter():
            assert element.tag.split("}")[-1] in {"svg", "path", "rect", "text"}
            assert all(not name.lower().startswith("on") and "href" not in name.lower() and "url(" not in value.lower()
                       for name, value in element.attrib.items())
