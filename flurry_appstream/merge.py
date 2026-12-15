"""Step 5's end and step 6: one catalog for the channel, and the tarball and manifest."""

import copy
import gzip
import hashlib
import json
import shutil
import tarfile
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

from . import __version__
from .channel import Channel
from .package import SYNTHESIZED


def _strip_synthesized(comp) -> None:
    custom = comp.find("custom")
    if custom is None:
        return
    for value in custom.findall("value"):
        if value.get("key") == SYNTHESIZED:
            custom.remove(value)
            # The description was made from the summary only to satisfy compose
            for d in comp.findall("description"):
                comp.remove(d)
    if len(custom) == 0:
        comp.remove(custom)


def _with_pkgname(comp, attr: str):
    comp = copy.deepcopy(comp)
    for old in comp.findall("pkgname"):
        comp.remove(old)
    el = ET.Element("pkgname")
    el.text = attr
    el.tail = "\n    "
    index = next((i for i, child in enumerate(comp) if child.tag == "id"), -1) + 1
    comp.insert(index, el)
    return comp


def merge(ch: Channel, app_paths: list[str], state: Path, out: Path) -> dict:
    """Writes out/swcatalog/{xml,icons} for the channel's app paths. Returns the counts."""
    swcatalog = out / "swcatalog"
    shutil.rmtree(swcatalog, ignore_errors=True)
    icons_dir = swcatalog / "icons" / ch.name
    (swcatalog / "xml").mkdir(parents=True)

    root = ET.Element("components", version="1.0", origin=ch.name)
    root.text = "\n  "
    counts = {"components": 0, "packages": 0, "attributes": 0, "synthesized": 0, "icons": 0}
    attrs_done: set[str] = set()
    names_done: set[str] = set()
    for base in app_paths:
        pathname = base[33:]
        if pathname in names_done:
            continue
        names_done.add(pathname)
        pkg = state / "packages" / pathname
        try:
            comps = ET.parse(pkg / "components.xml").getroot().findall("component")
        except (OSError, ET.ParseError):
            continue
        if not comps:
            continue
        counts["packages"] += 1
        attrs = ch.attrs.get(ch.drv_name.get(pathname, ""), [])
        for comp in comps:
            synthesized = comp.find(f"custom/value[@key='{SYNTHESIZED}']") is not None
            _strip_synthesized(comp)
            for attr in attrs:
                root.append(_with_pkgname(comp, attr))
                counts["components"] += 1
                counts["synthesized"] += synthesized
                attrs_done.add(attr)
        if (pkg / "icons").is_dir():
            for size_dir in (pkg / "icons").iterdir():
                for icon in size_dir.iterdir():
                    target = icons_dir / size_dir.name / icon.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(icon, target)
                    counts["icons"] += 1
    counts["attributes"] = len(attrs_done)
    ET.indent(root, space="  ")
    with gzip.GzipFile(swcatalog / "xml" / f"{ch.name}.xml.gz", "wb", mtime=0) as f:
        ET.ElementTree(root).write(f, encoding="utf-8", xml_declaration=True)
    return counts


def publish(ch: Channel, counts: dict, out: Path) -> Path:
    """Packs out/swcatalog into a tarball and writes the manifest beside it."""
    tarball = out / f"swcatalog-{ch.name}.tar.zst"

    def clean(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        info.mtime = 0
        return info

    with tarfile.open(tarball, "w:zst") as tar:
        tar.add(out / "swcatalog", arcname="swcatalog", filter=clean)
    digest = hashlib.sha256(tarball.read_bytes()).hexdigest()
    manifest = {
        "channel": ch.name,
        "revision": ch.revision,
        "generated": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generator": f"flurry-appstream {__version__}",
        "file": tarball.name,
        "sha256": digest,
        "size": tarball.stat().st_size,
        **counts,
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return tarball
