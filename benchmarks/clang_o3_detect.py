#!/usr/bin/env python3
"""
clang_o3_detect.py -- the clang -O3 baseline for the GAUSS benchmark suite.

For each kernel (bench/<id>/kernel.c), compile it the way `clang -O3` would and
check whether the loop survives. A kernel whose loops and recursion are gone
after O3 had its result computed without iterating, i.e. LLVM found a closed
form (ScalarEvolution final-value replacement, IndVarSimplify, loop deletion,
tail-recursion elimination + the above, ...).

Each kernel is optimized twice:

  O3      opt -passes='default<O3>'                           (what clang -O3 does)
  O3nu    same, with -disable-loop-unrolling                  (no full unroll / peel)

A loop that's gone under O3 but not under O3nu was only fully unrolled, which
happens when its trip count has a small constant bound. That's not a closed form,
so it's reported separately.

"The loop is still there" means: some function reachable from gauss_k through
direct calls has a cycle in its CFG (a loop, or an irreducible cycle), or the
reachable call graph has a cycle (recursion). This is computed from the IR text,
not from LoopInfo, so it's per function and counts irreducible cycles too.

Two externals get special treatment (see SHIM):
  __gauss_assume(c)  is `if (!c) __builtin_unreachable()`. An input that violates
                     an assumption is outside the program's domain for GAUSS too
                     (it's recorded as `invalid`), and an opaque call in the loop
                     body would otherwise stop LLVM from deleting the loop.
  __gauss_ipow(b,e)  stays external but is declared `const`. It stands in for the
                     source's power operator, so its loop isn't the program's.
Other externals (e.g. a __VERIFIER_nondet_int() read inside the loop) are left
opaque, and listed in `external_calls`.

Usage:
  python3 clang_o3_detect.py --out gauss-bench --jobs 32
  python3 clang_o3_detect.py --out gauss-bench --ids gauss-bench/selected.txt --keep-ir

Use the LLVM that GAUSS (build/main) is built against, so both sides get the same
ScalarEvolution: --llvm-bin defaults to the LLVM 21.1.0 release build on PACE.

Writes bench/<id>/clang_o3.json (cache; redone with --force, a different LLVM or a changed kernel),
<out>/clang_o3.jsonl (one record per kernel) and <out>/clang_o3_report.txt.

Python 3.6+, standard library only.
"""
import argparse
import hashlib
import json
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import tempfile

SHIM = """/* clang_o3_shim.h -- force-included instead of gauss_shim.h for the O3 baseline. */
void __gauss_assume(int c) { if (!c) __builtin_unreachable(); }
long long __gauss_ipow(long long b, long long e) __attribute__((const));
"""

CFLAGS = ["-std=gnu11", "-w", "-Wno-error=implicit-function-declaration", "-Wno-error=parentheses",
          "-Wno-error=implicit-int", "-Wno-error=int-conversion"]

DEFAULT_LLVM_BIN = "/storage/home/hcoda1/7/mdavis438/scratch/OEISProject/tools/llvm-21-release/bin"

ENTRY = "gauss_k"
# calls that aren't iteration: intrinsics and the stand-ins above
IGNORE_CALLS = re.compile(r"^(llvm\.|__gauss_ipow$|__gauss_assume$)")


def write(path, text):
    with open(path, "w") as f:
        f.write(text)


# ---------------------------------------------------------------- IR analysis

DEFINE_RE = re.compile(r'^define\b[^@]*@("(?:[^"\\]|\\.)*"|[\w.$-]+)\(')
LABEL_RE = re.compile(r'^("(?:[^"\\]|\\.)*"|[\w.$-]+):')
TARGET_RE = re.compile(r'\blabel %("(?:[^"\\]|\\.)*"|[\w.$-]+)')
CALL_RE = re.compile(r'\b(?:call|invoke|callbr)\b.*?@("(?:[^"\\]|\\.)*"|[\w.$-]+)\(')
RET_RE = re.compile(r'^\s*ret\s+i\d+\s+(.+?)\s*$')


def parse_module(ll):
    """{name: {"blocks": {label: [succ]}, "entry": label, "calls": set, "body": [lines]}} for defined functions.
    The entry is the first block; it's unlabeled at -O0 but optimized IR may name it."""
    funcs, cur, block = {}, None, None
    for line in ll.splitlines():
        if cur is None:
            m = DEFINE_RE.match(line)
            if m and line.rstrip().endswith("{"):
                cur = {"blocks": {}, "entry": None, "calls": set(), "body": []}
                funcs[m.group(1).strip('"')] = cur
                block = None
            continue
        if line.startswith("}"):
            cur = None
            continue
        code = line.split(";", 1)[0]
        m = LABEL_RE.match(code)
        if m:
            block = m.group(1).strip('"')
            cur["blocks"].setdefault(block, [])
            cur["entry"] = cur["entry"] or block
            continue
        if not code.strip():
            continue
        if block is None:
            block = cur["entry"] = "<entry>"
            cur["blocks"][block] = []
        cur["body"].append(code.strip())
        cur["blocks"][block].extend(t.strip('"') for t in TARGET_RE.findall(code))
        for c in CALL_RE.findall(code):
            cur["calls"].add(c.strip('"'))
    return funcs


def back_edges(blocks, entry):
    """Number of DFS back edges in the CFG reachable from the entry (0 = acyclic)."""
    color, n = {}, 0
    stack = [(entry, iter(blocks.get(entry, [])))]
    color[entry] = 1
    while stack:
        b, it = stack[-1]
        for s in it:
            c = color.get(s, 0)
            if c == 1:
                n += 1
            elif c == 0 and s in blocks:
                color[s] = 1
                stack.append((s, iter(blocks[s])))
                break
        else:
            color[b] = 2
            stack.pop()
    return n


def analyze(ll):
    funcs = parse_module(ll)
    if ENTRY not in funcs:
        return None
    reach, todo, external = set(), [ENTRY], set()
    while todo:
        f = todo.pop()
        if f in reach:
            continue
        reach.add(f)
        for c in funcs[f]["calls"]:
            if IGNORE_CALLS.match(c):
                continue
            if c in funcs:
                todo.append(c)
            else:
                external.add(c)
    # recursion: a reachable function that reaches itself
    recursive = []
    for f in sorted(reach):
        seen, todo = set(), [c for c in funcs[f]["calls"] if c in funcs]
        while todo:
            g = todo.pop()
            if g == f:
                recursive.append(f)
                break
            if g not in seen:
                seen.add(g)
                todo.extend(c for c in funcs[g]["calls"] if c in funcs)
    loops = {f: back_edges(funcs[f]["blocks"], funcs[f]["entry"]) for f in sorted(reach)}
    loops = {f: n for f, n in loops.items() if n}
    entry = funcs[ENTRY]
    ret = None
    if len(entry["body"]) == 1:
        m = RET_RE.match(entry["body"][0])
        if m:
            v = m.group(1)
            ret = "const" if re.fullmatch(r"-?\d+", v) else "arg" if v.startswith("%") else None
    return {"loops": sum(loops.values()), "loops_by_function": loops, "recursive": recursive,
            "iterative": bool(loops or recursive), "external_calls": sorted(external),
            "functions": sorted(reach), "entry_insts": len(entry["body"]), "entry_returns": ret}


# ---------------------------------------------------------------- per kernel

def run_cmd(cmd, cwd=None):
    p = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True, timeout=300)
    return p.returncode, p.stderr


def classify(pre, o3, o3nu):
    if not pre["iterative"]:
        return "no_loop"
    if not o3nu["iterative"]:
        return "eliminated"
    if not o3["iterative"]:
        return "unrolled_only"
    return "remains"


def detect_one(job):
    bdir, clang, opt, shim, keep_ir, force, ver = job
    res_path = os.path.join(bdir, "clang_o3.json")
    with open(os.path.join(bdir, "kernel.c"), "rb") as f:
        ksha = hashlib.sha1(f.read()).hexdigest()
    if os.path.exists(res_path) and not force:
        with open(res_path) as f:
            r = json.load(f)
        if r.get("llvm") == ver and r.get("kernel_sha1") == ksha:
            return res_path
    res = {"id": os.path.basename(bdir), "llvm": ver, "kernel_sha1": ksha}
    with tempfile.TemporaryDirectory() as tmp:
        pre = os.path.join(tmp, "kernel.pre.ll")
        outs = {"O3": os.path.join(tmp, "kernel.O3.ll"), "O3nu": os.path.join(tmp, "kernel.O3nu.ll")}
        # -O3 -disable-llvm-passes: the IR clang -O3 would hand to the optimizer
        rc, err = run_cmd([clang] + CFLAGS + ["-O3", "-Xclang", "-disable-llvm-passes", "-include", shim,
                                              "-S", "-emit-llvm", "kernel.c", "-o", pre], cwd=bdir)
        if rc:
            res.update(status="compile_error", error=err[-1500:])
        else:
            for kind, extra in (("O3", []), ("O3nu", ["-disable-loop-unrolling"])):
                rc, err = run_cmd([opt, "-passes=default<O3>", "-S"] + extra + [pre, "-o", outs[kind]])
                if rc:
                    res.update(status="opt_error", error=err[-1500:])
                    break
        if "status" not in res:
            a = {"pre": analyze(open(pre).read())}
            for kind, path in outs.items():
                a[kind] = analyze(open(path).read())
            if None in a.values():
                res["status"] = "no_entry"
            else:
                res["status"] = classify(a["pre"], a["O3"], a["O3nu"])
                res.update(a)
            if keep_ir:
                for p in [pre] + list(outs.values()):
                    shutil.copy(p, bdir)
    write(res_path, json.dumps(res))
    return res_path


# ---------------------------------------------------------------- driver

STATUSES = ["eliminated", "unrolled_only", "remains", "no_loop", "compile_error", "opt_error", "no_entry"]


def load_manifest(out):
    path = os.path.join(out, "manifest.jsonl")
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return {r["id"]: r for r in (json.loads(l) for l in f if l.strip())}


def table(title, rows):
    lines = [title, "%-10s %7s " % ("source", "kernels") + " ".join("%13s" % s for s in STATUSES)]
    by = {}
    for r in rows:
        by.setdefault(r["source"], []).append(r)
    for src in sorted(by) + ["ALL"]:
        rs = rows if src == "ALL" else by[src]
        lines.append("%-10s %7d " % (src, len(rs)) +
                     " ".join("%13d" % sum(1 for r in rs if r["status"] == s) for s in STATUSES))
    it = [r for r in rows if r["status"] in ("eliminated", "unrolled_only", "remains")]
    if it:
        n = sum(1 for r in it if r["status"] == "eliminated")
        lines.append("eliminated / kernels with a loop or recursion: %d / %d (%.1f%%)" % (n, len(it), 100.0 * n / len(it)))
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True, help="the build_gauss_bench.py output directory")
    ap.add_argument("--ids", help="file of kernel ids to run (e.g. <out>/selected.txt); default: every kernel")
    ap.add_argument("--llvm-bin", default=DEFAULT_LLVM_BIN,
                    help="directory with clang and opt; should be the LLVM build/main uses (default: %(default)s)")
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    ap.add_argument("--keep-ir", action="store_true", help="copy kernel.{pre,O3,O3nu}.ll into each bench dir")
    ap.add_argument("--force", action="store_true", help="redo kernels that already have clang_o3.json")
    args = ap.parse_args()

    clang, opt = (os.path.join(args.llvm_bin, t) for t in ("clang", "opt"))
    if not (os.access(clang, os.X_OK) and os.access(opt, os.X_OK)):
        sys.exit("clang/opt not found in %s" % args.llvm_bin)
    ver = subprocess.run([clang, "--version"], stdout=subprocess.PIPE, universal_newlines=True).stdout.splitlines()[0]

    bench = os.path.join(args.out, "bench")
    if args.ids:
        ids = [l.strip() for l in open(args.ids) if l.strip()]
    else:
        ids = sorted(os.listdir(bench))
    dirs = [os.path.join(bench, i) for i in ids if os.path.exists(os.path.join(bench, i, "kernel.c"))]
    if len(dirs) != len(ids):
        print("warning: %d ids have no kernel.c" % (len(ids) - len(dirs)), file=sys.stderr)

    shim = os.path.abspath(os.path.join(args.out, "runtime", "clang_o3_shim.h"))
    write(shim, SHIM)
    jobs = [(d, clang, opt, shim, args.keep_ir, args.force, ver) for d in dirs]
    with multiprocessing.Pool(args.jobs) as pool:
        for k, _ in enumerate(pool.imap_unordered(detect_one, jobs, chunksize=4), 1):
            if k % 200 == 0 or k == len(jobs):
                print("%d/%d" % (k, len(jobs)), file=sys.stderr)

    manifest = load_manifest(args.out)
    rows = []
    for d in dirs:
        r = json.load(open(os.path.join(d, "clang_o3.json")))
        meta = json.load(open(os.path.join(d, "meta.json")))
        r["source"] = meta["source"]
        r["original_expectation"] = meta.get("original_expectation")
        m = manifest.get(r["id"])
        if m:
            r["selected"] = m.get("selected")
            r["shape"] = m.get("shape")
        rows.append(r)
    with open(os.path.join(args.out, "clang_o3.jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")

    report = "clang -O3 loop elimination (%s)\n\n" % ver
    report += ("eliminated     no loop or recursion left after O3, even without unrolling (closed form)\n"
               "unrolled_only  gone after O3 but still there with -disable-loop-unrolling\n"
               "remains        loop or recursion still reachable from gauss_k after O3\n"
               "no_loop        the kernel had no loop or recursion to begin with\n\n")
    report += table("All kernels run", rows)
    if manifest:
        report += "\n" + table("Selected kernels (selected.txt)", [r for r in rows if r.get("selected")])
    else:
        report += "\n(no manifest.jsonl yet: run `build_gauss_bench.py summarize` to restrict to selected kernels)\n"
    write(os.path.join(args.out, "clang_o3_report.txt"), report)
    print(report)


if __name__ == "__main__":
    main()
