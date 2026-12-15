"""Steps 4 and 5 for one store path: read its app files from the cache and compose them.

The result is kept in the state directory under the store path's name (e.g. `loupe-51.0`),
not its hash: nixos-unstable rebuilds almost everything on a mass rebuild, but an app's
metadata only changes with its version.
"""

import configparser
import gzip
import io
import json
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from compression import zstd
from pathlib import Path

from PIL import Image

from . import http
from .store import File, Listings, read_files

GENERATOR = 2  # bump to recompose every package (from the collected files, if COLLECTOR is the same)
COLLECTOR = 1  # bump when collect() changes, to download every package again
SYNTHESIZED = "flurry::synthesized"
ICON_EXTS = (".png", ".svg", ".svgz", ".xpm")
MAX_FILE = 8 << 20
ICON_SIZE = re.compile(r"^(\d+)x\d+(@\d+)?$")


class Result:
    def __init__(self, base: str):
        self.base = base
        self.name = base[33:]
        self.downloaded = 0
        self.components = 0
        self.synthesized = 0
        self.error: str | None = None


def _desktop_entry(data: bytes) -> dict[str, str] | None:
    parser = configparser.RawConfigParser(strict=False, interpolation=None, delimiters=("=",))
    parser.optionxform = str
    try:
        parser.read_string(data.decode("utf-8", "replace"))
    except configparser.Error:
        return None
    if not parser.has_section("Desktop Entry"):
        return None
    return dict(parser.items("Desktop Entry"))


def _metainfo(data: bytes):
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        return None


def _launchables(root) -> set[str]:
    """Desktop IDs a metainfo file covers: its launchables, and its ID in the legacy form."""
    ids = set()
    comps = [root] if root.tag == "component" else root.findall("component")
    for comp in comps:
        for l in comp.findall("launchable"):
            if l.get("type") == "desktop-id" and l.text:
                ids.add(l.text.strip())
        cid = (comp.findtext("id") or "").strip()
        if cid:
            ids.add(cid if cid.endswith(".desktop") else cid + ".desktop")
    return ids


def _synthesize(desktop_id: str, entry: dict[str, str]) -> bytes | None:
    """Minimal metainfo for an app that only has a desktop file, or None if it isn't shown in menus."""
    if entry.get("Type", "Application") != "Application":
        return None
    if entry.get("NoDisplay", "").lower() == "true" or entry.get("Hidden", "").lower() == "true":
        return None
    name = entry.get("Name", "").strip()
    if not name:
        return None
    summary = (entry.get("Comment") or entry.get("GenericName") or name).strip()
    comp = ET.Element("component", type="desktop-application")
    ET.SubElement(comp, "id").text = desktop_id.removesuffix(".desktop")
    ET.SubElement(comp, "metadata_license").text = "CC0-1.0"
    ET.SubElement(comp, "name").text = name
    ET.SubElement(comp, "summary").text = summary
    # compose requires a description; merge() removes this one again
    ET.SubElement(ET.SubElement(comp, "description"), "p").text = summary
    ET.SubElement(comp, "launchable", type="desktop-id").text = desktop_id
    ET.SubElement(ET.SubElement(comp, "custom"), "value", key=SYNTHESIZED).text = "true"
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(comp, encoding="utf-8")


def _read(files: list[File], result: Result) -> dict[File, bytes]:
    out: dict[File, bytes] = {}
    by_store: dict[str, list[File]] = {}
    for f in files:
        if f.size <= MAX_FILE:
            by_store.setdefault(f.store, []).append(f)
    for store, group in sorted(by_store.items()):
        data, n = read_files(store, group)
        out.update(data)
        result.downloaded += n
    return out


def _stem(leaf: str) -> str:
    return leaf.rsplit(".", 1)[0] if leaf.endswith(ICON_EXTS) else leaf


def _icon_files(listings: Listings, base: str):
    """(path under share, File) for every icon in hicolor and pixmaps, and icons placed
    straight in share/icons (which are treated as pixmaps)."""
    for sub in (["share", "icons", "hicolor"], ["share", "pixmaps"], ["share", "icons"]):
        loose = sub == ["share", "icons"]
        prefix = "pixmaps" if loose else "/".join(sub[1:])
        for rel, f in listings.walk(base, sub):
            if loose and "/" in rel:
                continue
            leaf = rel.rsplit("/", 1)[-1]
            if not leaf.endswith(ICON_EXTS) or "symbolic" in rel:
                continue
            if sub[-1] == "hicolor":
                size = rel.split("/", 1)[0]
                m = ICON_SIZE.match(size)
                if size != "scalable" and (not m or int(m.group(1)) < 32):
                    continue
            yield f"{prefix}/{rel}", f


def _icon_fallbacks(desktop_path: str, metainfo_ids: list[str]) -> list[str]:
    """Other names to try when a desktop file's Icon names no icon the package has:
    upstreams often install the icon under the app's ID instead."""
    stem = desktop_path.rsplit("/", 1)[-1].removesuffix(".desktop")
    out = [stem, *metainfo_ids]
    out += [n.rsplit(".", 1)[-1] for n in out if "." in n]
    return list(dict.fromkeys(out))


def collect(listings: Listings, base: str, result: Result) -> dict[str, bytes]:
    """The files compose needs, by path under the root's share/ directory."""
    apps: dict[str, File] = {}
    for d, ext in (("applications", ".desktop"), ("metainfo", ".xml"), ("appdata", ".xml")):
        for rel, f in listings.walk(base, ["share", d]):
            if "/" not in rel and rel.endswith(ext):
                apps[f"{d}/{rel}"] = f
    if not apps:
        return {}
    icons = dict(_icon_files(listings, base))
    by_stem: dict[str, list[str]] = {}
    for path in icons:
        by_stem.setdefault(_stem(path.rsplit("/", 1)[-1]).lower(), []).append(path)
    # Icons in the package itself come along in the same download
    own = [f for f in icons.values() if f.store == base]
    data = _read(list(apps.values()) + own, result)
    files = {path: data[f] for path, f in apps.items() if f in data}

    # Icon names the desktop files and metainfo ask for
    names: set[str] = set()
    metainfo_ids = []
    for path in list(files):
        if not path.endswith(".desktop"):
            root = _metainfo(files[path])
            if root is not None:
                metainfo_ids += [(c.findtext("id") or "").strip() for c in root.iter("component")]
                if root.tag == "component":
                    metainfo_ids.append((root.findtext("id") or "").strip())
                for el in root.iter("icon"):
                    if el.get("type") == "stock" and el.text:
                        names.add(el.text.strip().lower())
    metainfo_ids = [i.removesuffix(".desktop") for i in metainfo_ids if i]
    extra: list[File] = []
    for path in list(files):
        if not path.endswith(".desktop"):
            continue
        icon = ((_desktop_entry(files[path]) or {}).get("Icon") or "").strip()
        if not icon:
            continue
        new = None
        if icon.startswith("/"):
            # An absolute path, usually into the store: copy it to pixmaps and point there
            leaf = icon.rsplit("/", 1)[-1]
            f = None
            if icon.startswith("/nix/store/") and leaf.endswith(ICON_EXTS):
                store, _, inner = icon[len("/nix/store/"):].partition("/")
                f = listings.file(store, inner)
            if f is not None and f.size <= MAX_FILE:
                icons[f"pixmaps/{leaf}"] = f
                by_stem.setdefault(_stem(leaf).lower(), []).append(f"pixmaps/{leaf}")
                extra.append(f)
                new = _stem(leaf)
            elif _stem(leaf).lower() in by_stem:
                new = _stem(leaf)  # a path outside the store, like /usr/share/...: use the package's own
            else:
                new = next((n for n in _icon_fallbacks(path, metainfo_ids) if n.lower() in by_stem), None)
        elif _stem(icon).lower() in by_stem:
            new = _stem(icon)
        else:
            new = next((n for n in _icon_fallbacks(path, metainfo_ids) if n.lower() in by_stem), None)
        if new is None:
            continue  # a theme icon, or none at all: compose will say so
        names.add(new.lower())
        if new != icon:
            files[path] = re.sub(rb"(?m)^Icon=.*$", b"Icon=" + _stem(by_stem[new.lower()][0].rsplit("/", 1)[-1])
                                 .encode().replace(b"\\", b"\\\\"), files[path], count=1)

    wanted = {p: icons[p] for n in names for p in by_stem.get(n, [])}
    missing = [f for f in wanted.values() if f not in data]
    if missing:
        data.update(_read(missing, result))
    files.update({p: data[f] for p, f in wanted.items() if f in data})
    return files


COMPOSE_SIZES = {64, 128, 256, 512}


def _hicolor_size(path: str) -> int:
    """The pixel size of an icon under icons/hicolor/<NxN>/apps/, 0 for others, a lot for scalable."""
    parts = path.split("/")
    if len(parts) < 5 or parts[:2] != ["icons", "hicolor"] or parts[3] != "apps":
        return 0
    if parts[2] == "scalable":
        return 1 << 16
    m = ICON_SIZE.match(parts[2])
    return int(m.group(1)) if m and not m.group(2) else 0


def _normalize_icons(files: dict[str, bytes]) -> dict[str, bytes]:
    """compose only finds icons in hicolor at 64x64 or larger, and can't read XPM. Older apps
    have small icons, XPMs or icons in pixmaps/: put a PNG of at least 64x64 (or the SVG)
    where compose looks."""
    out = {p: d for p, d in files.items() if not p.endswith(".xpm")}
    icons: dict[str, list[str]] = {}
    for path in files:
        if path.startswith(("icons/", "pixmaps/")):
            stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            icons.setdefault(stem, []).append(path)
    for stem, paths in icons.items():
        # Icons compose will find: in apps/, at a size it looks for (or scalable)
        if any(_hicolor_size(p) in COMPOSE_SIZES | {1 << 16} and not p.endswith(".xpm") for p in paths):
            continue
        svg = next((p for p in paths if p.endswith((".svg", ".svgz"))), None)
        if svg:
            out[f"icons/hicolor/scalable/apps/{stem}{svg[svg.rindex('.'):]}"] = files[svg]
            continue
        best = None
        for path in paths:
            try:
                with Image.open(io.BytesIO(files[path])) as img:
                    size = max(img.size)
                    if best is None or size > best[0]:
                        best = (size, img.convert("RGBA"))
            except (OSError, ValueError, SyntaxError):
                continue
        if best is None:
            continue
        size, img = best
        side = 128 if size >= 128 else 64  # sizes compose looks for
        if img.size != (side, side):
            # Scale to fit, centred on a transparent square
            scale = side / max(img.size)
            img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))),
                             Image.Resampling.LANCZOS)
            canvas = Image.new("RGBA", (side, side))
            canvas.paste(img, ((side - img.width) // 2, (side - img.height) // 2))
            img = canvas
        buf = io.BytesIO()
        img.save(buf, "PNG")
        out[f"icons/hicolor/{side}x{side}/apps/{stem}.png"] = buf.getvalue()
    return out


_LAUNCHABLE = re.compile(rb"<launchable\b[^>]*type=\"desktop-id\"[^>]*>([^<]*)</launchable>")


def _prepare_metainfo(files: dict[str, bytes]) -> dict[str, bytes]:
    """Readies metainfo for compose:
    - legacy share/appdata files go where compose reads them (share/metainfo);
    - repeated <launchable> lines go, as compose rejects the component for them;
    - a launchable naming a desktop file the package doesn't have is pointed at the one it
      does have, when that's clear (one named after the component, or the only one)."""
    desktops = {p.split("/", 1)[1] for p in files if p.startswith("applications/")}
    out = {}
    for path, data in files.items():
        if path.startswith(("metainfo/", "appdata/")):
            cid = (re.search(rb"<id>\s*([^<\s]+)\s*</id>", data) or [None, b""])[1].decode(errors="replace")
            seen = set()

            def fix(m, seen=seen, cid=cid):
                key = b" ".join(m.group(0).split())
                if key in seen:
                    return b""
                seen.add(key)
                target = m.group(1).decode(errors="replace").strip()
                if target in desktops or not desktops:
                    return m.group(0)
                named = cid.removesuffix(".desktop") + ".desktop"
                better = named if named in desktops else (next(iter(desktops)) if len(desktops) == 1 else None)
                if better is None:
                    return m.group(0)
                return m.group(0).replace(m.group(1), better.encode())

            data = _LAUNCHABLE.sub(fix, data)
            path = "metainfo/" + path.split("/", 1)[1]
            if path in out:
                continue  # the same file in both places: metainfo wins
        out[path] = data
    return out


def compose(files: dict[str, bytes], result: Result, dest: Path) -> None:
    """Runs appstreamcli compose on the files and stores the components and icons in dest."""
    covered: set[str] = set()
    for path, data in files.items():
        if path.startswith(("metainfo/", "appdata/")):
            root = _metainfo(data)
            if root is not None:
                covered |= _launchables(root)
    extra = {}
    for path, data in files.items():
        if path.startswith("applications/"):
            desktop_id = path.split("/", 1)[1]
            if desktop_id in covered:
                continue
            entry = _desktop_entry(data)
            meta = _synthesize(desktop_id, entry) if entry else None
            if meta:
                extra[f"metainfo/{desktop_id.removesuffix('.desktop')}.flurry.metainfo.xml"] = meta
                result.synthesized += 1

    with tempfile.TemporaryDirectory(prefix="flurry-appstream-") as tmp:
        tmp = Path(tmp)
        for path, data in {**_prepare_metainfo(_normalize_icons(files)), **extra}.items():
            target = tmp / "root" / "share" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        origin = "pkg"
        proc = subprocess.run(
            [
                "appstreamcli", "compose", "--no-net", "--no-color", f"--origin={origin}", "--prefix=/",
                f"--result-root={tmp / 'out'}", "--image-format=png", f"--allow-custom={SYNTHESIZED}",
                str(tmp / "root"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        out = tmp / "out" / "share" / "swcatalog"
        catalog = out / "xml" / f"{origin}.xml.gz"
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "compose.log").write_text(proc.stdout + proc.stderr)
        comps = []
        if catalog.is_file():
            try:
                with gzip.open(catalog) as f:
                    comps = ET.parse(f).getroot().findall("component")
            except (OSError, EOFError, ET.ParseError):
                comps = []  # every component failed
        prefix = result.name
        for comp in comps:
            for icon in comp.findall("icon"):
                if icon.get("type") == "cached" and icon.text:
                    icon.text = f"{prefix}_{icon.text.strip()}"
        icons_src = out / "icons" / origin
        if icons_src.is_dir():
            for size_dir in icons_src.iterdir():
                for icon in size_dir.iterdir():
                    target = dest / "icons" / size_dir.name / f"{prefix}_{icon.name}"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(icon, target)
        holder = ET.Element("components")
        holder.extend(comps)
        ET.ElementTree(holder).write(dest / "components.xml", encoding="utf-8", xml_declaration=True)
        result.components = len(comps)


def _load_sources(pkg: Path) -> dict[str, bytes] | None:
    """The files collected for a package earlier, if this collector version made them."""
    try:
        info = json.loads((pkg / "info.json").read_text())
    except (OSError, ValueError):
        return None
    if info.get("collector") != COLLECTOR:
        return None
    src = pkg / "src"
    if not src.is_dir():
        return {}
    return {p.relative_to(src).as_posix(): p.read_bytes() for p in sorted(src.rglob("*")) if p.is_file()}


def process(base: str, state: Path) -> Result:
    """Collects (or reuses the collected files) and composes one store path."""
    result = Result(base)
    dest = state / "packages" / result.name
    files = _load_sources(dest)
    if files is None:
        listings = Listings()
        for _attempt in range(3):
            try:
                files = collect(listings, base, result)
                break
            except (http.HTTPError, EOFError, OSError, ValueError, zstd.ZstdError) as e:
                result.error = f"{type(e).__name__}: {e}"
                result.downloaded = 0
        else:
            return result
        result.error = None
    tmp = dest.with_name(dest.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    if files:
        compose(files, result, tmp)
        for path, data in files.items():
            target = tmp / "src" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    else:
        tmp.mkdir(parents=True)
        (tmp / "components.xml").write_text("<?xml version='1.0' encoding='utf-8'?>\n<components />")
    info = {
        "generator": GENERATOR,
        "collector": COLLECTOR,
        "store_path": base,
        "downloaded": result.downloaded,
        "components": result.components,
        "synthesized": result.synthesized,
    }
    (tmp / "info.json").write_text(json.dumps(info, indent=1))
    shutil.rmtree(dest, ignore_errors=True)
    tmp.rename(dest)
    return result


def cached(state: Path, name: str) -> dict | None:
    """The info of a package already processed by this generator version, if any."""
    try:
        info = json.loads((state / "packages" / name / "info.json").read_text())
    except (OSError, ValueError):
        return None
    return info if info.get("generator") == GENERATOR else None
