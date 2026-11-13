#!/usr/bin/env python3
"""Instantiate the OEIS implementations (gauss-bench/impl/implementations/A*.c, written
for seq_t = oeis_big, idx_t = uint64_t) at each kernel's own types: seq_t = the kernel's
return type, idx_t = its input type. One file per (A-number, return type, input type)
in gauss-bench/impl/inst/, e.g. A000045__int__int.cpp defining

    extern "C" int A000045__int__int(int n);

Compiled as C++ (several implementations use lambdas or templates); C linkage so the C
kernels' harness can call them. Also writes gauss-bench/impl/kernel_types.tsv."""
import csv, os, re, subprocess, sys

OUT = "gauss-bench"
SRC = os.path.join(OUT, "impl", "implementations")
DST = os.path.join(OUT, "impl", "inst")
SIG = re.compile(r"^\s*([\w ]+?)\s+gauss_\w+\s*\(\s*([\w ]+?)\s+__gauss_n\s*\)", re.M)


def tag(t):
    return t.replace(" ", "_")


def main():
    os.makedirs(DST, exist_ok=True)
    rows = list(csv.DictReader(open(os.path.join(OUT, "speedup_kernels.tsv")), delimiter="\t"))
    combos, kt = set(), []
    for r in rows:
        m = SIG.search(open(os.path.join(OUT, "bench", r["kernel_id"], "kernel.c")).read())
        if not m:
            sys.exit("no signature in " + r["kernel_id"])
        ret, par = m.group(1).strip(), m.group(2).strip()
        fn = "%s__%s__%s" % (r["a_number"], tag(ret), tag(par))
        combos.add((r["a_number"], ret, par, fn))
        kt.append(dict(r, ret=ret, param=par, impl=fn))
    with open(os.path.join(OUT, "impl", "kernel_types.tsv"), "w") as f:
        w = csv.DictWriter(f, fieldnames=list(kt[0].keys()), delimiter="\t")
        w.writeheader()
        w.writerows(kt)
    bad = []
    for a, ret, par, fn in sorted(combos):
        t = open(os.path.join(SRC, a + ".c")).read()
        n_seq = len(re.findall(r"^typedef .* seq_t;$", t, re.M))
        n_idx = len(re.findall(r"^typedef .* idx_t;$", t, re.M))
        assert n_seq == 1 and n_idx == 1, a
        t = t.replace('#include "oeis_big.hpp"\n', "")
        t = re.sub(r"^typedef .* seq_t;$", "typedef %s seq_t;" % ret, t, flags=re.M)
        t = re.sub(r"^typedef .* idx_t;$", "typedef %s idx_t;\nextern \"C\" seq_t %s(idx_t n);" % (par, fn),
                   t, count=1, flags=re.M)
        assert len(re.findall(r"\b%s_big\b" % a, t)) >= 1, a
        t = re.sub(r"\b%s_big\b" % a, fn, t)
        t = t.replace("instantiated with seq_t = an arbitrary-precision integer (oeis_big), idx_t = uint64_t",
                      "re-instantiated by instantiate_impls.py with seq_t = %s, idx_t = %s" % (ret, par))
        p = os.path.join(DST, fn + ".cpp")
        open(p, "w").write(t)
        c = subprocess.run([sys.argv[1] if len(sys.argv) > 1 else "clang++", "-std=c++17", "-O3", "-c", p,
                            "-o", p[:-4] + ".o"], stderr=subprocess.PIPE, universal_newlines=True)
        if c.returncode:
            bad.append((fn, c.stderr[:600]))
    print("%d kernels, %d instantiations, %d failed to compile" % (len(kt), len(combos), len(bad)))
    for fn, e in bad:
        print("==", fn, "\n", e)


if __name__ == "__main__":
    main()
