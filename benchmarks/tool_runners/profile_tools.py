#!/usr/bin/env python3
"""Time and memory of clang -O3, GAUSS, CHORA and CRA on the selected kernels.

Each tool is rerun from scratch under the same configuration as the benchmark run
(the cached results are not touched). Every process is measured by os.wait4 on it,
so CPU time and peak RSS include the children it waited for (clang's cc1).

  clang   `clang -O3 -c kernel.c` with clang_o3_shim.h (a real -O3 compile; the
          detector's extra -disable-loop-unrolling pass is not counted). Repeated
          --clang-reps times; the median wall time is kept.
  gauss   the three steps of run_gauss_kernels.py: clang -O0 -g -emit-llvm,
          llvm-link with the runtime, then build/main (OEIS_THREADS=1). build/main
          runs with OEIS_STATS, so its phase times (database load, sampling,
          matching) and peak RSS come from GAUSS itself as well.
  chora,  duet on harness.c, then harness_neg.c when the first proves something:
  cra     the same two runs run_duet.py needs for a verdict. Times add, peak RSS is
          the larger of the two. Same timeout and address-space cap as the
          benchmark run (300 s, --mem-gb).

Each record also says whether the run's output matched the cached benchmark output,
so a timing run that behaved differently shows up.

Writes <out>/profile/<tool>.jsonl (one line per kernel; existing lines are kept,
so the script resumes). Summaries: profile_summary.py.
"""
import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BENCH = os.path.dirname(HERE)
PROJECT = os.path.dirname(BENCH)
sys.path.insert(0, BENCH)
import clang_o3_detect as cod      # noqa: E402
import run_gauss_kernels as rgk     # noqa: E402

LLVM = "/storage/home/hcoda1/7/mdavis438/scratch/OEISProject/tools/llvm-21-release/bin"
DUET = "/storage/home/hcoda1/7/mdavis438/tools/duet-jbreck/duet.exe"
MAIN = os.path.join(PROJECT, "build", "main")
DB = os.path.join(PROJECT, "data", "raw_sequences.bin")
META = os.path.join(PROJECT, "data", "sequence_meta.tsv")


def measure(cmd, timeout, cwd=None, env=None, mem_gb=None):
    """Run cmd; return (output, {wall_s, user_s, sys_s, peak_rss_mb, rc}).

    No preexec_fn and no helper thread (Python code between fork and exec can
    deadlock the child): the memory cap goes through prlimit(1), which execs the
    command in the same process, and the timeout is a wait4 poll.
    """
    if mem_gb:
        cmd = ["prlimit", "--as=%d" % (mem_gb * 2 ** 30), "--"] + cmd
    with tempfile.TemporaryFile("w+") as out:
        t0 = time.monotonic()
        p = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out,
                             stderr=subprocess.STDOUT, start_new_session=True)
        killed, nap = False, 0.0005
        while True:
            pid, status, ru = os.wait4(p.pid, os.WNOHANG)
            if pid:
                break
            if not killed and time.monotonic() - t0 > timeout:
                killed = True
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            time.sleep(nap)
            nap = min(nap * 1.5, 0.05)
        wall = time.monotonic() - t0
        p.returncode = rc = (-os.WTERMSIG(status) if os.WIFSIGNALED(status) else os.WEXITSTATUS(status))
        out.seek(0)
        text = out.read()
    return text, {"wall_s": round(wall, 4), "user_s": round(ru.ru_utime, 4), "sys_s": round(ru.ru_stime, 4),
                  "peak_rss_mb": round(ru.ru_maxrss / 1024, 1), "rc": "timeout" if killed else rc}


def sha(text):
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()


def prof_clang(bdir, a):
    shim = os.path.abspath(os.path.join(a.out, "runtime", "clang_o3_shim.h"))
    runs = []
    with tempfile.TemporaryDirectory() as tmp:
        for _ in range(a.clang_reps):
            _, m = measure([os.path.join(LLVM, "clang")] + cod.CFLAGS +
                           ["-O3", "-include", shim, "-c", "kernel.c", "-o", os.path.join(tmp, "k.o")],
                           a.timeout, cwd=bdir)
            runs.append(m)
    runs.sort(key=lambda m: m["wall_s"])
    res = dict(runs[len(runs) // 2])
    res["wall_s_all"] = [m["wall_s"] for m in runs]
    res["peak_rss_mb"] = max(m["peak_rss_mb"] for m in runs)
    return res


def prof_gauss(bdir, a):
    rt = os.path.abspath(os.path.join(a.out, "runtime"))
    shim, rt_bc = os.path.join(rt, "gauss_shim.h"), os.path.join(rt, "gauss_runtime.O0g.bc")
    res = {}
    with tempfile.TemporaryDirectory() as tmp:
        kbc, lbc = os.path.join(tmp, "kernel.bc"), os.path.join(tmp, "kernel.linked.bc")
        _, res["compile"] = measure([os.path.join(LLVM, "clang")] + rgk.CFLAGS +
                                    ["-include", shim, "-c", "-emit-llvm", "kernel.c", "-o", kbc], a.timeout, cwd=bdir)
        _, res["link"] = measure([os.path.join(LLVM, "llvm-link"), kbc, rt_bc, "-o", lbc], a.timeout)
        if res["compile"]["rc"] or res["link"]["rc"]:
            res["status"] = "compile_error"
            return res
        stats = os.path.join(tmp, "stats")
        env = dict(os.environ, OEIS_THREADS="1", OEIS_VERBOSE="1", OEIS_STATS=stats)
        text, res["main"] = measure([MAIN, "-s", DB, "-m", META, lbc], a.gauss_timeout, env=env)
        ph = {}
        if os.path.exists(stats + ".phases.tsv"):
            for line in open(stats + ".phases.tsv"):
                k, _, v = line.rstrip("\n").partition("\t")
                try:
                    v = float(v)
                except ValueError:
                    pass
                ph[k] = v
        res["phases"] = ph
    cached = open(os.path.join(bdir, "gauss.out")).read().split("\n", 1)[1]
    # the whole output, minus the "loaded N sequences from <path>" line and the
    # temporary bitcode path in REGION lines
    norm = lambda t: [re.sub(r",[^,]*\.bc,", ",BC,", l) for l in t.splitlines() if not l.startswith("loaded ")]
    res["same_output"] = norm(text) == norm(cached)
    for k in ("wall_s", "user_s", "sys_s", "peak_rss_mb", "rc"):
        res[k] = res["main"][k]
    res["wall_s_total"] = round(sum(res[s]["wall_s"] for s in ("compile", "link", "main")), 4)
    res["status"] = "timeout" if res["rc"] == "timeout" else "ok" if res["rc"] == 0 else "exit_%s" % res["rc"]
    return res


def prof_duet(tool):
    flag = {"chora": "-chora", "cra": "-cra"}[tool]

    def run(bdir, a):
        hdir = os.path.join(os.path.abspath(a.out), "tool_runs", "duet", os.path.basename(bdir))
        res = {"files": {}}
        for harness, cached_name in (("harness.c", tool + ".out"), ("harness_neg.c", tool + ".neg.out")):
            if harness == "harness_neg.c" and not os.path.exists(os.path.join(hdir, cached_name)):
                break   # the benchmark run skipped the control too (nothing proved)
            with tempfile.TemporaryDirectory() as tmp:
                text, m = measure([DUET, flag, "-temp-dir", tmp, os.path.join(hdir, harness)],
                                  a.duet_timeout, cwd=tmp, mem_gb=a.mem_gb)
            old = open(os.path.join(hdir, cached_name)).read()
            old = old.split("\n", 2)[2] if old.startswith("DUET-RC") else old
            verdict = lambda t: [l for l in t.splitlines() if "Assertion on line" in l or " >> " in l or "errors total" in l]
            m["same_output"] = verdict(text) == verdict(old)
            res["files"][harness] = m
        fs = list(res["files"].values())
        for k in ("wall_s", "user_s", "sys_s"):
            res[k] = round(sum(f[k] for f in fs), 4)
        res["peak_rss_mb"] = max(f["peak_rss_mb"] for f in fs)
        res["rc"] = fs[0]["rc"]
        res["status"] = "timeout" if any(f["rc"] == "timeout" for f in fs) else "ok"
        res["same_output"] = all(f["same_output"] for f in fs)
        return res
    return run


PROFILERS = {"clang": prof_clang, "gauss": prof_gauss, "chora": prof_duet("chora"), "cra": prof_duet("cra")}


def one(job):
    tool, kid, a = job
    bdir = os.path.join(os.path.abspath(a.out), "bench", kid)
    try:
        r = PROFILERS[tool](bdir, a)
    except Exception as e:      # keep going; the record says what failed
        r = {"status": "profiler_error", "error": repr(e)}
    r.update(id=kid, tool=tool, host=socket.gethostname())
    return r


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="gauss-bench")
    ap.add_argument("--ids", help="default: <out>/selected.txt")
    ap.add_argument("--tools", default="clang,gauss,chora,cra")
    ap.add_argument("--jobs", type=int, default=8)
    ap.add_argument("--timeout", type=int, default=120, help="clang / GAUSS compile steps")
    ap.add_argument("--gauss-timeout", type=int, default=300)
    ap.add_argument("--duet-timeout", type=int, default=300)
    ap.add_argument("--mem-gb", type=int, default=24, help="duet address-space cap")
    ap.add_argument("--clang-reps", type=int, default=5)
    a = ap.parse_args()
    ids = open(a.ids or os.path.join(a.out, "selected.txt")).read().split()
    pdir = os.path.join(a.out, "profile")
    os.makedirs(pdir, exist_ok=True)
    # Warm the page cache: the binaries live on Lustre, and a cold first run of each
    # is dominated by paging it in (84 s for clang, 27 s for the 1 GB build/main).
    # The warm-up runs are kept as the cold-start cost; GAUSS on a module with no
    # loops gives its fixed per-run cost (database load etc.).
    warm = {"host": socket.gethostname()}
    with tempfile.TemporaryDirectory() as tmp:
        c, bc = os.path.join(tmp, "empty.c"), os.path.join(tmp, "empty.bc")
        with open(c, "w") as f:
            f.write("int unused_fn(int x) { return x; }\n")
        _, warm["clang_cold"] = measure([os.path.join(LLVM, "clang"), "-O3", "-c", c, "-o", os.path.join(tmp, "e.o")], 600)
        _, warm["clang_emit_bc_cold"] = measure([os.path.join(LLVM, "clang"), "-O0", "-g", "-c", "-emit-llvm", c, "-o", bc], 600)
        _, warm["llvm_link_cold"] = measure([os.path.join(LLVM, "llvm-link"), bc, "-o", os.path.join(tmp, "l.bc")], 600)
        env = dict(os.environ, OEIS_THREADS="1")
        runs = [measure([MAIN, "-s", DB, "-m", META, bc], 600, env=env)[1] for _ in range(6)]
        warm["gauss_cold"] = runs[0]
        warm["gauss_empty_module"] = sorted(runs[1:], key=lambda m: m["wall_s"])[2]
        h = os.path.join(os.path.abspath(a.out), "tool_runs", "duet", ids[0], "harness.c")
        _, warm["duet_cold"] = measure([DUET, "-cra", "-temp-dir", tmp, h], 600, cwd=tmp, mem_gb=a.mem_gb)
    with open(os.path.join(pdir, "warmup.json"), "w") as f:
        json.dump(warm, f, indent=1)
    print("warm-up:", json.dumps(warm), flush=True)
    for tool in a.tools.split(","):
        path = os.path.join(pdir, tool + ".jsonl")
        done = set()
        if os.path.exists(path):
            done = {json.loads(l)["id"] for l in open(path) if l.strip()}
        todo = [(tool, i, a) for i in ids if i not in done]
        print("== %s: %d to run (%d done) at %s" % (tool, len(todo), len(done), time.ctime()), flush=True)
        t0 = time.time()
        with open(path, "a") as f, cf.ProcessPoolExecutor(max_workers=a.jobs) as ex:
            for k, r in enumerate(ex.map(one, todo), 1):
                f.write(json.dumps(r) + "\n")
                f.flush()
                if k % 100 == 0:
                    print("  %d/%d" % (k, len(todo)), flush=True)
        walls = [json.loads(l).get("wall_s") for l in open(path)]
        walls = [w for w in walls if w is not None]
        print("== %s done in %.0f s; median wall %.3f s" % (tool, time.time() - t0,
              statistics.median(walls) if walls else float("nan")), flush=True)


if __name__ == "__main__":
    main()
