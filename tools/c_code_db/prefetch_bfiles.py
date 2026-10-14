#!/usr/bin/env python3
"""
prefetch_bfiles.py -- fetch b-files in bulk into one SQLite file, for a sweep
to read instead of asking oeis.org one b-file at a time.

oeis.org's LFS batch API hands out download links for up to 100 objects per
request, but create_c_code_database.py asks for one per sequence; from a
cluster, whose compute nodes share one address, that many requests get
answered 429 Too Many Requests and the sequence is checked without a b-file.
This asks for 100 at a time, at most one request every --interval seconds,
and downloads the objects themselves (from the store's S3 links) in parallel.

The result is a single file -- one inode, however many b-files -- holding
each b-file's text zlib-compressed, keyed by A-number. Pass it to the sweep
with --bfile-db. Re-running fills in whatever is missing.

    ./prefetch_bfiles.py --from-anum A100000 -o ../../data/bfiles.sqlite
"""

import argparse
import hashlib
import json
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import oeisdata

DEFAULT_REPO = Path(__file__).resolve().parents[2] / "data" / "oeisdata.git"


def pointers(repo, lo, hi):
    """(anum, oid, size) for every LFS b-file pointer in [lo, hi]."""
    ls = subprocess.run(["git", "--git-dir", str(repo), "ls-tree", "-r", "HEAD", "files"],
                        capture_output=True, text=True, check=True).stdout
    blobs = []
    for line in ls.splitlines():
        meta, path = line.split("\t", 1)
        name = path.rsplit("/", 1)[-1]
        if len(name) == 11 and name[0] == "b" and name.endswith(".txt") and name[1:7].isdigit():
            k = int(name[1:7])
            if lo <= k <= hi:
                blobs.append((f"A{name[1:7]}", meta.split()[2]))
    p = subprocess.run(["git", "--git-dir", str(repo), "cat-file", "--batch"],
                       input="".join(b + "\n" for _, b in blobs).encode(),
                       capture_output=True, check=True).stdout
    out, pos = [], 0
    for anum, _ in blobs:
        header_end = p.index(b"\n", pos)
        size = int(p[pos:header_end].split()[2])
        body = p[header_end + 1:header_end + 1 + size].decode("utf-8", "replace")
        pos = header_end + 1 + size + 1
        fields = dict(l.split(" ", 1) for l in body.splitlines() if " " in l)
        oid = fields.get("oid", "").removeprefix("sha256:")
        if oid:
            out.append((anum, oid, int(fields.get("size", 0))))
    return out


def batch(lfs_url, objs, timeout):
    """Download links for up to 100 objects; retries 429s and network errors."""
    body = json.dumps({"operation": "download", "transfers": ["basic"],
                       "objects": [{"oid": o, "size": s} for _, o, s in objs]}).encode()
    headers = {"Accept": "application/vnd.git-lfs+json",
               "Content-Type": "application/vnd.git-lfs+json",
               "User-Agent": oeisdata.USER_AGENT}
    wait = 30
    while True:
        try:
            req = urllib.request.Request(lfs_url + "/objects/batch", body, headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                ans = json.load(r)
            return {o["oid"]: o["actions"]["download"]["href"]
                    for o in ans.get("objects", []) if "actions" in o}
        except urllib.error.HTTPError as exc:
            if exc.code != 429 and exc.code < 500:
                raise
            print(f"  [batch] HTTP {exc.code}; waiting {wait}s", flush=True)
        except (urllib.error.URLError, OSError) as exc:
            print(f"  [batch] {exc}; waiting {wait}s", flush=True)
        time.sleep(wait)
        wait = min(wait * 2, 600)


def download(href, oid, timeout):
    for attempt in range(4):
        try:
            req = urllib.request.Request(href, headers={"User-Agent": oeisdata.USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
            if hashlib.sha256(data).hexdigest() == oid:
                return data
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(5 * (attempt + 1))
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    ap.add_argument("-o", "--out", type=Path, required=True, help="SQLite file to fill")
    ap.add_argument("--from-anum", default="A000000")
    ap.add_argument("--to-anum", default="A999999")
    ap.add_argument("--interval", type=float, default=2.0,
                    help="seconds between batch requests to oeis.org (default 2)")
    ap.add_argument("--per-batch", type=int, default=100)
    ap.add_argument("--threads", type=int, default=8, help="parallel downloads from the store")
    ap.add_argument("--timeout", type=float, default=60)
    cfg = ap.parse_args()

    lo, hi = int(cfg.from_anum.lstrip("Aa")), int(cfg.to_anum.lstrip("Aa"))
    db = sqlite3.connect(cfg.out)
    db.execute("CREATE TABLE IF NOT EXISTS bfiles (anum TEXT PRIMARY KEY, data BLOB)")
    have = {r[0] for r in db.execute("SELECT anum FROM bfiles")}
    todo = [p for p in pointers(cfg.repo, lo, hi) if p[0] not in have]
    print(f"{len(have)} already in {cfg.out}; {len(todo)} to fetch "
          f"({sum(s for *_, s in todo) / 1e9:.1f} GB)", flush=True)

    lfs_url = oeisdata.BFileStore(cfg.repo, "/nonexistent").lfs_url()
    failed, done, started = 0, 0, time.time()
    with ThreadPoolExecutor(cfg.threads) as pool:
        for i in range(0, len(todo), cfg.per_batch):
            t0 = time.time()
            chunk = todo[i:i + cfg.per_batch]
            links = batch(lfs_url, chunk, cfg.timeout)
            jobs = [(a, o, pool.submit(download, links[o], o, cfg.timeout))
                    for a, o, _ in chunk if o in links]
            failed += len(chunk) - len(jobs)
            rows = []
            for a, o, fut in jobs:
                data = fut.result()
                if data is None:
                    failed += 1
                else:
                    rows.append((a, zlib.compress(data, 6)))
            db.executemany("INSERT OR REPLACE INTO bfiles VALUES (?, ?)", rows)
            db.commit()
            done += len(rows)
            if (i // cfg.per_batch) % 20 == 0:
                rate = done / max(time.time() - started, 1)
                left = (len(todo) - i - len(chunk)) / max(rate, 1e-9)
                print(f"{done}/{len(todo)} fetched, {failed} failed, "
                      f"~{left / 60:.0f} min left", flush=True)
            time.sleep(max(0.0, cfg.interval - (time.time() - t0)))
    db.close()
    print(f"done: {done} fetched, {failed} failed; re-run to retry the failures")


if __name__ == "__main__":
    main()
