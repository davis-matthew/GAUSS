#!/usr/bin/env python3
"""
bench_speedup.py -- run time of the kernels, original vs. replaced.

Groups (over gauss-bench/compare_gauss_clang_unfiltered_verified.csv):
  A  GAUSS finds the closed form, clang -O3 doesn't eliminate the loop:
       kernel at -O3  vs.  OEIS substitute at -O3
  B  both find it:
       kernel at -O3  vs.  OEIS substitute at -O3
       (also: kernel at -O3 without clang's loop rewriting vs. substitute)
  C  clang -O3 eliminates the loop, GAUSS misses it:
       kernel at -O3 without clang's loop rewriting  vs.  kernel at -O3
  D  neither (for the all-kernels column): kernel at -O3 and without the rewriting
For A and B only kernels whose substitute reproduces the kernel are used
(gauss-bench/impl/check_impls.jsonl, status equal, or sub_ub: an intermediate
overflows at the kernel's type for some larger n); for C only kernels that
still have a loop without the rewriting count in the C comparison (the others are
timed too, for the all-kernels column).

Variants, all LLVM 21 (the LLVM GAUSS is built on), x86-64 generic:
  O3       clang -O3 -Xclang -disable-llvm-passes -emit-llvm, then
           opt -passes='default<O3>', llc -O3            (= clang -O3)
  noscev   same, with the default<O3> pipeline spelled out and indvars,
           loop-deletion, loop-unroll-full and loop-unroll removed
           (o3_no_indvars_deletion_unroll.pipe, next to this script)
  sub      RET gauss_sub(PAR n) { return b + num*A(n + offset)/den; } in one C++
           translation unit with the instantiated implementation (impl/inst/*.cpp),
           clang++ -O3 (offset = GAUSS's shift + the sequence's OEIS offset)
The kernel is force-included with the O3 detector's shim (__gauss_assume(c) is
`if (!c) __builtin_unreachable()`), as in clang_o3_detect.py.

Each variant is linked into a harness (separate translation unit, no LTO, so the
call can't be folded) and timed at every valid input n in 0..23 (the benchmark's
domain, from run.json): calls are repeated until a batch takes >= --batch-ms, and
the best of --trials batches is kept, as ns per call. Every call's result is checked
against the ground truth first.

Writes gauss-bench/speedup/results.jsonl.
"""
import argparse, csv, json, os, re, subprocess, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import clang_o3_detect as det  # noqa: E402

OUT = "gauss-bench"
LLVM = "/storage/home/hcoda1/7/mdavis438/scratch/OEISProject/tools/llvm-21-release/bin"
TR = re.compile(r"\((-?\d+) (-?\d+)/(\d+) (-?\d+)\)")
SIG = re.compile(r"^\s*([\w ]+?)\s+gauss_k\s*\(\s*([\w ]+?)\s+__gauss_n\s*\)", re.M)

SUB_CPP = r"""
// the implementation and the transform in one translation unit, so the substitute is
// one call (like the kernel) and the implementation can be inlined into it
#include "%(impl_path)s"
typedef %(ret)s RET; typedef %(par)s PAR;
extern "C" RET gauss_sub(PAR n) {
  __int128 t = (__int128)%(impl)s((PAR)(n + (%(off)d)));
  __int128 p = t * (%(num)d), q = (p < 0 ? -p : p) / %(den)d;
  return (RET)((__int128)(%(b)d) + (p < 0 ? -q : q));
}
"""

HARNESS_C = r"""
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
typedef %(ret)s RET; typedef %(par)s PAR;
extern RET %(fn)s(PAR n);
static double now(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + 1e-9 * t.tv_nsec; }
volatile PAR vin; volatile long long sink;
int main(int argc, char **argv) {
  double batch = atof(argv[1]) * 1e-3; int trials = atoi(argv[2]);
  for (int a = 3; a < argc; a++) {
    long long n = atoll(argv[a]);
    vin = (PAR)n;
    long long v = (long long)%(fn)s(vin);
    long long reps = 1; double t;
    for (;;) {                                   /* calibrate */
      double t0 = now();
      for (long long i = 0; i < reps; i++) sink += (long long)%(fn)s(vin);
      t = now() - t0;
      if (t >= batch || reps >= (1LL << 40)) break;
      reps *= t > 0 ? (long long)(batch / t * 1.2) + 1 : 2;   /* overshoot a little */
    }
    double best = t;
    for (int k = 1; k < trials; k++) {
      double t0 = now();
      for (long long i = 0; i < reps; i++) sink += (long long)%(fn)s(vin);
      t = now() - t0; if (t < best) best = t;
    }
    fprintf(stderr, "@@ %%lld %%lld %%.3f %%lld\n", n, v, best / reps * 1e9, reps);   /* kernels may print to stdout */
  }
  return 0;
}
"""


def sh(cmd, cwd=None, timeout=600):
    p = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                       timeout=timeout)
    if p.returncode:
        raise RuntimeError("%s: %s" % (" ".join(cmd[:3]), p.stderr[-600:]))
    return p.stdout


def kernel_obj(bdir, d, pipe, tag):
    pre, opt, obj = (os.path.join(d, "%s.%s" % (tag, e)) for e in ("pre.ll", "opt.ll", "o"))
    shim = os.path.abspath(os.path.join(OUT, "runtime", "clang_o3_shim.h"))
    sh([LLVM + "/clang"] + det.CFLAGS + ["-O3", "-Xclang", "-disable-llvm-passes", "-include", shim,
                                         "-S", "-emit-llvm", "kernel.c", "-o", pre], cwd=bdir)
    sh([LLVM + "/opt", "-passes=" + pipe, "-S", pre, "-o", opt])
    sh([LLVM + "/llc", "-O3", "-relocation-model=pic", "-filetype=obj", opt, "-o", obj])
    iterative = det.analyze(open(opt).read())["iterative"]
    return obj, iterative


def run(exe, ns, a):
    p = subprocess.run([exe, str(a.batch_ms), str(a.trials)] + [str(n) for n in ns], stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, universal_newlines=True, timeout=a.timeout)
    if p.returncode:
        raise RuntimeError("harness exit %d: %s" % (p.returncode, p.stderr[-400:]))
    res = {}
    for line in p.stderr.split("\n"):
        if line.startswith("@@ "):
            n, v, t, r = line.split()[1:]
            res[int(n)] = (int(v), float(t))
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--batch-ms", type=float, default=5)
    ap.add_argument("--trials", type=int, default=5)
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--groups", default="ABCD")
    ap.add_argument("--limit", type=int, default=0, help="first N kernels per group (testing)")
    a = ap.parse_args()
    nos = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "o3_no_indvars_deletion_unroll.pipe")).read().strip()
    chk = {r["id"]: r for r in map(json.loads, open(os.path.join(OUT, "impl", "check_impls.jsonl")))}
    types = {r["kernel_id"]: r for r in csv.DictReader(open(os.path.join(OUT, "impl", "kernel_types.tsv")), delimiter="\t")}
    rows = [r for r in csv.DictReader(open(os.path.join(OUT, "compare_gauss_clang_unfiltered_verified.csv")))
            if r["clang_status"] in ("eliminated", "unrolled_only", "remains")]
    jobs = []
    for r in rows:
        g = r["gauss_correct"] == "True"
        c = r["clang_status"] == "eliminated"
        grp = "A" if g and not c else "B" if g and c else "C" if c else "D"
        if grp and grp in a.groups:
            jobs.append((grp, r))
    if a.limit:
        jobs = [j for g in "ABCD" for j in [x for x in jobs if x[0] == g][:a.limit]]
    rt_obj = None
    outp = os.path.join(OUT, "speedup", "results.jsonl")
    done = set()
    if os.path.exists(outp):
        done = {json.loads(l)["id"] for l in open(outp)}
    f = open(outp, "a")
    with tempfile.TemporaryDirectory() as top:
        rt_obj = os.path.join(top, "rt.o")
        sh([LLVM + "/clang", "-O3", "-w", "-c", os.path.join(OUT, "runtime", "gauss_runtime.c"), "-o", rt_obj])
        for i, (grp, r) in enumerate(jobs):
            kid = r["id"]
            if kid in done:
                continue
            res = {"id": kid, "group": grp, "category": r["category"]}
            bdir = os.path.join(OUT, "bench", kid)
            truth = {n: v for n, v in json.load(open(os.path.join(bdir, "run.json")))["values"]}
            ns = sorted(n for n in truth if 0 <= n <= 23)
            ret, par = (s.strip() for s in SIG.search(open(os.path.join(bdir, "kernel.c")).read()).groups())
            # sub_ub: the substitute overflows an intermediate at the kernel's type somewhere past
            # the substitute's check range start; kept (the harness still checks every timed value)
            if grp in "AB" and chk.get(kid, {}).get("status") not in ("equal", "sub_ub"):
                res["skipped"] = "substitute check: %s" % chk.get(kid, {}).get("status")
                f.write(json.dumps(res) + "\n"); f.flush()
                continue
            d = tempfile.mkdtemp(dir=top)
            try:
                objs = {}
                objs["O3"], it_o3 = kernel_obj(bdir, d, "default<O3>", "O3")
                objs["noscev"], it_nos = kernel_obj(bdir, d, nos, "noscev")
                res["loop_after"] = {"O3": it_o3, "noscev": it_nos}
                fns = {"O3": "gauss_k", "noscev": "gauss_k"}
                if grp in "AB":
                    t = types[kid]
                    off, num, den, b = (int(x) for x in TR.match(t["transform"]).groups())
                    aa = t["impl"].split("__")[0]
                    off += int(re.search(r"Offset:\s*(-?\d+)", open(os.path.join(OUT, "impl", "implementations", aa + ".c")).read()).group(1))
                    ip = os.path.abspath(os.path.join(OUT, "impl", "inst", t["impl"] + ".cpp"))
                    open(os.path.join(d, "sub.cpp"), "w").write(SUB_CPP % dict(impl_path=ip, ret=ret, par=par, impl=t["impl"],
                                                                                off=off, num=num, den=den, b=b))
                    sh([LLVM + "/clang++", "-std=c++17", "-O3", "-w", "-c", os.path.join(d, "sub.cpp"), "-o", os.path.join(d, "sub.o")])
                    objs["sub"] = os.path.join(d, "sub.o")
                    fns["sub"] = "gauss_sub"
                    res["impl"] = t["impl"]
                res["times_ns"], res["wrong"] = {}, {}
                for v, obj in objs.items():
                    h = os.path.join(d, "h_%s.c" % v)
                    open(h, "w").write(HARNESS_C % dict(ret=ret, par=par, fn=fns[v]))
                    exe = os.path.join(d, "x_" + v)
                    sh([LLVM + "/clang++", "-O2", "-w", "-x", "c", h, "-x", "none"] + obj.split() + [rt_obj, "-o", exe])
                    out = run(exe, ns, a)
                    res["times_ns"][v] = {n: t for n, (val, t) in out.items()}
                    res["wrong"][v] = [n for n, (val, t) in out.items() if val != truth[n]]
            except Exception as e:  # noqa: BLE001
                res["error"] = str(e)[-800:]
            f.write(json.dumps(res) + "\n"); f.flush()
            print("%d/%d %s %s" % (i + 1, len(jobs), grp, kid[:70]), file=sys.stderr)


if __name__ == "__main__":
    main()
