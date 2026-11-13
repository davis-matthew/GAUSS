#!/usr/bin/env python3
"""Extend short OEIS term lists to --upto terms using the sequence's definition, for the
sequences verify_gauss_matches.py could only check a few dozen terms deep. Each rule is a
function of the OEIS index n (the b-file's first column) and is checked against every term
OEIS lists before anything is written to <out>/bfiles_rule/<A>.txt."""
import argparse, os, sqlite3, sys, zlib
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from verify_gauss_matches import parse_bfile  # noqa: E402

def cf_sqrt_m2p1(m):          # sqrt(m^2+1) = [m; 2m, 2m, ...]
    return lambda n: m if n == 0 else 2 * m

def blen(x):
    return x.bit_length()

RULES = {   # A-number: (rule, the definition it implements)
    "A168099": (lambda n: min(n + 9, 19), "#{m >= 1 : n-9 <= m <= n+9}"),
    "A168092": (lambda n: min(n + 2, 5), "#{m >= 1 : n-2 <= m <= n+2}"),
    "A168098": (lambda n: min(n + 8, 17), "#{m >= 1 : n-8 <= m <= n+8}"),
    "A101272": (lambda n: min(n, 6), "n for n <= 6, else 6"),
    "A130130": (lambda n: min(n, 2), "0, 1, then 2"),
    "A157532": (lambda n: 2 if n == 1 else 3, "2, then 3"),
    "A123932": (lambda n: 1 if n == 0 else 4, "1, then 4"),
    "A261012": (lambda n: (n > 0) - (n < 0), "sign(n)"),
    "A057427": (lambda n: int(n > 0), "1 if n > 0"),
    "A158411": (lambda n: min(n, 4), "four colour theorem: min(n, 4)"),
    "A021028": (lambda n: [0, 4, 1][n] if n < 3 else 6, "1/24 = 0.041666..."),
    "A040090": (cf_sqrt_m2p1(10), "sqrt(101) = [10; 20, 20, ...]"),
    "A040110": (cf_sqrt_m2p1(11), "sqrt(122) = [11; 22, ...]"),
    "A040210": (cf_sqrt_m2p1(15), "sqrt(226) = [15; 30, ...]"),
    "A040380": (cf_sqrt_m2p1(20), "sqrt(401) = [20; 40, ...]"),
    "A040462": (cf_sqrt_m2p1(22), "sqrt(485) = [22; 44, ...]"),
    "A040600": (cf_sqrt_m2p1(25), "sqrt(626) = [25; 50, ...]"),
    "A076938": (lambda n: n // 2, "floor(n/2)"),
    "A004526": (lambda n: n // 2, "floor(n/2)"),
    "A002265": (lambda n: n // 4, "floor(n/4)"),
    "A080513": (lambda n: (n + 1) // 2 + 1, "floor((n+1)/2) + 1"),
    "A152947": (lambda n: 1 + (n - 2) * (n - 1) // 2, "1 + (n-2)(n-1)/2"),
    "A010889": (lambda n: n % 10 + 1, "repeat 1..10"),
    "A005563": (lambda n: n * (n + 2), "n(n+2)"),
    "A135503": (lambda n: n * (n * n - 1) // 2, "n(n^2-1)/2"),
    "A000537": (lambda n: (n * (n + 1) // 2) ** 2, "(n(n+1)/2)^2"),
    "A070939": (lambda n: max(1, blen(n)), "binary length of n"),
    "A070941": (lambda n: blen(2 * n + 1), "binary length of 2n+1"),
    "A004258": (lambda n: (n - 1).bit_length() if n > 0 else 0, "ceiling(log2(n))"),
}

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default="gauss-bench")
    ap.add_argument("--bfiles", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "bfiles.sqlite"))
    ap.add_argument("--upto", type=int, default=10100)
    a = ap.parse_args()
    con = sqlite3.connect("file:%s?mode=ro" % a.bfiles, uri=True)
    for anum, (f, what) in RULES.items():
        r = con.execute("select data from bfiles where anum=?", (anum,)).fetchone()
        if r:
            d = r[0]
            try: d = zlib.decompress(d)
            except zlib.error: pass
            pts = parse_bfile(d.decode("utf-8", "replace"))
        else:
            pts = parse_bfile(open(os.path.join(a.out, "bfiles_extra", anum + ".txt")).read())
        bad = [(n, v, f(n)) for n, v in pts if f(n) != v]
        if bad:
            print("%s: rule '%s' disagrees with OEIS at %s; skipped" % (anum, what, bad[:3]))
            continue
        first = pts[0][0]
        with open(os.path.join(a.out, "bfiles_rule", anum + ".txt"), "w") as o:
            o.write("# %s extended by rule: %s (checked against all %d OEIS terms)\n" % (anum, what, len(pts)))
            for n in range(first, first + a.upto):
                o.write("%d %d\n" % (n, f(n)))
        print("%s: %d OEIS terms agree with '%s'; wrote %d" % (anum, len(pts), what, a.upto))

if __name__ == "__main__":
    main()
