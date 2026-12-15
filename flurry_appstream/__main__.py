"""flurry-appstream: generate a channel's AppStream catalog.

    flurry-appstream --channel nixos-unstable --state state --out dist
"""

import argparse
import json
import random
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import __version__, channel, merge, package, scan


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="flurry-appstream", description=__doc__.split("\n")[0])
    p.add_argument("--channel", default="nixos-unstable")
    p.add_argument("--state", type=Path, default=Path("state"), help="cache kept between runs")
    p.add_argument("--out", type=Path, default=Path("dist"))
    p.add_argument("--force", action="store_true", help="run even if the channel hasn't moved")
    p.add_argument("--only", metavar="REGEX", help="only store path names matching this (for testing)")
    p.add_argument("--sample", type=int, metavar="N", help="only N random store paths (for testing)")
    p.add_argument("--scan-jobs", type=int, default=64)
    p.add_argument("--jobs", type=int, default=16, help="packages downloaded and composed at once")
    p.add_argument("--time-limit", type=float, metavar="MINUTES",
                   help="stop starting packages after this long, keep the progress and exit 2")
    p.add_argument("--no-publish", action="store_true", help="write swcatalog/ but no tarball")
    p.add_argument("--version", action="version", version=__version__)
    args = p.parse_args(argv)

    args.state.mkdir(parents=True, exist_ok=True)
    args.out.mkdir(parents=True, exist_ok=True)
    last_file = args.state / f"last-{args.channel}.json"
    rev = channel.revision(args.channel)
    last = json.loads(last_file.read_text()) if last_file.exists() else {}
    if last.get("revision") == rev and not args.force:
        log(f"{args.channel} is still at {rev[:12]}, already published; nothing to do")
        return 0

    log(f"{args.channel} at {rev[:12]}: loading the channel's packages")
    ch = channel.load(args.channel, rev=rev)
    paths = ch.paths
    if args.only:
        rx = re.compile(args.only)
        paths = [b for b in paths if rx.search(b[33:])]
    if args.sample:
        paths = sorted(random.Random(0).sample(paths, min(args.sample, len(paths))))
    log(f"{ch.total_paths} store paths, {len(ch.paths)} named like a package, {len(paths)} to look at")

    t0 = time.monotonic()
    verdicts = scan.Verdicts(args.state / "listings.sqlite")
    app_paths = scan.scan(paths, verdicts, jobs=args.scan_jobs, log=log)
    if not (args.only or args.sample):
        pruned = verdicts.prune({b[:32] for b in ch.paths})
        log(f"scan: forgot {pruned} store paths no longer in the channel")
    verdicts.close()
    log(f"scan: {len(app_paths)} paths may hold apps ({time.monotonic() - t0:.0f} s)")

    # One store path per name; names already composed by this generator are reused
    by_name: dict[str, str] = {}
    for b in app_paths:
        by_name.setdefault(b[33:], b)
    todo = [b for name, b in sorted(by_name.items()) if package.cached(args.state, name) is None]
    log(f"compose: {len(by_name)} names, {len(by_name) - len(todo)} cached, processing {len(todo)}")

    t1 = time.monotonic()
    deadline = t0 + args.time_limit * 60 if args.time_limit else None
    downloaded = failed = done = 0
    out_of_time = False
    pool = ThreadPoolExecutor(args.jobs)
    futures = {pool.submit(package.process, b, args.state): b for b in todo}
    try:
        for fut in as_completed(futures):
            done += 1
            base = futures[fut]
            try:
                r = fut.result()
            except Exception as e:  # noqa: BLE001 -- a bug in one package mustn't stop the run
                failed += 1
                print(f"compose: {base[33:]}: {type(e).__name__}: {e}", file=sys.stderr)
                continue
            downloaded += r.downloaded
            if r.error:
                failed += 1
                print(f"compose: {r.name}: {r.error}", file=sys.stderr)
            if done % 100 == 0 or done == len(todo):
                log(f"compose: {done}/{len(todo)}, {downloaded / 2**30:.2f} GiB downloaded")
            if deadline and time.monotonic() > deadline and not out_of_time:
                out_of_time = True
                log("compose: out of time; finishing the packages under way, then stopping")
                for f in futures:
                    f.cancel()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    log(f"compose: {done} processed in {time.monotonic() - t1:.0f} s, {failed} failed")
    if out_of_time:
        log("compose: run again to carry on; finished packages are kept in the state directory")
        return 2

    counts = merge.merge(ch, sorted(by_name.values()), args.state, args.out)
    counts["downloaded"] = downloaded
    log(f"merge: {counts}")
    if args.no_publish or args.only or args.sample:
        return 0
    if failed > len(todo) // 20 + 5:
        log(f"not publishing: {failed} of {len(todo)} packages failed (they're retried next run)")
        return 1
    tarball = merge.publish(ch, counts, args.out)
    log(f"publish: {tarball} ({tarball.stat().st_size / 2**20:.1f} MiB)")
    last_file.write_text(json.dumps({"revision": rev, **counts}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
