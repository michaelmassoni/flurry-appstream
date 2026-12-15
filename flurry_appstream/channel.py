"""The channel's files from channels.nixos.org, and the map from store path names to attributes.

`packages.json.br` has each attribute's `name` but no store paths; `store-paths.xz` has the
store paths Hydra built, named after the attribute's `name` (plus an output suffix for
outputs other than `out`). Joining the two by name links store paths to attributes.
"""

import json
import lzma
import re
from dataclasses import dataclass, field

import brotli

from . import http

CHANNELS = "https://channels.nixos.org"

# Package sets that hold libraries and plugins, not apps (as Snowfall's generator skips them).
# An attribute in one of these only counts when no attribute outside them has the same name.
SKIPPED_SETS = re.compile(
    r"^(python\d*Packages|python\d*\w*Packages|haskellPackages|haskell|perl\d*Packages|vimPlugins"
    r"|emacsPackages|emacs\w*Packages|nodePackages\w*|ocamlPackages\w*|ocaml-ng|rPackages"
    r"|lua\w*Packages|luajitPackages|linuxKernel|linuxPackages\w*|coqPackages\w*|chickenPackages\w*"
    r"|beam\w*Packages|beam|elmPackages|idrisPackages|php\w*Packages|php\w*|rubyPackages\w*"
    r"|texlive|tests|typst\w*Packages|akkuPackages|sbclPackages|ecl\w*Packages|lispPackages\w*"
    r"|octavePackages|androidenv|dotnetCorePackages|darwin|pkgsCross|pkgsStatic|pkgsMusl"
    r"|pkgsi686Linux|pkgsLLVM|pkgsExtraHardening|vscode-extensions|open-vsx|terraform-providers"
    r"|nimPackages|gnomeExtensions|hunspellDicts|aspellDicts|nltk-data|tree-sitter-grammars)\."
)

# Outputs other than `out` show up as a suffix on the store path name.
# These never hold apps; the others (bin, data, share, ...) are looked at.
DOC_OUTPUTS = {"man", "doc", "dev", "debug", "info", "devdoc", "lib", "static", "include", "modules"}
OTHER_OUTPUTS = {"bin", "data", "share", "out", "gui", "qt", "gtk", "gtk3", "gtk4", "app", "apps"}


@dataclass
class Channel:
    name: str
    revision: str
    # store path basename ("<hash>-<name>") of each path that may hold an app
    paths: list[str] = field(default_factory=list)
    # derivation name -> attributes
    attrs: dict[str, list[str]] = field(default_factory=dict)
    # store path name ("<name>" or "<name>-<output>") -> derivation name
    drv_name: dict[str, str] = field(default_factory=dict)
    total_paths: int = 0


def revision(channel: str) -> str:
    body = http.get(f"{CHANNELS}/{channel}/git-revision")
    if body is None:
        raise http.HTTPError(f"no such channel: {channel}")
    return body.decode().strip()


def _name_map(packages: dict) -> dict[str, list[str]]:
    by_name: dict[str, list[str]] = {}
    skipped: dict[str, list[str]] = {}
    for attr, info in packages.items():
        name = info.get("name")
        if not name:
            continue
        (skipped if SKIPPED_SETS.match(attr) else by_name).setdefault(name, []).append(attr)
    # A name only in skipped sets is dropped, so the map holds apps' names only
    for attrs in by_name.values():
        attrs.sort(key=lambda a: (a.count("."), len(a), a))
    return by_name


def load(
    channel: str, *, rev: str | None = None, packages_json: bytes | None = None, store_paths: bytes | None = None
) -> Channel:
    """Downloads (or takes) the channel's files and works out the candidate store paths."""
    rev = rev or revision(channel)
    if packages_json is None:
        packages_json = brotli.decompress(http.get(f"{CHANNELS}/{channel}/packages.json.br"))
    if store_paths is None:
        store_paths = lzma.decompress(http.get(f"{CHANNELS}/{channel}/store-paths.xz"))
    by_name = _name_map(json.loads(packages_json)["packages"])

    ch = Channel(name=channel, revision=rev)
    seen = set()
    for line in store_paths.decode().splitlines():
        base = line.strip().removeprefix("/nix/store/")
        if len(base) < 34 or base in seen:
            continue
        seen.add(base)
        ch.total_paths += 1
        pathname = base[33:]
        name = pathname if pathname in by_name else None
        if name is None:
            stem, _, output = pathname.rpartition("-")
            if output in DOC_OUTPUTS:
                continue
            if output in OTHER_OUTPUTS and stem in by_name:
                name = stem
        if name is None:
            continue
        ch.paths.append(base)
        ch.drv_name[pathname] = name
        ch.attrs[name] = by_name[name]
    ch.paths.sort()
    return ch
