"""
variants.py -- the integer widths every database function is built at.

A function is written once, generically:

    seq_t a(idx_t n)

against two types the build supplies. `seq_t` holds the values; it is
instantiated at 8, 16, 32, 64 and 128 bits -- unsigned when the entry has the
`nonn` keyword (its terms are all >= 0), signed otherwise -- and as an
arbitrary-precision integer (runtime/oeis_big.hpp, the same code compiled as
C++). `idx_t` is the index: unsigned 64-bit when the offset is >= 0, signed
64-bit for the few hundred entries indexed from below zero.

Each variant is checked against every term it can represent. The
arbitrary-precision one can represent them all, so it is the reference;
the 64-bit one must be exact wherever the value fits; and for each width the
largest n through which it is exact goes into the file's Range line.
"""

from dataclasses import dataclass
from pathlib import Path

RUNTIME_DIR = Path(__file__).resolve().parent / "runtime"
WIDTHS = (8, 16, 32, 64, 128)


@dataclass(frozen=True)
class Variant:
    name: str            # u32, i64, big, ...
    ctype: str           # the C type of seq_t ("" for big)
    bits: int            # 0 for big
    signed: bool

    @property
    def big(self):
        return self.bits == 0

    def fits(self, v):
        if self.big:
            return True
        if self.signed:
            return -(1 << (self.bits - 1)) <= v < (1 << (self.bits - 1))
        return 0 <= v < (1 << self.bits)


def fixed(bits, signed):
    if bits == 128:
        ctype = "__int128" if signed else "unsigned __int128"
    else:
        ctype = f"{'' if signed else 'u'}int{bits}_t"
    return Variant(f"{'i' if signed else 'u'}{bits}", ctype, bits, signed)


BIG = Variant("big", "", 0, True)


def parse_variant(name):
    """'u32', 'i128', 'big' -> Variant."""
    if name == "big":
        return BIG
    if name[:1] in "ui" and name[1:].isdigit() and int(name[1:]) in WIDTHS:
        return fixed(int(name[1:]), name[0] == "i")
    raise ValueError(f"unknown width {name!r}: use u8..u128, i8..i128 or big")


def variants_for(entry):
    """The variants an entry is built at: unsigned widths for nonn entries."""
    signed = "nonn" not in entry.keywords
    return [fixed(b, signed) for b in WIDTHS] + [BIG]


def index_type(offset):
    return "uint64_t" if offset >= 0 else "int64_t"


# ── BUILD PIECES ───────────────────────────────────────────────────────────

def prelude(variant, idx_ctype):
    """Defines seq_t and idx_t ahead of the generated code."""
    if variant.big:
        return ("#include <stdint.h>\n#include \"oeis_big.hpp\"\n"
                f"typedef oeis_big seq_t;\ntypedef {idx_ctype} idx_t;\n"
                "seq_t a(idx_t n);\n")
    return (f"#include <stdint.h>\ntypedef {variant.ctype} seq_t;\ntypedef {idx_ctype} idx_t;\n"
            f"#define OEIS_SEQ_SIGNED {int(variant.signed)}\n"
            # declared ahead of the code, so a function defined with another
            # signature is a compile error rather than a silently wrong call
            "seq_t a(idx_t n);\n")


# Reads indices on stdin, prints `n value` per line, flushing each one so a
# crash or a timeout still shows exactly how far it got. Values are printed
# through 128-bit arithmetic, which holds every fixed width.
DRIVER_C = r"""
#include <stdio.h>
#include <stdlib.h>
static void put(seq_t v)
{
#if OEIS_SEQ_SIGNED
    __int128 s = v;
    unsigned __int128 u = s < 0 ? -(unsigned __int128)s : (unsigned __int128)s;
    if (s < 0) putchar('-');
#else
    unsigned __int128 u = v;
#endif
    char buf[48];
    int k = 0;
    do { buf[k++] = (char)('0' + (int)(u % 10)); u /= 10; } while (u);
    while (k) putchar(buf[--k]);
}
int main(void)
{
    char line[256];
    while (fgets(line, sizeof line, stdin)) {
        char *end;
        long long n = strtoll(line, &end, 10);
        if (end == line) continue;
        seq_t v = a((idx_t)n);
        printf("%lld ", n);
        put(v);
        putchar('\n');
        fflush(stdout);
    }
    return 0;
}
"""

DRIVER_CXX = r"""
#include <cstdio>
#include <cstdlib>
#include <iostream>
int main()
{
    char line[256];
    while (std::fgets(line, sizeof line, stdin)) {
        char *end;
        long long n = std::strtoll(line, &end, 10);
        if (end == line) continue;
        seq_t v = a((idx_t)n);
        std::cout << n << ' ' << v.str() << std::endl;   // endl flushes
    }
    return 0;
}
"""


def compile_command(variant, cc, cflags, cxx, prelude_path, src, driver_path, exe):
    if variant.big:
        return ([cxx, "-std=gnu++17", "-O2", "-fwrapv", "-I", str(RUNTIME_DIR),
                 "-include", str(prelude_path), "-x", "c++", str(src), str(driver_path),
                 "-o", str(exe), "-lgmpxx", "-lgmp", "-lm"])
    return ([cc] + cflags + ["-include", str(prelude_path), "-o", str(exe), str(src),
                             str(driver_path), "-lm"])


def describe(variant, idx_ctype):
    if variant.big:
        return f"as C++ with seq_t = an arbitrary-precision integer class, idx_t = {idx_ctype}"
    return f"as C with seq_t = {variant.ctype}, idx_t = {idx_ctype}"


# ── RANGES ─────────────────────────────────────────────────────────────────

def fits_through(variant, known):
    """The largest n such that every known term from the offset through n fits
    in the variant (known: sorted (n, a(n))); None if even the first does not."""
    last = None
    for n, v in known:
        if not variant.fits(v):
            break
        last = n
    return last


def exact_through(variant, known, values):
    """Combine what fits with what was checked: (n, first_wrong). n is the
    largest index through which every term fits and every checked one came out
    right; first_wrong is the first checked index, within the fitting range,
    where the variant was wrong (an intermediate overflow), or None."""
    limit = fits_through(variant, known)
    if limit is None:
        return None, None
    for n, v in known:
        if n > limit:
            break
        if n in values and values[n] != v:
            return (n - 1 if n - 1 >= known[0][0] else None), n
    # claim no further than the variant was actually run
    ran = [n for n in values if n <= limit]
    return (max(ran) if ran else None), None


def range_text(entry, ranges):
    """The Range line of a file header, e.g. 'u8 n <= 13, ..., big any n'.

    A fixed width that holds every known term is given through the last known
    index, not "any n": nothing beyond the data says it keeps fitting."""
    parts = []
    for v in variants_for(entry):
        r = ranges.get(v.name) or {}
        if v.big:
            parts.append("big any n" if r.get("ok") else "big unchecked")
        elif r.get("exact_to") is None:
            parts.append(f"{v.name} none")
        else:
            parts.append(f"{v.name} n <= {r['exact_to']}")
    return ", ".join(parts)
