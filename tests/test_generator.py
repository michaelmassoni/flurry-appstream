"""Offline tests: listings, NAR slicing, channel mapping, desktop-only apps, compose and merge."""

import gzip
import io
import json
import shutil
import xml.etree.ElementTree as ET
from compression import zstd

import pytest
from PIL import Image

from flurry_appstream import channel, merge, package, scan, store

A = "a" * 32 + "-app-1.0"
U = "u" * 32 + "-app-unwrapped-1.0"


def reg(offset, size=10):
    return {"type": "regular", "narOffset": offset, "size": size}


def d(**entries):
    return {"type": "directory", "entries": entries}


LISTINGS = {
    A: d(
        bin=d(app=reg(0)),
        share=d(
            applications={"type": "symlink", "target": f"/nix/store/{U}/share/applications"},
            icons=d(hicolor=d(**{"128x128": d(apps=d(**{"app.png": {
                "type": "symlink", "target": f"/nix/store/{U}/lib/app/icon128.png"}}))})),
            doc={"type": "symlink", "target": "../bin"},
        ),
    ),
    U: d(
        lib=d(app=d(**{"icon128.png": reg(100, 5)})),
        share=d(applications=d(**{"app.desktop": reg(200, 7)})),
    ),
}


@pytest.fixture
def listings(monkeypatch):
    ls = store.Listings()
    monkeypatch.setattr(ls, "root", lambda base: LISTINGS.get(base))
    return ls


def test_lookup_follows_symlinks_across_store_paths(listings):
    found = listings.lookup(A, ["share", "applications", "app.desktop"])
    assert found[0] == U and found[1] == ["share", "applications", "app.desktop"]
    assert listings.lookup(A, ["share", "doc", "app"])[1] == ["bin", "app"]
    assert listings.lookup(A, ["share", "missing"]) is None


def test_walk_lists_files_through_links(listings):
    files = dict(listings.walk(A, ["share", "icons", "hicolor"]))
    assert files == {"128x128/apps/app.png": store.File(U, "lib/app/icon128.png", 100, 5)}
    assert [r for r, _ in listings.walk(A, ["share", "applications"])] == ["app.desktop"]


def test_is_candidate():
    assert scan.is_candidate(LISTINGS[A])  # applications is a symlink
    assert scan.is_candidate(LISTINGS[U])
    assert not scan.is_candidate(d(share=d(man=d())))
    assert not scan.is_candidate(None)


def test_parse_listing_formats():
    raw = json.dumps({"version": 1, "root": d()}).encode()
    import brotli

    assert store.parse_listing(raw) == d()
    assert store.parse_listing(brotli.compress(raw)) == d()
    assert store.parse_listing(zstd.compress(raw)) == d()
    assert store.parse_listing(b"\x00garbage") is None


def test_reader_slices_files_from_a_compressed_stream():
    blob = bytes(range(256)) * 20000  # 5 MB, more than one read chunk
    reader = store._Reader(io.BytesIO(zstd.compress(blob)), "zstd")
    reader.skip_to(10)
    assert reader.read(5) == blob[10:15]
    reader.skip_to(3_000_000)
    assert reader.read(300) == blob[3_000_000:3_000_300]
    with pytest.raises(EOFError):
        reader.skip_to(len(blob) + 1)


def test_channel_maps_store_paths_to_attributes():
    packages = {"packages": {
        "loupe": {"name": "loupe-51.0"},
        "firefox": {"name": "firefox-162.0"},
        "firefox-mobile": {"name": "firefox-162.0"},
        "python3Packages.foo": {"name": "foo-1"},
        "kdePackages.kdenlive": {"name": "kdenlive-26.08.3"},
        "tool": {"name": "tool-2"},
    }}
    paths = "\n".join(f"/nix/store/{c * 32}-{n}" for c, n in [
        ("a", "loupe-51.0"), ("b", "firefox-162.0"), ("c", "foo-1"), ("d", "kdenlive-26.08.3"),
        ("e", "tool-2-man"), ("f", "tool-2-bin"), ("g", "unrelated-3"),
    ])
    ch = channel.load("test", rev="abc", packages_json=json.dumps(packages).encode(),
                      store_paths=paths.encode())
    assert [p[33:] for p in ch.paths] == ["loupe-51.0", "firefox-162.0", "kdenlive-26.08.3", "tool-2-bin"]
    assert ch.attrs["firefox-162.0"] == ["firefox", "firefox-mobile"]
    assert ch.attrs["kdenlive-26.08.3"] == ["kdePackages.kdenlive"]
    assert ch.drv_name["tool-2-bin"] == "tool-2"


DESKTOP = b"""[Desktop Entry]
Type=Application
Name=Tool
Comment=Does things
Icon=tool
Exec=tool
Categories=Utility;
"""


def test_synthesize_skips_hidden_entries():
    assert package._synthesize("x.desktop", {"Name": "X", "NoDisplay": "true"}) is None
    assert package._synthesize("x.desktop", {"Name": "X", "Type": "Link"}) is None
    meta = ET.fromstring(package._synthesize("tool.desktop", package._desktop_entry(DESKTOP)))
    assert meta.findtext("id") == "tool" and meta.findtext("summary") == "Does things"


def test_normalize_icons_upscales_small_and_pixmap_icons():
    buf = io.BytesIO()
    Image.new("RGBA", (48, 48), "red").save(buf, "PNG")
    out = package._normalize_icons({"pixmaps/tool.png": buf.getvalue(), "pixmaps/vec.svg": b"<svg/>"})
    assert Image.open(io.BytesIO(out["icons/hicolor/64x64/apps/tool.png"])).size == (64, 64)
    assert out["icons/hicolor/scalable/apps/vec.svg"] == b"<svg/>"


def _png(size):
    buf = io.BytesIO()
    Image.new("RGBA", (size, size), "blue").save(buf, "PNG")
    return buf.getvalue()


METAINFO = b"""<?xml version="1.0"?>
<component type="desktop-application">
  <id>org.example.Viewer</id>
  <metadata_license>CC0-1.0</metadata_license>
  <project_license>GPL-3.0-or-later</project_license>
  <name>Viewer</name>
  <summary>Views pictures</summary>
  <description><p>A picture viewer.</p></description>
  <launchable type="desktop-id">org.example.Viewer.desktop</launchable>
  <screenshots><screenshot type="default"><image>https://example.org/s.png</image></screenshot></screenshots>
</component>
"""


@pytest.mark.skipif(shutil.which("appstreamcli") is None, reason="needs appstreamcli")
def test_compose_and_merge(tmp_path):
    files = {
        "metainfo/org.example.Viewer.metainfo.xml": METAINFO,
        "applications/org.example.Viewer.desktop": DESKTOP.replace(b"Icon=tool", b"Icon=org.example.Viewer"),
        "icons/hicolor/128x128/apps/org.example.Viewer.png": _png(128),
        "applications/tool.desktop": DESKTOP,
        "icons/hicolor/64x64/apps/tool.png": _png(64),
    }
    base = "z" * 32 + "-viewer-1.0"
    state = tmp_path / "state"
    result = package.Result(base)
    package.compose(files, result, state / "packages" / "viewer-1.0")
    assert result.components == 2 and result.synthesized == 1

    ch = channel.Channel(name="test-channel", revision="abc", paths=[base],
                         attrs={"viewer-1.0": ["viewer", "viewer-qt"]}, drv_name={"viewer-1.0": "viewer-1.0"})
    counts = merge.merge(ch, [base], state, tmp_path / "out")
    assert counts["components"] == 4 and counts["attributes"] == 2 and counts["synthesized"] == 2

    cat = tmp_path / "out" / "swcatalog"
    with gzip.open(cat / "xml" / "test-channel.xml.gz") as f:
        root = ET.parse(f).getroot()
    assert root.get("origin") == "test-channel"
    by = {(c.findtext("pkgname"), c.findtext("id")): c for c in root}
    viewer = by[("viewer-qt", "org.example.Viewer")]
    assert viewer.find("description") is not None
    icon = viewer.find("icon[@type='cached']").text
    assert (cat / "icons" / "test-channel" / "128x128" / icon).is_file()
    tool = by[("viewer", "tool")]
    assert tool.find("description") is None and tool.find("custom") is None

    tarball = merge.publish(ch, counts, tmp_path / "out")
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert manifest["revision"] == "abc" and manifest["file"] == tarball.name


def _nar(node) -> bytes:
    """A NAR of a (kind, ...) tree, per the format, to check offsets against."""
    def s(b: bytes) -> bytes:
        return len(b).to_bytes(8, "little") + b + b"\0" * (-len(b) % 8)

    def ser(n) -> bytes:
        out = s(b"(") + s(b"type")
        if n[0] == "file":
            out += s(b"regular") + (s(b"executable") + s(b"") if n[2] else b"")
            out += s(b"contents") + s(n[1])
        elif n[0] == "link":
            out += s(b"symlink") + s(b"target") + s(n[1].encode())
        else:
            out += s(b"directory")
            for name in sorted(n[1], key=str.encode):
                out += s(b"entry") + s(b"(") + s(b"name") + s(name.encode()) + s(b"node") + ser(n[1][name]) + s(b")")
        return out + s(b")")

    return s(b"nix-archive-1") + ser(node)


def test_add_offsets_matches_the_nar_format():
    tree = ("dir", {
        "share": ("dir", {"app.desktop": ("file", b"[Desktop Entry]\n", False), "é": ("file", b"x", False)}),
        "bin": ("dir", {"run": ("file", b"#!/bin/sh\n" * 3, True), "ln": ("link", "../share/app.desktop")}),
    })

    def listing(n):
        if n[0] == "file":
            return {"type": "regular", "size": len(n[1]), "executable": n[2]}
        if n[0] == "link":
            return {"type": "symlink", "target": n[1]}
        return {"type": "directory", "entries": {k: listing(v) for k, v in n[1].items()}}

    root = store.add_offsets(listing(tree))
    nar = _nar(tree)
    for path, content in [("share/app.desktop", b"[Desktop Entry]\n"), ("bin/run", b"#!/bin/sh\n" * 3),
                          ("share/é", b"x")]:
        node = root
        for part in path.split("/"):
            node = node["entries"][part]
        assert nar[node["narOffset"]:node["narOffset"] + node["size"]] == content


def test_prepare_metainfo_moves_appdata_and_drops_repeated_launchables():
    meta = (b'<component><id>a</id><launchable type="desktop-id">a.desktop</launchable>\n'
            b'<launchable  type="desktop-id">a.desktop</launchable></component>')
    out = package._prepare_metainfo({"appdata/a.appdata.xml": meta, "applications/a.desktop": b""})
    assert set(out) == {"metainfo/a.appdata.xml", "applications/a.desktop"}
    assert out["metainfo/a.appdata.xml"].count(b"<launchable") == 1


@pytest.mark.skipif(shutil.which("appstreamcli") is None, reason="needs appstreamcli")
def test_process_recomposes_from_collected_files(tmp_path, monkeypatch):
    files = {"applications/tool.desktop": DESKTOP, "icons/hicolor/64x64/apps/tool.png": _png(64)}
    calls = []
    monkeypatch.setattr(package, "collect", lambda listings, base, result: calls.append(base) or files)
    base = "y" * 32 + "-tool-2"
    assert package.process(base, tmp_path).components == 1
    monkeypatch.setattr(package, "GENERATOR", package.GENERATOR + 1)
    assert package.cached(tmp_path, "tool-2") is None
    assert package.process(base, tmp_path).components == 1
    assert calls == [base]  # the second time from the collected files, without downloading


def test_prepare_metainfo_repoints_a_launchable_to_the_real_desktop_file():
    meta = b'<component><id>org.example.App</id><launchable type="desktop-id">app.desktop</launchable></component>'
    files = {"metainfo/a.xml": meta, "applications/org.example.App.desktop": b"", "applications/b.desktop": b""}
    assert b">org.example.App.desktop<" in package._prepare_metainfo(files)["metainfo/a.xml"]


def test_normalize_icons_uses_only_sizes_compose_finds():
    big = io.BytesIO()
    Image.new("RGBA", (1024, 512), "red").save(big, "PNG")
    out = package._normalize_icons({"icons/hicolor/1024x1024/apps/code.png": big.getvalue(),
                                    "icons/hicolor/scalable/stock/media/burn.svg": b"<svg/>"})
    img = Image.open(io.BytesIO(out["icons/hicolor/128x128/apps/code.png"]))
    assert img.size == (128, 128) and img.getpixel((64, 10))[3] == 0  # letterboxed, not stretched
    assert "icons/hicolor/scalable/apps/burn.svg" in out
