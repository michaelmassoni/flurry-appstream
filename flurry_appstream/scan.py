"""Step 3: find the store paths that hold apps, from their `.ls` listings.

The verdict for each store path is kept in a SQLite file between runs; a store path's
contents never change, so neither does the verdict.
"""

import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import http
from .store import CACHE, hash_of, parse_listing

APP_DIRS = ("applications", "metainfo", "appdata")


def is_candidate(root: dict | None) -> bool:
    """Whether a listing has a desktop file or metainfo, or a symlink that may lead to one."""
    if not root or root.get("type") != "directory":
        return False
    share = root.get("entries", {}).get("share")
    if share is None:
        return False
    if share.get("type") == "symlink":
        return True
    entries = share.get("entries", {})
    for d in APP_DIRS:
        node = entries.get(d)
        if node is None:
            continue
        if node.get("type") == "symlink":
            return True
        for name in node.get("entries", {}):
            if name.endswith((".desktop", ".xml")):
                return True
    return False


class Verdicts:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS listing (hash TEXT PRIMARY KEY, app INTEGER NOT NULL)")

    def known(self) -> dict[str, bool]:
        return {h: bool(a) for h, a in self.db.execute("SELECT hash, app FROM listing")}

    def put(self, rows: list[tuple[str, bool]]) -> None:
        self.db.executemany("INSERT OR REPLACE INTO listing VALUES (?, ?)", [(h, int(a)) for h, a in rows])
        self.db.commit()

    def prune(self, keep: set[str]) -> int:
        stale = [h for h in self.known() if h not in keep]
        self.db.executemany("DELETE FROM listing WHERE hash = ?", [(h,) for h in stale])
        self.db.commit()
        return len(stale)

    def close(self):
        self.db.execute("VACUUM")
        self.db.close()


def _check(base: str) -> tuple[str, bool | None]:
    body = http.get(f"{CACHE}/{hash_of(base)}.ls", accept_zstd=True)
    if body is None:
        return base, None  # not on the cache: ask again next run
    return base, is_candidate(parse_listing(body))


def scan(paths: list[str], verdicts: Verdicts, jobs: int = 64, log=print) -> list[str]:
    """The paths that may hold apps; listings already judged are not fetched again."""
    known = verdicts.known()
    todo = [p for p in paths if hash_of(p) not in known]
    log(f"scan: {len(paths)} paths, {len(paths) - len(todo)} known, fetching {len(todo)} listings")
    pending: list[tuple[str, bool]] = []
    missing = failed = 0
    start = time.monotonic()
    with ThreadPoolExecutor(jobs) as pool:
        futures = [pool.submit(_check, p) for p in todo]
        for i, fut in enumerate(as_completed(futures), 1):
            try:
                base, verdict = fut.result()
            except Exception as e:  # noqa: BLE001 -- one bad listing mustn't stop the scan
                failed += 1
                print(f"scan: {e}", file=sys.stderr)
                continue
            if verdict is None:
                missing += 1
            else:
                known[hash_of(base)] = verdict
                pending.append((hash_of(base), verdict))
            if len(pending) >= 2000:
                verdicts.put(pending)
                pending = []
            if i % 10000 == 0:
                rate = i / (time.monotonic() - start)
                log(f"scan: {i}/{len(todo)} ({rate:.0f}/s)")
    verdicts.put(pending)
    if missing or failed:
        log(f"scan: {missing} not on the cache, {failed} failed")
    return [p for p in paths if known.get(hash_of(p))]
