"""Read-only access to store paths on the binary cache, without downloading whole packages.

A store path's `.ls` listing has every file with its size and its offset in the NAR, and
every symlink's target. That's enough to find a package's desktop files, metainfo and
icons, follow symlinks into other store paths (wrappers point into `-unwrapped` and the
like), and then read just those files out of the NAR stream.
"""

import json
import lzma
import posixpath
import threading
from compression import zstd
from dataclasses import dataclass

import brotli

from . import http

CACHE = "https://cache.nixos.org"
STORE = "/nix/store/"
MAX_LINKS = 40


def parse_listing(body: bytes) -> dict | None:
    """The root of a `.ls` listing. Older listings were uploaded brotli-compressed and are
    served as they are, without a Content-Encoding header."""
    if not body.lstrip().startswith(b"{"):
        try:
            body = brotli.decompress(body)
        except brotli.error:
            try:
                body = zstd.decompress(body)
            except zstd.ZstdError:
                return None
    try:
        return add_offsets(json.loads(body)["root"])
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def _str_len(n: int) -> int:
    """Bytes a NAR string of n bytes takes: its length, then the bytes padded to 8."""
    return 8 + (n + 7) // 8 * 8


def add_offsets(root: dict) -> dict:
    """Fills in narOffset where a listing lacks it (some older ones do). The NAR format
    is deterministic, so a file's offset follows from the listing alone."""
    s = _str_len

    def node(n: dict, pos: int) -> int:
        pos += s(1) + s(4)  # "(" "type"
        kind = n.get("type")
        if kind == "regular":
            pos += s(7)  # "regular"
            if n.get("executable"):
                pos += s(10) + s(0)  # "executable" ""
            pos += s(8) + 8  # "contents" and the size
            n.setdefault("narOffset", pos)
            pos += (n.get("size", 0) + 7) // 8 * 8
        elif kind == "symlink":
            pos += s(7) + s(6) + s(len(n.get("target", "").encode()))  # "symlink" "target" target
        else:
            pos += s(9)  # "directory"
            for name in sorted(n.get("entries", {}), key=lambda k: k.encode()):
                # "entry" "(" "name" name "node"
                pos += s(5) + s(1) + s(4) + s(len(name.encode())) + s(4)
                pos = node(n["entries"][name], pos)
                pos += s(1)  # ")"
        return pos + s(1)  # ")"

    node(root, s(13))  # "nix-archive-1"
    return root


def hash_of(base: str) -> str:
    return base[:32]


@dataclass(frozen=True)
class File:
    """A regular file in a store path."""

    store: str  # store path basename, "<hash>-<name>"
    path: str  # path inside it, no leading slash
    offset: int
    size: int


class Listings:
    """Fetches and memoizes `.ls` listings for one run."""

    def __init__(self):
        self._cache: dict[str, dict | None] = {}
        self._lock = threading.Lock()

    def root(self, base: str) -> dict | None:
        with self._lock:
            if base in self._cache:
                return self._cache[base]
        body = http.get(f"{CACHE}/{hash_of(base)}.ls", accept_zstd=True)
        root = parse_listing(body) if body else None
        with self._lock:
            self._cache[base] = root
        return root

    def forget(self, base: str) -> None:
        with self._lock:
            self._cache.pop(base, None)

    def _split_target(self, store: str, parent: list[str], target: str):
        """Where a symlink in store at parent/ points: (store, parts), or None if outside the store."""
        if target.startswith("/"):
            if not target.startswith(STORE):
                return None
            rest = target[len(STORE):]
            other, _, inner = rest.partition("/")
            if len(other) < 34:
                return None
            return other, [p for p in inner.split("/") if p]
        joined = posixpath.normpath(posixpath.join("/", *parent, target))
        return store, [p for p in joined.split("/") if p]

    def lookup(self, store: str, parts: list[str], _links: int = 0):
        """The node at parts, following symlinks: (store, real parts, node) or None."""
        if _links > MAX_LINKS:
            return None
        node = self.root(store)
        if node is None:
            return None
        if node.get("type") == "symlink":
            # The store path itself is a symlink
            dest = self._split_target(store, [], node["target"])
            return None if dest is None else self.lookup(dest[0], dest[1] + list(parts), _links + 1)
        for i, part in enumerate(parts):
            if node.get("type") != "directory":
                return None
            node = node.get("entries", {}).get(part)
            if node is None:
                return None
            if node.get("type") == "symlink":
                dest = self._split_target(store, parts[:i], node["target"])
                if dest is None:
                    return None
                return self.lookup(dest[0], dest[1] + parts[i + 1:], _links + 1)
        if node.get("type") == "symlink":
            dest = self._split_target(store, parts[:-1], node["target"])
            return None if dest is None else self.lookup(dest[0], dest[1], _links + 1)
        return store, list(parts), node

    def walk(self, store: str, parts: list[str], _depth: int = 0):
        """Every regular file under parts, following symlinks: (path relative to parts, File)."""
        found = self.lookup(store, parts)
        if found is None or _depth > 8:
            return
        real_store, real_parts, node = found
        if node.get("type") == "regular":
            yield "", File(real_store, "/".join(real_parts), node["narOffset"], node["size"])
            return
        if node.get("type") != "directory":
            return
        for name, child in sorted(node.get("entries", {}).items()):
            if child.get("type") == "regular":
                yield name, File(real_store, "/".join(real_parts + [name]), child["narOffset"], child["size"])
            else:
                for rel, f in self.walk(real_store, real_parts + [name], _depth + 1):
                    yield (f"{name}/{rel}" if rel else name), f

    def file(self, store: str, path: str) -> File | None:
        found = self.lookup(store, [p for p in path.split("/") if p])
        if found is None or found[2].get("type") != "regular":
            return None
        real_store, real_parts, node = found
        return File(real_store, "/".join(real_parts), node["narOffset"], node["size"])


def narinfo(base: str) -> dict[str, str]:
    body = http.get(f"{CACHE}/{hash_of(base)}.narinfo")
    if body is None:
        raise http.HTTPError(f"{base}: no narinfo")
    info = {}
    for line in body.decode().splitlines():
        key, sep, value = line.partition(": ")
        if sep:
            info[key] = value
    return info


class _Reader:
    """Decompresses a NAR stream and reads forward through it."""

    def __init__(self, raw, compression: str):
        self.raw = raw
        self.pos = 0
        if compression == "zstd":
            self.dec = zstd.ZstdDecompressor()
            self.kind = "zstd"
        elif compression == "xz":
            self.dec = lzma.LZMADecompressor()
            self.kind = "xz"
        elif compression in ("none", ""):
            self.dec = None
            self.kind = "none"
        else:
            raise ValueError(f"unsupported NAR compression: {compression}")
        self.buf = b""

    def _fill(self) -> bool:
        chunk = self.raw.read(1 << 20)
        if not chunk:
            return False
        if self.dec is None:
            self.buf += chunk
        else:
            if self.kind == "zstd" and self.dec.eof:
                # A new zstd frame
                self.dec = zstd.ZstdDecompressor()
            self.buf += self.dec.decompress(chunk)
        return True

    def skip_to(self, offset: int) -> None:
        while self.pos + len(self.buf) < offset:
            self.pos += len(self.buf)
            self.buf = b""
            if not self._fill():
                raise EOFError("NAR ended early")
        cut = offset - self.pos
        self.buf = self.buf[cut:]
        self.pos = offset

    def read(self, size: int) -> bytes:
        while len(self.buf) < size:
            if not self._fill():
                raise EOFError("NAR ended early")
        data, self.buf = self.buf[:size], self.buf[size:]
        self.pos += size
        return data


def read_files(store: str, files: list[File]) -> tuple[dict[File, bytes], int]:
    """The contents of files (all in store), read from its NAR, and the bytes downloaded.

    Stops reading the archive once the last wanted file has been read."""
    info = narinfo(store)
    wanted = sorted({f for f in files if f.store == store}, key=lambda f: f.offset)
    out: dict[File, bytes] = {}
    if not wanted:
        return out, 0
    with http.stream(f"{CACHE}/{info['URL']}") as resp:
        counter = _Counting(resp)
        reader = _Reader(counter, info.get("Compression", "none"))
        for f in wanted:
            reader.skip_to(f.offset)
            out[f] = reader.read(f.size)
        return out, counter.count


class _Counting:
    def __init__(self, raw):
        self.raw = raw
        self.count = 0

    def read(self, n: int) -> bytes:
        data = self.raw.read(n)
        self.count += len(data)
        return data
