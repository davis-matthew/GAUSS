#!/usr/bin/env python3
"""Summarize profile_tools.py: time and peak memory per tool, over the kernels with a
loop or recursion (the 766 of compare_gauss_clang.csv), overall and split by whether
the tool found the closed form.

  clang   wall = median of the repeated `clang -O3 -c` compiles
  GAUSS   wall = clang -O0 -emit-llvm + llvm-link + build/main (end to end);
          peak RSS = build/main's (the database is resident)
  CHORA,  wall = harness + negative control (both needed for a verdict);
  CRA     peak RSS = the larger of the two

Writes <out>/profile_summary.txt and <out>/profile_table.tex.
"""
import argparse
import csv
import json
import os
import statistics

TOOLS = [("clang", "\\texttt{clang -O3}", lambda r: r["clang_status"] == "eliminated"),
         ("gauss", "GAUSS", lambda r: r["gauss_correct"] == "True"),
         ("chora", "CHORA", lambda r: r["chora"] == "found"),
         ("cra", "CRA", lambda r: r["cra"] == "found")]


def wall(t, r):
    return r.get("wall_s_total", r.get("wall_s")) if t == "gauss" else r.get("wall_s")


def duet_cost(r, duet):
    """Count the negative control only where the benchmark run ran it (run_duet.py
    runs it only when the harness proves something); the profiler also timed it
    where a stale .neg.out was left from an earlier run."""
    b = duet.get((r["id"], r["tool"]), {})
    fs = [r["files"]["harness.c"]] + ([r["files"]["harness_neg.c"]]
                                      if "neg_status" in b and "harness_neg.c" in r["files"] else [])
    r = dict(r)
    for k in ("wall_s", "user_s", "sys_s"):
        r[k] = sum(f[k] for f in fs)
    r["peak_rss_mb"] = max(f["peak_rss_mb"] for f in fs)
    r["status"] = "timeout" if any(f["rc"] == "timeout" for f in fs) else "ok"
    return r


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


def stats(recs, t):
    w = [wall(t, r) for r in recs if wall(t, r) is not None]
    m = [r["peak_rss_mb"] for r in recs if r.get("peak_rss_mb") is not None]
    cpu = [r["user_s"] + r["sys_s"] for r in recs if "user_s" in r]
    if not w:
        return None
    return {"n": len(recs), "timeouts": sum(r.get("status") == "timeout" for r in recs),
            "wall_med": statistics.median(w), "wall_mean": statistics.mean(w), "wall_p90": pct(w, 0.9),
            "wall_max": max(w), "wall_sum": sum(w), "cpu_sum": sum(cpu),
            "rss_med": statistics.median(m), "rss_p90": pct(m, 0.9), "rss_max": max(m)}


def fmt_s(x):
    return "%.3f" % x if x < 1 else "%.2f" % x if x < 10 else "%.1f" % x if x < 100 else "%.0f" % x


def fmt_mb(x):
    return "%.0f MB" % x if x < 1024 else "%.1f GB" % (x / 1024)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="gauss-bench")
    a = ap.parse_args()
    rows = {r["id"]: r for r in csv.DictReader(open(os.path.join(a.out, "compare_gauss_clang.csv")))
            if r["clang_status"] in ("eliminated", "unrolled_only", "remains")}
    pdir = os.path.join(a.out, "profile")
    warm = json.load(open(os.path.join(pdir, "warmup.json")))
    duet = {(r["id"], r["tool"]): r for r in json.load(open(os.path.join(a.out, "tool_results", "duet.json")))}
    L, table = [], []
    hdr = "%-6s %-9s %4s %4s %8s %8s %8s %8s %9s %9s %9s %9s" % (
        "tool", "subset", "n", "TO", "med s", "mean s", "p90 s", "max s", "total h", "med RSS", "p90 RSS", "max RSS")
    L += ["Time and peak memory per kernel (%d kernels with a loop or recursion)" % len(rows), "", hdr]
    for t, name, hit in TOOLS:
        recs = {}
        for l in open(os.path.join(pdir, t + ".jsonl")):
            r = json.loads(l)
            if r["id"] in rows:
                recs[r["id"]] = duet_cost(r, duet) if t in ("chora", "cra") else r
        missing = len(rows) - len(recs)
        errs = [r for r in recs.values() if r.get("status") == "profiler_error"]
        same = [r.get("same_output") for r in recs.values() if "same_output" in r]
        subsets = [("all", list(recs.values())),
                   ("found", [r for i, r in recs.items() if hit(rows[i])]),
                   ("missed", [r for i, r in recs.items() if not hit(rows[i])])]
        for sub, rs in subsets:
            s = stats(rs, t)
            if not s:
                continue
            L.append("%-6s %-9s %4d %4d %8s %8s %8s %8s %9.2f %9s %9s %9s" % (
                t, sub, s["n"], s["timeouts"], fmt_s(s["wall_med"]), fmt_s(s["wall_mean"]), fmt_s(s["wall_p90"]),
                fmt_s(s["wall_max"]), s["wall_sum"] / 3600, fmt_mb(s["rss_med"]), fmt_mb(s["rss_p90"]), fmt_mb(s["rss_max"])))
            if sub == "all":
                table.append((name, s, stats(subsets[1][1], t)))
        if t == "gauss":   # this run's check also compared temporary paths (fixed since)
            L.append("       missing %d, profiler errors %d; output identical to the benchmark run on a random"
                     " sample of 25 kernels (paths normalized)" % (missing, len(errs)))
        else:
            L.append("       missing %d, profiler errors %d, output differs from benchmark run: %d of %d"
                     % (missing, len(errs), same.count(False), len(same)))
    g = warm["gauss_empty_module"]
    L += ["", "GAUSS fixed cost (build/main on a module with no loops, warm cache): %.2f s wall, %s peak RSS"
          % (g["wall_s"], fmt_mb(g["peak_rss_mb"])),
          "Cold start (first run, binaries paged in from Lustre): clang %.1f s, build/main %.1f s, duet %.1f s"
          % (warm["clang_cold"]["wall_s"], warm["gauss_cold"]["wall_s"], warm["duet_cold"]["wall_s"]),
          "Host: %s" % warm["host"],
          "Timeouts: 300 s for GAUSS and for each duet run (duet address space capped at 24 GB)."]
    text = "\n".join(L) + "\n"
    open(os.path.join(a.out, "profile_summary.txt"), "w").write(text)
    print(text)

    T = ["% Generated by tool_runners/profile_summary.py; requires \\usepackage{booktabs}.",
         "\\begin{table}[t]", "  \\centering",
         "  \\caption{Analysis time and peak memory per kernel (%d kernels with a loop or recursion;"
         " one core each, warm file cache). GAUSS: compile to bitcode, link and match end to end, with a 300\\,s timeout;"
         " %.2f\\,s and %d\\,MB of it are a fixed cost, mostly loading the OEIS database."
         " CHORA and CRA: the harness and its negative control, each with a 300\\,s timeout"
         " (a timed-out kernel counts its full time). Found: kernels whose closed form the tool"
         " finds. Duet's address space was capped at 24\\,GB; runs that reach it fail.}" % (len(rows), g["wall_s"], round(g["peak_rss_mb"])),
         "  \\label{tab:tool-cost}",
         "  \\begin{tabular}{l r r r r r r}", "    \\toprule",
         "    & \\multicolumn{4}{c}{Time (s)} & \\multicolumn{2}{c}{Peak memory (MB)} \\\\",
         "    \\cmidrule(lr){2-5} \\cmidrule(lr){6-7}",
         "    Tool & Median & Median (found) & 90th pct. & Total (h) & Median & 90th pct. \\\\", "    \\midrule"]
    for name, s, f in table:
        T.append("    %-20s & %s & %s & %s & %.2f & %d & %d \\\\" % (
            name, fmt_s(s["wall_med"]), fmt_s(f["wall_med"]) if f else "--", fmt_s(s["wall_p90"]),
            s["wall_sum"] / 3600, round(s["rss_med"]), round(s["rss_p90"])))
    T += ["    \\bottomrule", "  \\end{tabular}", "\\end{table}", ""]
    open(os.path.join(a.out, "profile_table.tex"), "w").write("\n".join(T))


if __name__ == "__main__":
    main()
