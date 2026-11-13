#!/usr/bin/env python3
"""Build duet (ICRA/CHORA) harnesses for the selected GAUSS kernels.

For each kernel, harness.c is the kernel, preprocessed, followed by

    int main(void) {
      int n = __VERIFIER_nondet_int();
      T r = gauss_k(n);
      if (n == 0) __VERIFIER_assert(r == v0);    one line per valid ground-truth point
      ...
    }

ICRA and CHORA summarize gauss_k as one formula over all n, so proving every
assertion means that formula determines the output exactly at each of those
points: the tool found the closed form (on the sampled n). The kernel with its
global variables still at file scope (kernel.globals.c) is used where it exists,
since duet tracks globals more precisely than the pointer parameters that the
kernel-mode localization introduces.

Nondeterminism left in helper functions returned 0 when the ground truth was
computed, so those calls are replaced by 0 here.

harness_neg.c is a negative control with every expected value off by one.

Writes <out>/tool_runs/duet/<id>/{harness.c, harness_neg.c, points.json}.
"""
import argparse
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from build_gauss_bench import NONDET_RE, find_calls, match_close  # noqa: E402

PRELUDE = r"""
extern void __VERIFIER_assume(int cond);
extern void __VERIFIER_assert(int cond);
extern int __VERIFIER_nondet_int(void);
#define __gauss_assume(c) __VERIFIER_assume(c)
long long __gauss_ipow(long long b, long long e) { long long r = 1; while (e > 0) { r = r * b; e = e - 1; } return r; }
"""


def defines(text, name):
    """Is there a definition `type name(params) {` (not a call such as `if (name()) {`)?"""
    return re.search(r"[\w*]\s+\**\s*%s\s*\([^;{}()]*\)\s*\{" % re.escape(name), text) is not None


def strip_definitions(text, names):
    """Remove definitions of these functions (prototypes stay), so duet sees its built-ins."""
    for name in names:
        while True:
            m = re.search(r"(^|[;}\n])([^;{}\n]*\b%s\s*\([^;{}()]*\)\s*)\{" % re.escape(name), text)
            if not m:
                break
            lb = m.end() - 1
            rb = match_close(text, lb, "{", "}")
            if rb < 0:
                break
            text = text[:m.start(2)] + text[rb + 1:]
    return text


def zero_nondet_calls(text):
    """Replace calls to nondet functions the kernel doesn't define with 0 (their
    value when the ground truth was computed). Declarations are left alone."""
    names = sorted({m.group(1) for m in NONDET_RE.finditer(text) if not defines(text, m.group(1))})
    if not names:
        return text
    for _, a, b in reversed(list(find_calls(text, names))):
        text = text[:a] + "0" + text[b:]
    return text


def c_literal(v, otype):
    v = int(v)
    if otype.startswith("unsigned"):
        return "%dULL" % v
    return "%dLL" % v if not -2 ** 31 <= v < 2 ** 31 else str(v)


def build(bdir, odir, cpp, exclude=()):
    meta = json.load(open(os.path.join(bdir, "meta.json")))
    src = os.path.join(bdir, "kernel.globals.c")
    if not os.path.exists(src):
        src = os.path.join(bdir, "kernel.c")
    text = open(src).read()
    text = text[:text.find("#ifdef GAUSS_DRIVER")] if "#ifdef GAUSS_DRIVER" in text else text
    text = zero_nondet_calls(text)
    os.makedirs(odir, exist_ok=True)
    pre_in = os.path.join(odir, "pre_in.c")
    with open(pre_in, "w") as f:
        f.write(PRELUDE + text)
    p = subprocess.run([cpp, "-P", "-E", "-iquote", bdir, pre_in], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, universal_newlines=True)
    os.remove(pre_in)
    if p.returncode != 0:
        return {"id": meta["id"], "error": "preprocess: " + p.stderr[-500:]}
    # the kernel's headers may define these (the builder emptied their bodies)
    body = strip_definitions(p.stdout, ["__VERIFIER_assert", "__VERIFIER_assume"]).rstrip() + "\n"
    points = []
    for line in open(os.path.join(bdir, "values.csv")).read().split()[1:]:
        n, status, value = line.split(",", 2)
        if status == "ok" and int(n) not in exclude:
            points.append((int(n), value))
    ityp, otype = meta["input_type"], meta["output_type"]
    lines = body.splitlines()
    lines += ["int main(void) {",
              "  %s n = (%s)__VERIFIER_nondet_int();" % (ityp, ityp),
              "  %s r = gauss_k(n);" % otype]
    assert_lines = {}
    for n, v in points:
        lines.append("  if (n == %d) __VERIFIER_assert(r == %s);" % (n, c_literal(v, otype)))
        assert_lines[len(lines)] = n          # 1-based line of this assertion
    lines += ["  return 0;", "}"]
    with open(os.path.join(odir, "harness.c"), "w") as f:
        f.write("\n".join(lines) + "\n")
    # negative control: every expected value off by one, on the same lines. A sound tool
    # can't prove these at a reachable point, so a proof here means the point is vacuous.
    neg = list(lines)
    for ln, n in assert_lines.items():
        v = dict(points)[n]
        neg[ln - 1] = "  if (n == %d) __VERIFIER_assert(r == %s);" % (n, c_literal(int(v) + 1, otype))
    with open(os.path.join(odir, "harness_neg.c"), "w") as f:
        f.write("\n".join(neg) + "\n")
    info = {"id": meta["id"], "source_file": os.path.basename(src), "points": len(points),
            "excluded_points": sorted(exclude),
            "assert_lines": assert_lines}
    with open(os.path.join(odir, "points.json"), "w") as f:
        json.dump(info, f, indent=1)
    return info


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="gauss-bench")
    ap.add_argument("--ids", help="file of kernel ids (default: <out>/selected.txt)")
    ap.add_argument("--cpp", default="cpp")
    ap.add_argument("--exclude", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "duet_excluded_points.txt"),
                    help="lines `<id> <n> ...`: ground-truth points to leave out, e.g. where the harness compiled "
                         "natively fails its own assertion (uninitialized output). Default: %(default)s; '' for none")
    a = ap.parse_args()
    excl = {}
    if a.exclude:
        for line in open(a.exclude):
            f = line.split()
            if len(f) >= 2 and f[1].lstrip("-").isdigit():
                excl.setdefault(f[0], set()).add(int(f[1]))
    ids = open(a.ids or os.path.join(a.out, "selected.txt")).read().split()
    ok = bad = 0
    for i in ids:
        r = build(os.path.join(a.out, "bench", i), os.path.join(a.out, "tool_runs", "duet", i), a.cpp,
                  excl.get(i, set()))
        if "error" in r:
            bad += 1
            print("%s: %s" % (i, r["error"][:200]), file=sys.stderr)
        else:
            ok += 1
    print("%d harnesses written, %d failed" % (ok, bad))


if __name__ == "__main__":
    main()
