#!/usr/bin/env python3
"""Run duet's CHORA (-chora) and CRA (-cra) on the harnesses from duet_harness.py.

A tool "found" a kernel's closed form when it proves every ground-truth assertion
in the harness (see duet_harness.py) and none of the negative control's off-by-one
assertions; a point proved in both is vacuous (e.g. ruled out by an assumption). This duet (jbreck's CHORA fork) has no
interprocedural ICRA (PLDI'17): -cra is the loop-oriented CRA analysis and does not
handle recursion; -chora does.

Output parsing:
  -chora  "Assertion on line L PASSED" / "FAILED" / "FAILED/INCONCLUSIVE" per assertion
  -cra    failing assertions as "file:L >> expr", then "N errors total"; every
          assertion not listed passed
Integers are mathematical in duet (no overflow), and the harness only asserts points
whose ground truth had no undefined behaviour, so that doesn't change verdicts here.

Writes <out>/tool_runs/duet/<id>/<tool>.out (cached; --force reruns) and
<out>/tool_results/duet.json.
"""
import argparse
import concurrent.futures as cf
import json
import os
import re
import resource
import subprocess
import tempfile
import time

DUET = "/storage/home/hcoda1/7/mdavis438/tools/duet-jbreck/duet.exe"
TOOLS = {"chora": ["-chora"], "cra": ["-cra"]}
MEM_GB = 24  # address-space cap per duet process (--mem-gb); exceeding it is "memout"
MEMOUT_MARKS = ("Out of memory", "Stack_overflow", 'Z3.Error("Object allocation failed")', 'Z3.Error("out of memory")')


def cached(out_path):
    """A cached output counts unless the process was killed (-9: the job's OOM killer)."""
    if not os.path.exists(out_path):
        return False
    with open(out_path) as f:
        text = f.read()
    return not text.startswith("DUET-RC: -9") and not any(m in text for m in MEMOUT_MARKS)


def limit_memory():
    b = MEM_GB * 2 ** 30
    resource.setrlimit(resource.RLIMIT_AS, (b, b))


def run_tool(job):
    hdir, tool, duet, timeout, force = job
    pos = run_file(hdir, tool, "harness.c", tool + ".out", duet, timeout, force)
    if pos.get("status") not in ("found", "partial"):
        return pos
    neg = run_file(hdir, tool, "harness_neg.c", tool + ".neg.out", duet, timeout, force)
    # a point counts only if the true value is proved and the off-by-one value isn't
    vacuous = set(neg.get("proved_n", []))
    pos["vacuous_n"] = sorted(vacuous)
    pos["neg_status"] = neg["status"]
    if neg["status"] in ("error", "timeout"):
        pos["status"] = "control_" + neg["status"]
        return pos
    good = [n for n in pos["proved_n"] if n not in vacuous]
    pos["proved_n"], pos["proved"] = good, len(good)
    pos["status"] = "found" if len(good) == pos["points"] else "partial" if good else "not_found"
    return pos


def run_file(hdir, tool, harness, out_name, duet, timeout, force):
    out_path = os.path.join(hdir, out_name)
    if not cached(out_path) or force:
        t0 = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                p = subprocess.run([duet] + TOOLS[tool] + ["-temp-dir", tmp, os.path.join(hdir, harness)],
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
                                   timeout=timeout, cwd=tmp, preexec_fn=limit_memory)
                text, rc = p.stdout, p.returncode
            except subprocess.TimeoutExpired as e:
                text, rc = (e.stdout or "") if isinstance(e.stdout, str) else "", "timeout"
        with open(out_path, "w") as f:
            f.write("DUET-RC: %s\nDUET-SECONDS: %.1f\n%s" % (rc, time.time() - t0, text))
    return parse(hdir, tool, out_path)


def parse(hdir, tool, out_path):
    info = json.load(open(os.path.join(hdir, "points.json")))
    lines = {int(k): n for k, n in info["assert_lines"].items()}
    text = open(out_path).read()
    rc = re.search(r"^DUET-RC: (\S+)", text, re.M).group(1)
    secs = float(re.search(r"^DUET-SECONDS: (\S+)", text, re.M).group(1))
    res = {"id": info["id"], "tool": tool, "points": len(lines), "seconds": secs}
    if not lines:
        return dict(res, status="no_points")
    if rc == "timeout":
        return dict(res, status="timeout")
    if rc == "-9" or any(m in text for m in MEMOUT_MARKS):
        return dict(res, status="memout")
    proved = set()
    if tool == "chora":
        verdicts = dict((int(l), v) for l, v in re.findall(r"Assertion on line (\d+) (PASSED|FAILED\S*)", text))
        if not verdicts:
            return dict(res, status="error", error=text[-400:])
        proved = {l for l, v in verdicts.items() if v == "PASSED" and l in lines}
    else:
        if not re.search(r"^\d+ errors total", text, re.M):
            return dict(res, status="error", error=text[-400:])
        failed = {int(l) for l in re.findall(r"^\S+?:(\d+) >> ", text, re.M)}
        proved = set(lines) - failed
    res["proved"] = len(proved)
    res["proved_n"] = sorted(lines[l] for l in proved)
    res["status"] = "found" if len(proved) == len(lines) else "partial" if proved else "not_found"
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="gauss-bench")
    ap.add_argument("--ids", help="file of kernel ids (default: <out>/selected.txt)")
    ap.add_argument("--duet", default=DUET)
    ap.add_argument("--tools", default="chora,cra")
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--jobs", type=int, default=8)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--mem-gb", type=int, default=MEM_GB)
    a = ap.parse_args()
    globals()["MEM_GB"] = a.mem_gb
    ids = open(a.ids or os.path.join(a.out, "selected.txt")).read().split()
    jobs = [(os.path.abspath(os.path.join(a.out, "tool_runs", "duet", i)), t, a.duet, a.timeout, a.force)
            for i in ids for t in a.tools.split(",")]
    jobs = [j for j in jobs if os.path.exists(os.path.join(j[0], "harness.c"))]
    results = []
    with cf.ProcessPoolExecutor(max_workers=a.jobs) as ex:
        for r in ex.map(run_tool, jobs):
            results.append(r)
    os.makedirs(os.path.join(a.out, "tool_results"), exist_ok=True)
    with open(os.path.join(a.out, "tool_results", "duet.json"), "w") as f:
        json.dump(results, f, indent=1)
    for t in a.tools.split(","):
        c = {}
        for r in results:
            if r["tool"] == t:
                c[r["status"]] = c.get(r["status"], 0) + 1
        print(t, dict(sorted(c.items())))


if __name__ == "__main__":
    main()
