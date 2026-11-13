#!/usr/bin/env python3
"""
compare_gauss_clang.py -- GAUSS vs clang -O3 on the selected kernels.

Inputs (all under --out):
  manifest.jsonl      build_gauss_bench.py summarize (ground truth, selection)
  clang_o3.jsonl      clang_o3_detect.py
  gauss_kernel.jsonl  run_gauss_kernels.py

Per selected kernel:

  clang       eliminated    no loop/recursion left after O3 without unrolling
              unrolled_only only full unrolling removed it (not counted as success)
              remains / no_loop / compile_error ...
  GAUSS       found         some reported region's samples agree with the ground truth
                            (>= min(12, #valid) shared inputs, no disagreement)
              matched       such a region has a match
              correct       its first-listed match, evaluated from the database terms,
                            reproduces the ground truth on every valid input
              any_correct   some listed match (not only the first) does
              loose         any region at all matched (what `score --mode kernel` counts)

A kernel counts for clang when it's `eliminated`, and for GAUSS when it's `correct`.
Whether GAUSS's replacement is loop-free isn't checked here: matches are listed in
compare_gauss_clang.csv (A-number, transform, name) for checking by hand.

Categories, from the ground-truth values on the longest run of consecutive valid n:
  polynomial    degree >= 2 (finite differences vanish, with >= 2 extra points confirming)
  quasi_polynomial  polynomial on each residue class mod 2, 3 or 4 (floor(n/2), n^2 + n mod 3)
  exponential   C-finite but none of the above: a linear recurrence with constant
                coefficients, order <= 6, confirmed on >= 3 more equations than unknowns
                (2^n, Fibonacci, n*2^n, ...)
  piecewise     one break point between pieces of the kinds above: eventually constant,
                a loop whose trip count saturates at a fixed bound (`while (n <= 10)`),
                special-cased first terms
  other         none of the above (gcd, isqrt, digit sums, primes, factorials, ...)
  affine        degree <= 1 on the run (normally removed by selection)

output_scope is `global` when the output variable is declared at file scope. GAUSS
doesn't take globals as region outputs, so those kernels are out of its reach.

Writes compare_gauss_clang.csv and compare_gauss_clang_report.txt.
"""
import argparse
import csv
import json
import os
import re
import sys
from fractions import Fraction

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from run_gauss_kernels import load_db, apply_match, PROJECT  # noqa: E402

MIN_OVERLAP = 12


# ---------------------------------------------------------------- categories

def longest_run(values):
    best, cur = [], []
    for n, v in values:
        if cur and n != cur[-1][0] + 1:
            cur = []
        cur.append((n, v))
        if len(cur) > len(best):
            best = list(cur)
    return [v for _, v in best]


def poly_degree(s, extra=2):
    """Degree if s is a polynomial in n confirmed by >= extra points beyond degree+1, else None."""
    d, cur = 0, list(s)
    while cur:
        if all(x == 0 for x in cur):
            deg = d - 1
            return max(deg, 0) if len(s) >= max(deg, 0) + 1 + extra else None
        cur = [b - a for a, b in zip(cur, cur[1:])]
        d += 1
    return None


def solve_consistent(rows):
    """rows: [coeffs + [rhs]] over Fractions. True if the system has a solution."""
    m = [list(map(Fraction, r)) for r in rows]
    ncol = len(m[0]) - 1
    r = 0
    for c in range(ncol):
        p = next((i for i in range(r, len(m)) if m[i][c] != 0), None)
        if p is None:
            continue
        m[r], m[p] = m[p], m[r]
        for i in range(len(m)):
            if i != r and m[i][c] != 0:
                f = m[i][c] / m[r][c]
                m[i] = [a - f * b for a, b in zip(m[i], m[r])]
        r += 1
    return all(any(x != 0 for x in row[:-1]) or row[-1] == 0 for row in m)


def c_finite_order(s, max_order=6, extra=3):
    for r in range(1, max_order + 1):
        rows = [s[i:i + r] + [s[i + r]] for i in range(len(s) - r)]
        if len(rows) < r + extra:
            return None
        if solve_consistent(rows):
            return r
    return None


def quasi_polynomial(s):
    """Polynomial (degree <= 3) on each residue class mod p, p = 2..4: floor(n/2), n^2 + n mod 3, ..."""
    for p in range(2, 5):
        subs = [s[r::p] for r in range(p)]
        if min(map(len, subs)) >= 5 and all((poly_degree(t, extra=1) or 0) <= 3 and poly_degree(t, extra=1) is not None
                                            for t in subs):
            return True
    return False


def kind(s):
    d = poly_degree(s)
    if d is not None:
        return "affine" if d <= 1 else "polynomial"
    if quasi_polynomial(s):
        return "quasi_polynomial"
    if c_finite_order(s) is not None:
        return "exponential"
    return None


def piece_ok(s):
    return len(s) <= 3 or poly_degree(s, extra=1) is not None or c_finite_order(s, max_order=2, extra=1) is not None


def split_fits(s, kinds):
    """One break point: the longer piece is one of `kinds` (confirmed), the shorter is short or simple."""
    for b in range(1, len(s)):
        a, c = s[:b], s[b:]
        long_, short = (a, c) if len(a) >= len(c) else (c, a)
        if kind(long_) in kinds and piece_ok(short):
            return True
    return False


def category(values):
    s = longest_run(values)
    k = kind(s)
    if k in ("affine", "polynomial", "quasi_polynomial"):
        return k
    # eventually constant, saturating at a fixed bound, special-cased first terms, ...
    if split_fits(s, ("affine", "polynomial", "quasi_polynomial")):
        return "piecewise"
    if k == "exponential":
        return k
    if split_fits(s, ("exponential",)):
        return "piecewise"
    return "other"


def output_is_global(kernel_c, var):
    """True if `var` is declared at file scope (brace depth 0) in the kernel source."""
    depth, top = 0, []
    for ch in re.sub(r"/\*.*?\*/|//[^\n]*|^#(?:[^\n]*\\\n)*[^\n]*", " ", kernel_c, flags=re.S | re.M):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            ch = ";"
        if depth == 0:
            top.append(ch)
    for stmt in "".join(top).split(";"):
        m = re.search(r"\b%s\b" % re.escape(var), stmt)
        if m and "(" not in stmt[:m.start()] and re.match(r"\s*(static\s+|extern\s+|volatile\s+|const\s+)*"
                                                           r"(unsigned|signed|int|long|short|char|_Bool|size_t)\b", stmt):
            return True
    return False


# ---------------------------------------------------------------- GAUSS side

def agree(samples, truth, need):
    shared = [n for n in samples if n in truth]
    return len(shared) >= need and all(samples[n] == truth[n] for n in shared)


def as_map(pairs):
    return {int(n): int(v) for n, v in (pairs or [])}


def judge_gauss(regions, truth, db, ns):
    need = min(MIN_OVERLAP, len(truth))
    res = {"found": False, "matched": False, "correct": False, "any_correct": False,
           "loose": any(r.get("match") for r in regions), "match": None, "region": ""}
    for r in regions:
        if not agree(as_map(r["samples"]), truth, need):
            continue
        res["found"] = True
        if not r.get("matches"):
            continue
        ok = []
        for m in r["matches"]:
            terms = db.get(m["oeis"])
            if terms is None:
                ok.append(False)
                continue
            # correct on every valid input: all of them evaluable and equal
            ok.append(agree(as_map(apply_match(m, terms, ns)), truth, len(truth)))
        better = ok[0] and not res["correct"]
        if not res["matched"] or better:
            res.update(matched=True, match=r["matches"][0], region=r["region"])
        res["correct"] = res["correct"] or ok[0]
        res["any_correct"] = res["any_correct"] or any(ok)
    return res


# ---------------------------------------------------------------- report

def table(title, rows, key, order=None):
    cols = ["kernels", "clang", "unroll", "GAUSS", "both", "clang_only", "GAUSS_only", "neither", "G_found", "G_anyok", "G_loose"]
    lines = [title, "%-12s " % key + " ".join("%10s" % c for c in cols)]
    groups = {}
    for r in rows:
        groups.setdefault(r[key], []).append(r)
    keys = order if order else sorted(groups)
    for g in [k for k in keys if k in groups] + ["ALL"]:
        rs = rows if g == "ALL" else groups[g]
        cl = [r["clang_status"] == "eliminated" for r in rs]
        ga = [r["gauss_correct"] for r in rs]
        vals = [len(rs), sum(cl), sum(r["clang_status"] == "unrolled_only" for r in rs), sum(ga),
                sum(a and b for a, b in zip(cl, ga)), sum(a and not b for a, b in zip(cl, ga)),
                sum(b and not a for a, b in zip(cl, ga)), sum(not a and not b for a, b in zip(cl, ga)),
                sum(r["gauss_found"] for r in rs), sum(r["gauss_any_correct"] for r in rs),
                sum(r["gauss_loose"] for r in rs)]
        lines.append("%-12s " % g + " ".join("%10d" % v for v in vals))
    return "\n".join(lines) + "\n"


TOOLS = ["clang", "GAUSS", "CHORA", "CRA"]


def tool_hits(r):
    """Which tools found this kernel's closed form."""
    return {"clang": r["clang_status"] == "eliminated", "GAUSS": r["gauss_correct"],
            "CHORA": r["chora"] == "found", "CRA": r["cra"] == "found"}


def tools_table(title, rows, key, order=None):
    """Per tool: kernels it handles; any = some tool does; only_X = X and no other tool does."""
    cols = ["kernels"] + TOOLS + ["any", "none"] + ["only_" + t for t in TOOLS]
    lines = [title, "%-12s " % key + " ".join("%9s" % c[:9] for c in cols)]
    groups = {}
    for r in rows:
        groups.setdefault(r[key], []).append(r)
    keys = order if order else sorted(groups)
    for g in [k for k in keys if k in groups] + ["ALL"]:
        rs = rows if g == "ALL" else groups[g]
        hits = [tool_hits(r) for r in rs]
        vals = [len(rs)] + [sum(h[t] for h in hits) for t in TOOLS]
        vals += [sum(any(h.values()) for h in hits), sum(not any(h.values()) for h in hits)]
        vals += [sum(h[t] and sum(h.values()) == 1 for h in hits) for t in TOOLS]
        lines.append("%-12s " % g + " ".join("%9d" % v for v in vals))
    return "\n".join(lines) + "\n"


def load_tool_results(out):
    """{(tool, id): status} from tool_results/duet.json, if present."""
    res = {}
    p = os.path.join(out, "tool_results", "duet.json")
    if os.path.exists(p):
        for r in json.load(open(p)):
            res[(r["tool"], r["id"])] = r["status"]
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True)
    ap.add_argument("--tag", default="", help="variant run: reads gauss_kernel<TAG>.jsonl, writes compare_gauss_clang<TAG>.*")
    ap.add_argument("--db", default=os.path.join(PROJECT, "data", "raw_sequences.bin"))
    ap.add_argument("--lo", type=int, default=0)
    ap.add_argument("--hi", type=int, default=23)
    args = ap.parse_args()
    out = args.out

    manifest = [json.loads(l) for l in open(os.path.join(out, "manifest.jsonl")) if l.strip()]
    sel = [m for m in manifest if m["selected"]]
    clang = {r["id"]: r for r in (json.loads(l) for l in open(os.path.join(out, "clang_o3.jsonl")) if l.strip())}
    gauss = {}
    for l in open(os.path.join(out, "gauss_kernel%s.jsonl" % args.tag)):
        if l.strip():
            r = json.loads(l)
            gauss.setdefault(r["bench"], []).append(r)
    tool_res = load_tool_results(out)
    db = load_db(args.db)
    ns = list(range(args.lo, args.hi + 1))

    missing_clang = [m["id"] for m in sel if m["id"] not in clang]
    llvm = sorted({c.get("llvm", "?") for c in clang.values()})
    rows = []
    for m in sel:
        values = sorted((int(n), int(v)) for n, v in m["run"]["values"])
        truth = dict(values)
        c = clang.get(m["id"], {})
        g = judge_gauss(gauss.get(m["id"], []), truth, db, ns)
        mt = g["match"]
        rows.append({
            "id": m["id"], "source": m["source"], "category": category(values), "n_valid": len(truth),
            "output_scope": "global" if output_is_global(
                open(os.path.join(out, "bench", m["id"], "kernel.c")).read(), m["output_var"]) else "local",
            "clang_status": c.get("status", "missing"),
            "clang_external_calls": ";".join((c.get("O3nu") or {}).get("external_calls", [])),
            "gauss_found": g["found"], "gauss_matched": g["matched"], "gauss_correct": g["correct"],
            "gauss_any_correct": g["any_correct"], "gauss_loose": g["loose"],
            "chora": tool_res.get(("chora", m["id"]), "not_run"),
            "cra": tool_res.get(("cra", m["id"]), "not_run"),
            "oeis": mt["oeis"] if mt else "",
            "transform": "(%d %d/%d %d)" % (mt["offset"], mt["num"], mt["den"], mt["b"]) if mt else "",
            "oeis_name": mt["name"] if mt else "", "region": g["region"],
            "removed_assertions": " ; ".join(m.get("removed_assertions") or [])[:300],
        })

    with open(os.path.join(out, "compare_gauss_clang%s.csv" % args.tag), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    looped = [r for r in rows if r["clang_status"] in ("eliminated", "unrolled_only", "remains")]
    rep = ["GAUSS vs clang -O3, selected kernels (%s)" % ", ".join(llvm), "",
           "clang      = eliminated: no loop/recursion after O3 without unrolling",
           "unroll     = clang removed it only by full unrolling (not a success)",
           "GAUSS      = a region agreeing with ground truth, whose first-listed match reproduces",
           "             the ground truth on every valid input",
           "G_found    = GAUSS reported a region agreeing with ground truth (matched or not)",
           "G_anyok    = some listed match (not only the first) is correct",
           "G_loose    = GAUSS matched some region of the kernel (score --mode kernel's 'matched')", ""]
    if missing_clang:
        rep.append("WARNING: %d selected kernels have no clang result (run clang_o3_detect.py on selected.txt)\n" % len(missing_clang))
    order = ["polynomial", "quasi_polynomial", "exponential", "piecewise", "other", "affine"]
    rep.append(table("Kernels with a loop or recursion, by category", looped, "category", order))
    rep.append(table("Kernels with a loop or recursion, by suite", looped, "source"))
    rep.append("GAUSS doesn't take global variables (e.g. ICRA/CHORA's __cost) as region outputs:\n")
    rep.append(table("Kernels with a loop or recursion, by output scope", looped, "output_scope"))
    rep.append(table("Local outputs only, by category", [r for r in looped if r["output_scope"] == "local"],
                     "category", order))
    rep.append(table("All selected kernels, by clang status", rows, "clang_status"))
    if tool_res:
        rep += ["",
                "Closed forms found by each tool (kernels with a loop or recursion)",
                "CHORA, CRA = duet -chora / -cra prove the ground-truth value at every valid n",
                "             (tool_runners/run_duet.py); CRA is ICRA's intraprocedural analysis",
                "any/none   = some tool / no tool;  only_X = X and none of the others", ""]
        rep.append(tools_table("By category", looped, "category", order))
        rep.append(tools_table("By suite", looped, "source"))
        st = {}
        for t in ("chora", "cra"):
            for r in looped:
                st.setdefault(t, {}).setdefault(r[t], 0)
                st[t][r[t]] += 1
        rep.append("Tool statuses: " + "; ".join("%s %s" % (t, dict(sorted(v.items()))) for t, v in st.items()) + "\n")
    report = "\n".join(rep)
    with open(os.path.join(out, "compare_gauss_clang%s_report.txt" % args.tag), "w") as f:
        f.write(report)
    print(report)


if __name__ == "__main__":
    main()
