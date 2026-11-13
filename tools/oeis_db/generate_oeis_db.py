#!/usr/bin/env python3
"""
generate_oeis_db.py -- the OEIS database the matcher reads.

    generate_oeis_db.py path/to/oeisdata.git

Streams every sequence entry out of a bare clone of oeisdata (see
tools/oeisdata.py) and writes, into the current directory,
raw_sequences.bin (the terms; build/main -s) and sequence_meta.tsv (names and
closed forms; build/main -m). `make db` runs it into data/.
"""
import argparse
import re
import sys
import traceback
from pathlib import Path

from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import oeisdata

# Terms kept per sequence. The matcher samples a region at 24 inputs
# (REGION_SAMPLE_LEN), so terms much beyond that are loaded and never read.
# Set to 0 to keep every term.
MAX_TERMS = 32

# --no-filter: keep every sequence with at least one term (no keyword, length
# or constant/arithmetic rejection), for measuring what the filters cost.
NO_FILTER = False


def _parse_lines(lines, src):
    try:
        seq_values = []
        seq_name = ""
        seq_keywords = []
        seq_desc = ""
        seq_formulas = []

        for line in lines:
            if line.startswith(('%S', '%T', '%U')):
                seq_values.extend([int(x) for x in line.split()[2].rstrip(',').split(',')])
            
            elif line.startswith('%K'):
                seq_keywords.extend([x for x in line.split()[2].rstrip(',').split(',')])

            # %N is the human-readable description, %F the formula lines:
            # "this is A000217" says little, "a(n) = n*(n+1)/2" says what the
            # matched code computes.
            elif line.startswith('%N'):
                seq_desc = line.split(' ', 2)[2].strip() if len(line.split(' ', 2)) > 2 else ""
                seq_formulas.append(line)        # %N often holds the formula

            elif line.startswith('%F'):
                seq_formulas.append(line)

            elif line.strip():  # Capture sequence name from first non-empty line
                seq_name = line.split(" ")[1]
        
        seq_keywords = set(seq_keywords)
        
        if NO_FILTER:
            if not seq_values:
                return None
        else:
            if not len(_REJECT_KEYWORDS.intersection(seq_keywords)) == 0 or len(seq_values) < 6:
                return None
            if is_trivial_sequence(seq_values):
                return "TRIVIAL"
        # Only the leading terms are ever compared (the matcher samples at most
        # a few dozen), and the tail is a large share of the memory a loaded
        # database occupies.
        if MAX_TERMS:
            seq_values = seq_values[:MAX_TERMS]
        return (seq_name, seq_values, seq_desc, pick_formulas(seq_formulas))

    except Exception:
        print(f'error parsing: {src}')
        traceback.print_exc()
        return None
 
# A closed form is what makes a match actionable: "this is A000217" says
# little, "n*(n+1)/2" is what the code can be replaced with.
#
# Extraction is by SHAPE, not by prefix, because OEIS is not consistent about
# either where the formula lives or what it calls the term:
#
#   * A000217's `n*(n+1)/2` is in %N, not %F at all.
#   * A000045 writes `F(n) = ...`, A000108 `C(n) = ...`; a filter keyed on
#     "a(n)" silently drops every Fibonacci and Catalan formula.
#   * %F is mostly things no prover can use -- generating functions,
#     asymptotics, integrals, cross-references to other A-numbers.
#
# So: split each %N/%F line on '=' and keep any chunk that is pure arithmetic
# over `n` and integers, provided the chain starts at the sequence's own term.
# Three guards, each added after seeing it produce a WRONG formula on the live
# database:
#
#   * The chain must start at `a(n)`/`F(n)`/`C(n)` (TERM). Without it,
#     "a(n) + a(n-1)*a(n+1) = a(n)^2" yields "a(n)^2" as a closed form.
#   * A non-arithmetic link is SKIPPED, not fatal: every link in `a(n) =
#     binomial(n+1,2) = n*(n+1)/2` equals a(n), and stopping at `binomial`
#     loses the one usable form.
#   * The chain ends at "where"/"for"/";". A000142 otherwise yields
#     `(n + 1)^(n + 2)` -- which is the definition of a helper `b(n)` later in
#     the same line, and is flatly false for factorials.
#
# Sequences with no arithmetic closed form (Fibonacci, Catalan, factorial)
# correctly yield nothing rather than a fabricated formula.
_FORMULA_ARITH = re.compile(r"^[\s0-9n+\-*/^()]+$")
_FORMULA_TERM = re.compile(r"(?:^|[\s:;,])[A-Za-z]\(n\)\s*$")
_FORMULA_CLAUSE = re.compile(r",?\s+where\s+|;|\s+for\s+|\s+if\s+|\s+with\s+")


def pick_formulas(lines, limit=3):
    """lines: the raw %N and %F lines. Returns usable closed forms, simplest
    first."""
    out = []
    for ln in lines:
        parts_hdr = ln.split(' ', 2)
        body = parts_hdr[2].strip() if len(parts_hdr) > 2 else ""
        body = body.split(' - _')[0]                 # drop the attribution
        body = _FORMULA_CLAUSE.split(body)[0]
        parts = body.split('=')
        if len(parts) < 2 or not _FORMULA_TERM.search(parts[0]):
            continue
        for chunk in parts[1:]:
            c = chunk.strip().rstrip('.').strip()
            if not c or len(c) > 60:
                continue
            if not _FORMULA_ARITH.match(c):
                continue
            if 'n' not in c or not re.search(r"[+\-*/^]", c):
                continue
            if c not in out:
                out.append(c)
    out.sort(key=len)
    return out[:limit]


# ── BINARY DATABASE ────────────────────────────────────────────────────────
#
# The sequence database the matcher loads.
#
# Layout (little-endian, x86-64; the magic guards against a stale or foreign
# file, and the version against a format change):
#
#   magic[8]   "OEISSEQ\x01"
#   u32 version, u32 count
#   u64 names_bytes, u64 values_count
#   Record[count]     { u64 name_off, u32 name_len, u32 n_terms, u64 val_off }
#   char[names_bytes]         all A-numbers concatenated
#   i64 [values_count]        all terms concatenated
#
# A term beyond int64 -- OEIS has 205,332 of them, in the factorial/Catalan/
# partition families -- is written as INT64_MIN, the same sentinel OptI64 uses
# in main.cpp for "no value". That makes each sequence a contiguous int64 run
# the loader reads in one go, with no per-term branch and no side bitmap.
BIN_MAGIC = b"OEISSEQ\x01"
BIN_VERSION = 2
_I64_MIN, _I64_MAX = -(1 << 63), (1 << 63) - 1


def write_binary_database(entries, filename):
    """entries: iterable of (name, values). Returns (n_seqs, n_terms, n_gaps)."""
    import array, struct

    names = bytearray()
    values = array.array("q")
    records = bytearray()
    n_gaps = 0

    for name, vals in entries:
        nb = name.encode("ascii", "replace")
        name_off = len(names)
        names += nb
        val_off = len(values)
        for v in vals:
            # _I64_MIN itself is the sentinel, so a term equal to it is stored
            # as a gap rather than as a value that would read back as one.
            if _I64_MIN < v <= _I64_MAX:
                values.append(v)
            else:
                values.append(_I64_MIN)
                n_gaps += 1
        records += struct.pack("<QIIQ", name_off, len(nb), len(vals), val_off)

    with open(filename, "wb") as out:
        out.write(BIN_MAGIC)
        out.write(struct.pack("<II", BIN_VERSION, len(entries)))
        out.write(struct.pack("<QQ", len(names), len(values)))
        out.write(records)
        out.write(names)
        values.tofile(out)   # native int64, little-endian on x86-64
    return len(entries), len(values), n_gaps


# OEIS keywords that make a sequence categorically useless as a match for code
# computing a function of n. The first seven are sound on their face; the last
# four were added after a sweep of a benchmark set traced specific junk matches
# to them.
#
#   bref  too few terms to identify anything
#   dead  erroneous or superseded entries
#   dumb  OEIS's own "unimportant" tag
#   word  depends on the spelling of numbers in some language
#   hard  deep number-theoretic sequences no loop here computes
#   unkn  definition unknown
#   obsc  obscure
#
#   cons  decimal expansion of a constant -- digits are not a formula in n.
#         A057427 ("1 if n>0", keyword cons) was the single worst offender in
#         the sweep at 24 coincidental hits; A000007 is the same story.
#   base  defined by digit representation in some base. Same argument, and the
#         largest single block in the database at 11.5%.
#   fini  a FINITE sequence cannot describe code that runs for any n.
#   full  A049499 is nine primes, and was matched against 20-sample
#         probes four times.
#
# Measured on the live database: this removes 63,615 of 380,936 (16.7%).
#
# Deliberately NOT rejected, despite being tempting:
#   tabl/tabf  flattened 2-D tables -- probably noise, but nothing in the sweep
#              implicated them, and they cost another 30k sequences.
#   frac/cofr/walk  genuine mathematics that is merely unlikely here.
#   less       a subjective editorial tag; dropping a real recurrence over it
#              is the wrong trade.
#   nonn/sign  sign information only. Loop variables are freely signed, so
#              filtering on these would be actively wrong.
_REJECT_KEYWORDS = {'bref', 'dead', 'dumb', 'word', 'hard', 'unkn', 'obsc',
                    'cons', 'base', 'fini', 'full'}


# A sequence the matcher can never say anything useful about is pure cost: it
# is loaded, held in memory, and compared against on every region.
#
# Two classes are dropped. CONSTANT sequences match anything constant. And
# ARITHMETIC progressions (constant first difference) are worse than merely
# useless -- the matcher matches up to an affine rescale `(num/den)*x + b`
# plus an index offset, under which EVERY arithmetic progression is equivalent
# to every other, so a linear region "matches" hundreds of entries and the
# tiebreak between them means nothing. The matcher already discards linear
# regions for the same reason, so nothing downstream can use these rows.
#
# Measured on the live database this removes only 696 of 381,930 sequences
# (0.18%) -- real OEIS barely contains bare arithmetic progressions. It is a
# precision filter, not a speed one; loading got faster from the binary format
# and the parser, not from here.
#
# Deliberately KEPT: geometric sequences (powers of 2 is a real, useful match --
# fib_46/01's `x` is A000079) and polynomials of degree >= 2 (the
# finite-difference pass usually gets there first, but it fails on a sequence
# with gaps, and the lookup is the fallback).
def is_trivial_sequence(values, min_terms=4):
    if len(values) < min_terms:
        return True
    if all(v == values[0] for v in values):
        return True                                   # constant
    d = values[1] - values[0]
    if all(values[i] - values[i - 1] == d for i in range(2, len(values))):
        return True                                   # arithmetic progression
    return False


# ── STREAMING INPUT ────────────────────────────────────────────────────────
#
# The oeisdata repo is ~380k individual .seq files (675k paths counting the
# b-files under files/). Checking that out is not merely slow -- on this
# cluster /scratch enforces a 1,000,000 inode quota, and a full checkout
# exhausts it and dies partway with "Disk quota exceeded", leaving a truncated
# database that looks superficially fine.
#
# So the sequences are streamed out of a BARE clone instead: `git archive`
# writes a tar to a pipe and each member is parsed in memory. A bare clone is a
# handful of pack files (measured: 346MB in 23 inodes) rather than 380k blobs,
# and nothing is ever extracted.
def process_text(name, text):
    """One .seq file's text -> (A-number, terms, name, formulas), "TRIVIAL",
    or None if it is rejected."""
    return _parse_lines(text.splitlines(keepends=True), name)


ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[1],
                             formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("repo", help="a (bare, shallow is enough) clone of oeisdata")
ap.add_argument("--no-filter", action="store_true",
                help="keep every sequence: no keyword, length or trivial-sequence filter")
ap.add_argument("--suffix", default="",
                help="write raw_sequences<SUFFIX>.bin and sequence_meta<SUFFIX>.tsv")
args = ap.parse_args()
NO_FILTER = args.no_filter
BIN_OUT, META_OUT = "raw_sequences%s.bin" % args.suffix, "sequence_meta%s.tsv" % args.suffix

seq_entries = []
n_trivial = 0
# Single pass over a tar stream; the parse is pure CPU on a string and the
# producer is a pipe, so there is nothing for a thread pool to overlap.
for name, text in tqdm(oeisdata.iter_seq(args.repo), desc="Streaming sequences"):
    result = process_text(name, text)
    if result == "TRIVIAL":
        n_trivial += 1
    elif result:
        seq_entries.append(result)

# Descriptions and formulas: their own TAB-separated file, read by the matcher
# only when given -m.
n_with_formula = 0
with open(META_OUT, 'w') as out:
    out.write("#a_number\tdescription\tformulas (| separated)\n")
    for name, _values, desc, formulas in seq_entries:
        if formulas:
            n_with_formula += 1
        d = desc.replace('\t', ' ')
        f = ' | '.join(x.replace('\t', ' ') for x in formulas)
        out.write(f"{name}\t{d}\t{f}\n")

print(f"dropped {n_trivial} trivial sequence(s) (constant or constant-difference); "
      f"kept {len(seq_entries)}")

n_seq, n_terms, n_gaps = write_binary_database(
    [(name, values) for name, values, _d, _f in seq_entries], BIN_OUT)
print(f"saved to {BIN_OUT} ({n_seq} sequences, {n_terms} terms, "
      f"{n_gaps} beyond int64 stored as gaps)")
print(f"saved to {META_OUT} ({n_with_formula}/{len(seq_entries)} "
      f"sequences have a usable closed form)")