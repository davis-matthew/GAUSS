#!/usr/bin/env bash
# The matcher's tests: the annotations in tests_regions.c (C) and
# tests_regions_cpp.cpp (C++) against the regions `main` reports.
#
#   // EXPECTED-REGION: <function> <output>=f(<input>) <A-number>    (at -O0)
#   // UNEXPECTED-REGION: <function> <output>=f(<input>)             (at -O0)
#   // EXPECTED-OPT: <function> <A-number>              (at -O1 and -O2)
#   // EXPECTED-CLOSED: <function> <output>=f(<input>) <closed form>   (at -O0)
#
# A closed form is written as the REGION line gives it, without commas, e.g.
# `f(n) = 3*n + 1` or `f(n) = (0 1 2 3)[n mod 4]`.
#
# Names may be qualified, e.g. bump[1]::x for `x` in the copy of bump() one
# call below the region's top. Optimised builds rename and fold variables, so
# there only the function and the sequence are checked.
#
# Usage: bash tests/run_tests.sh   (or: make test)
#   CLANG=/path/to/clang MAIN=build/main SEQS=data/raw_sequences.bin \
#     META=data/sequence_meta.tsv bash tests/run_tests.sh
# (`make test` runs it with the defaults below.)

set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLANG="${CLANG:-clang}"
CLANGXX="${CLANGXX:-${CLANG}++}"
ROOT="$(cd "$DIR/.." && pwd)"
MAIN="${MAIN:-$ROOT/build/main}"
SEQS="${SEQS:-$ROOT/data/raw_sequences.bin}"
META="${META:-$ROOT/data/sequence_meta.tsv}"

PASS=0
FAIL=0
pass() { echo "PASS: $1"; ((PASS++)) || true; }
fail() { echo "FAIL: $1"; ((FAIL++)) || true; }

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

EXPECTED_RE='^[[:space:]]*//[[:space:]]*EXPECTED-REGION:[[:space:]]*([A-Za-z_0-9:]+)[[:space:]]+([^=[:space:]]+)=f\(([^)]+)\)[[:space:]]+(A[0-9]+)'
UNEXPECTED_RE='^[[:space:]]*//[[:space:]]*UNEXPECTED-REGION:[[:space:]]*([A-Za-z_0-9:]+)[[:space:]]+([^=[:space:]]+)=f\(([^)]+)\)'
CLOSED_RE='^[[:space:]]*//[[:space:]]*EXPECTED-CLOSED:[[:space:]]*([A-Za-z_0-9:]+)[[:space:]]+([^=[:space:]]+)=f\(([^)]+)\)[[:space:]]+(.*[^[:space:]])[[:space:]]*$'
OPT_RE='^[[:space:]]*//[[:space:]]*EXPECTED-OPT:[[:space:]]*([A-Za-z_0-9:]+)[[:space:]]+(A[0-9]+)'

# run <compiler> <source> <opt level>: compile and run, leaving OUTPUT and IR
run() {
    IR="$WORK/$(basename "$2")$3.ll"
    "$1" -S -emit-llvm "$3" -g "$2" -o "$IR"
    # Verbose + keep-trivial so that every extracted region is printed, matched
    # or not -- an UNEXPECTED region must not appear at all.
    OUTPUT=$(OEIS_VERBOSE=1 OEIS_REGION_KEEP_TRIVIAL=1 "$MAIN" -s "$SEQS" -m "$META" "$IR" 2>&1)
}

# REGION,<ir>,<function>,<location>,<output>,<input>,<kind>,<match>,<match>,...
region_line() {   # function output input
    grep -F "$IR" <<< "$OUTPUT" | awk -F, -v f="$1" -v o="$2" -v i="$3" \
        '$1 == "REGION" && $3 == f && $5 == o && $6 == i'
}

check_exact() {   # source
    while IFS= read -r line; do
        if [[ "$line" =~ $EXPECTED_RE ]]; then
            fn="${BASH_REMATCH[1]}" out="${BASH_REMATCH[2]}" in="${BASH_REMATCH[3]}" seq="${BASH_REMATCH[4]}"
            if region_line "$fn" "$out" "$in" | grep -q ",$seq "; then
                pass "-O0 $fn: $out = f($in) matches $seq"
            else
                fail "-O0 $fn: $out = f($in) did not match $seq"
            fi
        elif [[ "$line" =~ $CLOSED_RE ]]; then
            fn="${BASH_REMATCH[1]}" out="${BASH_REMATCH[2]}" in="${BASH_REMATCH[3]}" form="${BASH_REMATCH[4]}"
            if region_line "$fn" "$out" "$in" | grep -qF ",closed $form"; then
                pass "-O0 $fn: $out = f($in) is $form"
            else
                fail "-O0 $fn: $out = f($in) was not reported as $form"
            fi
        elif [[ "$line" =~ $UNEXPECTED_RE ]]; then
            fn="${BASH_REMATCH[1]}" out="${BASH_REMATCH[2]}" in="${BASH_REMATCH[3]}"
            if [[ -z "$(region_line "$fn" "$out" "$in")" ]]; then
                pass "-O0 $fn: no region $out = f($in)"
            else
                fail "-O0 $fn: reported region $out = f($in), which it must not"
            fi
        fi
    done < "$1"
}

check_opt() {     # source level
    while IFS= read -r line; do
        if [[ "$line" =~ $OPT_RE ]]; then
            fn="${BASH_REMATCH[1]}" seq="${BASH_REMATCH[2]}"
            if grep -F "$IR" <<< "$OUTPUT" |
                awk -F, -v f="$fn" '$1 == "REGION" && $3 == f' | grep -q ",$seq "; then
                pass "$2 $fn matches $seq"
            else
                fail "$2 $fn did not match $seq"
            fi
        fi
    done < "$1"
}

# ── tests ─────────────────────────────────────────────────────────────────────
for spec in "$CLANG:$DIR/tests_regions.c" "$CLANGXX:$DIR/tests_regions_cpp.cpp"; do
    cc="${spec%%:*}" src="${spec#*:}"
    echo "=== $(basename "$src") ==="
    run "$cc" "$src" -O0
    echo "$OUTPUT" | grep -E '^[0-9]+ function'
    check_exact "$src"
    for level in -O1 -O2; do
        run "$cc" "$src" "$level"
        echo "$OUTPUT" | grep -E '^[0-9]+ function'
        check_opt "$src" "$level"
    done
    echo ""
done

echo "Results: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
