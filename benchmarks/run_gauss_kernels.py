#!/usr/bin/env python3
"""
run_gauss_kernels.py -- run GAUSS (build/main) on the benchmark kernels.

For each kernel id (default: <out>/selected.txt) it compiles bench/<id>/kernel.c
the way GAUSS expects its input (-O0 -g, with the LLVM build/main is built
against), links in runtime/gauss_runtime.c so the JIT has no unresolved
externals, runs the matcher with OEIS_VERBOSE=1 (so unmatched regions are
reported too), and parses every reported region.

Output, <out>/gauss_kernel.jsonl, is in build_gauss_bench.py's `score` format,
one record per region:

  {"bench": id, "region": "<where> | <out> = f(<in>)", "top": <root function>,
   "samples": [[n, v], ...],             GAUSS's own samples ('-' entries dropped)
   "closed_form": "f(n) = ..." or null,  GAUSS's no-lookup closed form, if any
   "match": {oeis, offset, num, den, b} or null,   GAUSS's first-listed match
   "matches": [{oeis, offset, num, den, b, name}, ...],   every listed match
   "replacement_values": [[n, v], ...]}  the first match evaluated from the
                                         database terms on n = lo..hi

A match (offset num/den b) means f(n) = b + trunc(T[n + offset] * num / den),
T the sequence's terms in database order (see SequenceTransform in main.cpp).

Raw matcher output is cached in bench/<id>/gauss.out, stamped with the kernel's
hash; a changed kernel is rerun, and --force reruns everything.

Python 3.6+, standard library only.
"""
import argparse
import hashlib
import json
import multiprocessing
import os
import re
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
DEFAULT_LLVM_BIN = "/storage/home/hcoda1/7/mdavis438/scratch/OEISProject/tools/llvm-21-release/bin"
CFLAGS = ["-std=gnu11", "-w", "-Wno-error=implicit-function-declaration", "-Wno-error=parentheses",
          "-Wno-error=implicit-int", "-Wno-error=int-conversion", "-O0", "-g"]
I64_MIN = -(1 << 63)


def write(path, text):
    with open(path, "w") as f:
        f.write(text)


# ---------------------------------------------------------------- database

def load_db(path):
    """{A-number: [term or None]} from raw_sequences.bin (layout in tools/oeis_db/generate_oeis_db.py)."""
    with open(path, "rb") as f:
        data = f.read()
    if data[:8] != b"OEISSEQ\x01":
        sys.exit("%s: not an OEISSEQ database" % path)
    _ver, count = struct.unpack_from("<II", data, 8)
    names_bytes, values_count = struct.unpack_from("<QQ", data, 16)
    rec_off = 32
    names_off = rec_off + 24 * count
    vals_off = names_off + names_bytes
    vals = struct.unpack_from("<%dq" % values_count, data, vals_off)
    db = {}
    for i in range(count):
        name_off, name_len, n_terms, val_off = struct.unpack_from("<QIIQ", data, rec_off + 24 * i)
        name = data[names_off + name_off:names_off + name_off + name_len].decode("ascii")
        db[name] = [None if v == I64_MIN else v for v in vals[val_off:val_off + n_terms]]
    return db


def apply_match(m, terms, ns):
    """[[n, f(n)]] for the n where T[n + offset] exists. Division truncates toward zero, as in C++."""
    out = []
    for n in ns:
        i = n + m["offset"]
        if 0 <= i < len(terms) and terms[i] is not None:
            p = terms[i] * m["num"]
            q = abs(p) // m["den"]
            out.append([n, m["b"] + (q if p >= 0 else -q)])
    return out


# ---------------------------------------------------------------- matcher output

HEADER_RE = re.compile(r"^(\S.*?): (.+) = f\((.*)\)\s+\[\d+ nodes?.*\]$")
VALUES_RE = re.compile(r"^  f\(0\.\.(\d+)\) =(.*)$")
MATCH_RE = re.compile(r"^  (A\d+) \((-?\d+) (-?\d+)/(\d+) (-?\d+)\)\s*(.*)$")
CLOSED_RE = re.compile(r"^  Matches (.*)$")


def parse_output(text):
    regions, cur = [], None
    for line in text.splitlines():
        m = HEADER_RE.match(line)
        if m:
            cur = {"where": m.group(1), "out": m.group(2), "in": m.group(3),
                   "samples": [], "closed_form": None, "matches": []}
            continue
        if cur is None:
            continue
        m = VALUES_RE.match(line)
        if m:
            cur["samples"] = [[i, int(v)] for i, v in enumerate(m.group(2).split()) if v != "-"]
            continue
        m = CLOSED_RE.match(line)
        if m:
            cur["closed_form"] = m.group(1)
            continue
        m = MATCH_RE.match(line)
        if m:
            cur["matches"].append({"oeis": m.group(1), "offset": int(m.group(2)), "num": int(m.group(3)),
                                   "den": int(m.group(4)), "b": int(m.group(5)), "name": m.group(6)})
            continue
        if line.startswith("REGION,"):
            # REGION,<ir>,<root>,<where>,<out>,<in>[,<kind>][,closed ...][,<match>]...
            cur["top"] = line.split(",", 3)[2]
            regions.append(cur)
            cur = None
    return regions


# ---------------------------------------------------------------- per kernel

def run_one(job):
    bdir, llvm_bin, main_bin, db, meta, rt_bc, shim, timeout, force, tag = job
    out_path = os.path.join(bdir, "gauss%s.out" % tag)
    with open(os.path.join(bdir, "kernel.c"), "rb") as f:
        stamp = "GAUSS-KERNEL-SHA1: %s\n" % hashlib.sha1(f.read()).hexdigest()
    if os.path.exists(out_path) and not force:
        with open(out_path) as f:
            if f.readline() == stamp:   # redo if the kernel changed
                return out_path
    with tempfile.TemporaryDirectory() as tmp:
        kbc, lbc = os.path.join(tmp, "kernel.bc"), os.path.join(tmp, "kernel.linked.bc")
        p = subprocess.run([os.path.join(llvm_bin, "clang")] + CFLAGS +
                           ["-include", shim, "-c", "-emit-llvm", "kernel.c", "-o", kbc],
                           cwd=bdir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        if p.returncode == 0:
            p = subprocess.run([os.path.join(llvm_bin, "llvm-link"), kbc, rt_bc, "-o", lbc],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        if p.returncode:
            write(out_path, stamp + "GAUSS-BENCH: compile_error\n" + p.stdout[-1500:])
            return out_path
        env = dict(os.environ, OEIS_THREADS="1", OEIS_VERBOSE="1")
        try:
            p = subprocess.run([main_bin, "-s", db, "-m", meta, lbc], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, universal_newlines=True, env=env, timeout=timeout)
            text = p.stdout + ("" if p.returncode == 0 else "\nGAUSS-BENCH: exit %d\n" % p.returncode)
        except subprocess.TimeoutExpired as e:
            text = (e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            text += "\nGAUSS-BENCH: timeout\n"
    write(out_path, stamp + text)
    return out_path


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True, help="the build_gauss_bench.py output directory")
    ap.add_argument("--ids", help="file of kernel ids (default: <out>/selected.txt)")
    ap.add_argument("--main", default=os.path.join(PROJECT, "build", "main"))
    ap.add_argument("--db", default=os.path.join(PROJECT, "data", "raw_sequences.bin"))
    ap.add_argument("--meta", default=os.path.join(PROJECT, "data", "sequence_meta.tsv"))
    ap.add_argument("--llvm-bin", default=DEFAULT_LLVM_BIN, help="LLVM that build/main is built against")
    ap.add_argument("--lo", type=int, default=0)
    ap.add_argument("--hi", type=int, default=23)
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    ap.add_argument("--timeout", type=int, default=300, help="seconds per kernel")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--tag", default="", help="variant run: bench/<id>/gauss<TAG>.out and <out>/gauss_kernel<TAG>.jsonl")
    args = ap.parse_args()

    ids_path = args.ids or os.path.join(args.out, "selected.txt")
    ids = [l.strip() for l in open(ids_path) if l.strip()]
    bench = os.path.join(args.out, "bench")
    dirs = [os.path.join(bench, i) for i in ids]

    rt = os.path.join(args.out, "runtime")
    shim = os.path.abspath(os.path.join(rt, "gauss_shim.h"))
    rt_bc = os.path.abspath(os.path.join(rt, "gauss_runtime.O0g.bc"))
    p = subprocess.run([os.path.join(args.llvm_bin, "clang")] + CFLAGS +
                       ["-c", "-emit-llvm", os.path.join(rt, "gauss_runtime.c"), "-o", rt_bc])
    if p.returncode:
        sys.exit("cannot compile gauss_runtime.c")

    jobs = [(d, args.llvm_bin, os.path.abspath(args.main), os.path.abspath(args.db), os.path.abspath(args.meta),
             rt_bc, shim, args.timeout, args.force, args.tag) for d in dirs]
    with multiprocessing.Pool(args.jobs) as pool:
        for k, _ in enumerate(pool.imap_unordered(run_one, jobs), 1):
            if k % 100 == 0 or k == len(jobs):
                print("%d/%d" % (k, len(jobs)), file=sys.stderr)

    db = load_db(args.db)
    ns = list(range(args.lo, args.hi + 1))
    n_regions = n_matched = n_fail = 0
    with open(os.path.join(args.out, "gauss_kernel%s.jsonl" % args.tag), "w") as f:
        for i, d in zip(ids, dirs):
            text = open(os.path.join(d, "gauss%s.out" % args.tag)).read()
            if "GAUSS-BENCH:" in text:
                n_fail += 1
            for r in parse_output(text):
                top = r["matches"][0] if r["matches"] else None
                rec = {"bench": i, "region": "%s | %s = f(%s)" % (r["where"], r["out"], r["in"]),
                       "top": r.get("top"), "samples": r["samples"], "closed_form": r["closed_form"],
                       "match": {k: top[k] for k in ("oeis", "offset", "num", "den", "b")} if top else None,
                       "matches": r["matches"]}
                if top and top["oeis"] in db:
                    rec["replacement_values"] = apply_match(top, db[top["oeis"]], ns)
                f.write(json.dumps(rec) + "\n")
                n_regions += 1
                n_matched += bool(top)
    print("%d kernels, %d regions reported, %d matched; %d kernels failed to compile/run/finish (see gauss.out)"
          % (len(ids), n_regions, n_matched, n_fail), file=sys.stderr)


if __name__ == "__main__":
    main()
