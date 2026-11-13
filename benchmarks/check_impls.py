#!/usr/bin/env python3
"""Does each kernel's OEIS substitute reproduce the kernel? For every kernel in
gauss-bench/impl/kernel_types.tsv, build two programs with the ground-truth driver
(UBSan, one forked child per n): the kernel itself, and the substitute

    RET sub(PARAM n) { return b + num * A(n + offset) / den; }   // GAUSS's transform

(offset = GAUSS's shift + the sequence's OEIS offset) where A is the implementation instantiated at the kernel's types (instantiate_impls.py).
Both run on n = 0..N, N = how far verify_gauss_matches.py confirmed the match (at least
--min-n), and are compared wherever the kernel has a defined value.

  equal        same value at every such n
  differs      some n where the substitute returns something else (first one recorded)
  sub_ub       the substitute overflows (UB) where the kernel doesn't
Writes gauss-bench/impl/check_impls.jsonl."""
import argparse, concurrent.futures as cf, csv, json, os, re, subprocess, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_gauss_bench import COMMON_CFLAGS, run_driver  # noqa: E402

OUT = "gauss-bench"
SAN = ["-fsanitize=signed-integer-overflow,shift,integer-divide-by-zero,vla-bound", "-fno-sanitize-recover=all"]
TR = re.compile(r"\((-?\d+) (-?\d+)/(\d+) (-?\d+)\)")

SUB_C = r"""
#include <stdio.h>
typedef %(ret)s RET; typedef %(par)s PAR;
extern RET %(impl)s(PAR n);
RET gauss_sub(PAR n) {
  __int128 t = (__int128)%(impl)s((PAR)(n + (%(off)d)));
  __int128 p = t * (%(num)d), q = (p < 0 ? -p : p) / %(den)d;
  return (RET)((__int128)(%(b)d) + (p < 0 ? -q : q));
}
void __gauss_entry(long long n, char *buf, int len) {
  snprintf(buf, len, "%%lld", (long long)gauss_sub((PAR)n));
}
"""


def build(cc, cxx, srcs, objs, exe):
    p = subprocess.run([cxx] + SAN + objs + srcs + ["-o", exe], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True)
    return p.returncode == 0, p.stderr[-800:]


def one(job):
    r, N, cc, cxx, per_n = job
    rt = os.path.join(OUT, "runtime")
    off, num, den, b = (int(x) for x in TR.match(r["transform"]).groups())
    # GAUSS's offset counts from the first listed term; the implementations take the OEIS index
    a = r["impl"].split("__")[0]
    hdr = open(os.path.join(OUT, "impl", "implementations", a + ".c")).read()
    off += int(re.search(r"Offset:\s*(-?\d+)", hdr).group(1))
    res = {"id": r["kernel_id"], "group": r["group"], "impl": r["impl"], "N": N}
    with tempfile.TemporaryDirectory() as d:
        ko, io, so = os.path.join(d, "k.o"), os.path.join(d, "i.o"), os.path.join(d, "s.o")
        cmds = [[cc] + COMMON_CFLAGS + SAN + ["-c", "-DGAUSS_DRIVER", "-include", os.path.join(rt, "gauss_shim.h"),
                 os.path.join(OUT, "bench", r["kernel_id"], "kernel.c"), "-o", ko],
                [cxx, "-std=c++17", "-O0", "-w"] + SAN + ["-c", os.path.join(OUT, "impl", "inst", r["impl"] + ".cpp"), "-o", io]]
        sub = os.path.join(d, "sub.c")
        open(sub, "w").write(SUB_C % dict(ret=r["ret"], par=r["param"], impl=r["impl"], off=off, num=num, den=den, b=b))
        cmds.append([cc] + COMMON_CFLAGS + SAN + ["-c", sub, "-o", so])
        for c in cmds:
            p = subprocess.run(c, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            if p.returncode:
                res.update(status="compile_error", error=p.stderr[-800:])
                return res
        common = [os.path.join(rt, "gauss_runtime.c"), os.path.join(rt, "gauss_driver.c")]
        ok1, e1 = build(cc, cxx, ["-x", "c"] + common, [ko], os.path.join(d, "k"))
        ok2, e2 = build(cc, cxx, ["-x", "c"] + common, [so, io], os.path.join(d, "s"))
        if not (ok1 and ok2):
            res.update(status="link_error", error=e1 + e2)
            return res
        K = {int(n): (st, v) for n, st, v in (run_driver(os.path.join(d, "k"), 0, N, per_n) or [])}
        S = {int(n): (st, v) for n, st, v in (run_driver(os.path.join(d, "s"), 0, N, per_n) or [])}
    cmp_ = [n for n in sorted(K) if K[n][0] == "ok"]
    res["n_compared"] = len(cmp_)
    for n in cmp_:
        st, v = S.get(n, ("missing", ""))
        if st != "ok":
            res.update(status="sub_ub" if st == "ub" else "sub_" + st, first=[n, K[n][1], st])
            return res
        if v != K[n][1]:
            res.update(status="differs", first=[n, K[n][1], v])
            return res
    res["status"] = "equal"
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cc", required=True)
    ap.add_argument("--cxx", required=True)
    ap.add_argument("--min-n", type=int, default=100)
    ap.add_argument("--max-n", type=int, default=2000)
    ap.add_argument("--per-n-timeout", type=int, default=2)
    ap.add_argument("--jobs", type=int, default=os.cpu_count())
    a = ap.parse_args()
    ver = {}
    for l in open(os.path.join(OUT, "verify_gauss_matches.jsonl")):
        v = json.loads(l)
        if "_unfiltered" in v["tags"]:
            ver[v["id"]] = v
    rows = list(csv.DictReader(open(os.path.join(OUT, "impl", "kernel_types.tsv")), delimiter="\t"))
    jobs = []
    for r in rows:
        v = ver[r["kernel_id"]]
        m = v["max_n"] if v["status"] == "confirmed" else v["first_mismatch"][0] + 50
        jobs.append((r, max(a.min_n, min(a.max_n, m + 1)), a.cc, a.cxx, a.per_n_timeout))
    out = []
    with cf.ProcessPoolExecutor(a.jobs) as ex:
        for i, res in enumerate(ex.map(one, jobs, chunksize=1)):
            out.append(res)
            if (i + 1) % 50 == 0:
                print("%d/%d" % (i + 1, len(jobs)), file=sys.stderr)
    with open(os.path.join(OUT, "impl", "check_impls.jsonl"), "w") as f:
        for r in out:
            f.write(json.dumps(r) + "\n")
    from collections import Counter
    for g in "AB":
        print(g, Counter(r["status"] for r in out if r["group"] == g))


if __name__ == "__main__":
    main()
