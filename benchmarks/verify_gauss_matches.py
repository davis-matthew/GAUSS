#!/usr/bin/env python3
"""
verify_gauss_matches.py -- check GAUSS's matches far beyond the window it sampled.

compare_gauss_clang.py calls a match correct when the matched OEIS sequence (with
GAUSS's offset and a*T/d + b transform) reproduces the kernel on n = 0..23, which is
the same window GAUSS sampled to find the match. Here every kernel some variant got
right is run again, with the same UBSan driver as the ground truth, on n = 0, 1, 2, ...
as far as the OEIS terms go (b-files: data/bfiles.sqlite, else <out>/bfiles_extra/),
up to --max-n, and compared at every n where both sides have a value.

Per kernel:
  refuted          some n where kernel and sequence disagree (first one recorded)
  confirmed        no disagreement; n_compared / max_n say how far that goes
  The kernel's own domain ends where it hits UB (signed overflow ...), an assumption,
  or the per-n timeout; `limit` says which of kernel / OEIS terms / --max-n ran out first.

This is testing, not proof: a sequence can still diverge past max_n.

Writes <out>/verify_gauss_matches.jsonl and prints a summary per variant (--tags).
"""
import argparse
import concurrent.futures as cf
import csv
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from run_gauss_kernels import load_db, PROJECT  # noqa: E402
from build_gauss_bench import COMMON_CFLAGS, run_driver  # noqa: E402

SAN = ["-fsanitize=signed-integer-overflow,shift,integer-divide-by-zero,vla-bound", "-fno-sanitize-recover=all"]


def parse_bfile(text):
    pts = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        p = line.split()
        if len(p) >= 2:
            try:
                pts.append((int(p[0]), int(p[1])))
            except ValueError:
                pass
    return pts


def ext_terms(anum, dbterms, con, extra_dir):
    """Terms in database order (index 0 = first listed term), extended from the b-file."""
    pts, src = None, "bfile"
    rule = os.path.join(os.path.dirname(extra_dir), "bfiles_rule", anum + ".txt")
    if os.path.exists(rule):   # extend_bfiles_by_rule.py: the definition, checked against OEIS's terms
        pts, src = parse_bfile(open(rule).read()), "rule"
    else:
        r = con.execute("select data from bfiles where anum=?", (anum,)).fetchone()
        if r:
            d = r[0]
            try:
                d = zlib.decompress(d)
            except zlib.error:
                pass
            pts = parse_bfile(d.decode("utf-8", "replace"))
        elif os.path.exists(os.path.join(extra_dir, anum + ".txt")):
            pts = parse_bfile(open(os.path.join(extra_dir, anum + ".txt")).read())
    if not pts:
        return list(dbterms), "db"
    first = pts[0][0]
    vals = {i - first: v for i, v in pts}
    n = 0
    out = []
    while n in vals:
        out.append(vals[n])
        n += 1
    # the b-file must agree with the database where both have terms (same indexing)
    k = [i for i, t in enumerate(dbterms) if t is not None and i < len(out)]
    if any(out[i] != dbterms[i] for i in k):
        return list(dbterms), "db (b-file misaligned)"
    return (out if len(out) >= len(dbterms) else list(dbterms)), src


def expect(m, terms, n):
    i = n + m["offset"]
    if 0 <= i < len(terms) and terms[i] is not None:
        p = terms[i] * m["num"]
        q = abs(p) // m["den"]
        return m["b"] + (q if p >= 0 else -q)
    return None


def chunks(max_n):
    lo = 0
    for hi in [99] + list(range(199, 1000, 100)) + list(range(1999, max_n + 1, 1000)):
        hi = min(hi, max_n)
        if hi >= lo:
            yield lo, hi
            lo = hi + 1


def check(job):
    kid, m, terms, src, out, cc, max_n, per_n = job
    bdir = os.path.join(out, "bench", kid)
    rt = os.path.join(out, "runtime")
    res = {"id": kid, "oeis": m["oeis"], "transform": [m["offset"], m["num"], m["den"], m["b"]],
           "terms_from": src, "n_terms": len(terms)}
    top = max_n
    while top >= 0 and expect(m, terms, top) is None:   # last n the sequence covers
        top -= 1
    top = min(top, max_n)
    with tempfile.TemporaryDirectory() as tmp:
        exe = os.path.join(tmp, "k")
        cmd = [cc] + COMMON_CFLAGS + SAN + ["-DGAUSS_DRIVER", "-include", os.path.join(rt, "gauss_shim.h"),
               os.path.join(bdir, "kernel.c"), os.path.join(rt, "gauss_runtime.c"),
               os.path.join(rt, "gauss_driver.c"), "-o", exe]
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if p.returncode:
            res["status"] = "compile_error"
            return res
        compared, last_ok, stop = 0, -1, "oeis_terms"
        statuses = {}
        for lo, hi in chunks(top):
            rows = run_driver(exe, lo, hi, per_n) or []
            bad = 0
            for n, st, v in rows:
                n = int(n)
                statuses[st] = statuses.get(st, 0) + 1
                if st != "ok":
                    bad += st == "timeout"
                    continue
                e = expect(m, terms, n)
                if e is None:
                    continue
                if int(v) != e:
                    res.update(status="refuted", first_mismatch=[n, int(v), e], n_compared=compared,
                               max_n=last_ok, statuses=statuses)
                    return res
                compared += 1
                last_ok = n
            if bad >= 3 or not any(st == "ok" for _, st, _ in rows):
                stop = "kernel (%s)" % ("timeout" if bad >= 3 else "no defined value in %d..%d" % (lo, hi))
                break
        else:
            stop = "max_n" if top == max_n else "oeis_terms"
    res.update(status="confirmed", n_compared=compared, max_n=last_ok, limit=stop, statuses=statuses)
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="gauss-bench")
    ap.add_argument("--tags", nargs="*", default=["_head", "_unfiltered"])
    ap.add_argument("--db", default=os.path.join(PROJECT, "data", "raw_sequences_unfiltered.bin"))
    ap.add_argument("--bfiles", default=os.path.join(PROJECT, "data", "bfiles.sqlite"))
    ap.add_argument("--cc", default="/storage/home/hcoda1/7/mdavis438/scratch/OEISProject/tools/llvm-21-release/bin/clang")
    ap.add_argument("--max-n", type=int, default=10000)
    ap.add_argument("--per-n-timeout", type=int, default=2)
    ap.add_argument("--jobs", type=int, default=os.cpu_count())
    ap.add_argument("--anums", nargs="*", help="only re-check matches to these A-numbers, updating the existing jsonl")
    a = ap.parse_args()

    rows = {t: {r["id"]: r for r in csv.DictReader(open(os.path.join(a.out, "compare_gauss_clang%s.csv" % t)))}
            for t in a.tags}
    # the first-listed match of the region compare_gauss_clang judged, per (tag, kernel)
    todo = {}
    for t in a.tags:
        for kid, r in rows[t].items():
            if r["gauss_correct"] != "True" or r["clang_status"] not in ("eliminated", "unrolled_only", "remains"):
                continue
            mt = re.match(r"\((-?\d+) (-?\d+)/(\d+) (-?\d+)\)", r["transform"])
            off, num, den, b = (int(x) for x in mt.groups())
            todo.setdefault((kid, r["oeis"], off, num, den, b), []).append(t)
    keep = {}
    path = os.path.join(a.out, "verify_gauss_matches.jsonl")
    if a.anums:
        for l in open(path):
            r = json.loads(l)
            keep[(r["id"], r["oeis"], *r["transform"])] = r
        todo = {k: v for k, v in todo.items() if k[1] in set(a.anums)}
    db = load_db(a.db)
    con = sqlite3.connect("file:%s?mode=ro" % a.bfiles, uri=True)
    cache = {}
    jobs = []
    for (kid, anum, off, num, den, b) in todo:
        if anum not in cache:
            cache[anum] = ext_terms(anum, db[anum], con, os.path.join(a.out, "bfiles_extra"))
        terms, src = cache[anum]
        m = {"oeis": anum, "offset": off, "num": num, "den": den, "b": b}
        jobs.append((kid, m, terms, src, a.out, a.cc, a.max_n, a.per_n_timeout))
    print("%d (kernel, match) pairs, %d sequences" % (len(jobs), len(cache)), file=sys.stderr)
    results = {}
    with cf.ProcessPoolExecutor(a.jobs) as ex:
        for i, r in enumerate(ex.map(check, jobs, chunksize=1)):
            results[(r["id"], r["oeis"], *r["transform"])] = r
            if (i + 1) % 50 == 0:
                print("%d/%d" % (i + 1, len(jobs)), file=sys.stderr)
    for k, tags in todo.items():
        keep[k] = dict(results[k], tags=tags, category=rows[tags[0]][k[0]]["category"])
    with open(path, "w") as f:
        for r in keep.values():
            f.write(json.dumps(r) + "\n")
    print("wrote", os.path.join(a.out, "verify_gauss_matches.jsonl"), file=sys.stderr)


if __name__ == "__main__":
    main()
