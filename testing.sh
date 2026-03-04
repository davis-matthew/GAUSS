#!/usr/bin/env bash
# Run inside the container:
#   docker run --rm -v /path/to/project:/workspace mikekben/oeis:latest bash /workspace/tests/run_tests.sh

set -euo pipefail

WORKSPACE="${WORKSPACE:-/workspace}"
PASS=0
FAIL=0

pass() { echo "PASS: $1"; ((PASS++)) || true; }
fail() { echo "FAIL: $1"; ((FAIL++)) || true; }

# ── Build ──────────────────────────────────────────────────────────────────────
echo "=== Building main ==="
cd /root
cp "$WORKSPACE/main.cpp" .
cp "$WORKSPACE/config.h" .
cp "$WORKSPACE/Makefile" .
make -j4
echo ""

# ── Compile test functions to LLVM IR ─────────────────────────────────────────
echo "=== Compiling tests.c to LLVM IR ==="
IR=/tmp/tests.ll
/root/llvm-project/build/bin/clang -S -emit-llvm -O0 "$WORKSPACE/tests.c" -o "$IR"
echo "Generated: $IR"
echo ""

# ── Parse EXPECTED annotations from tests.c ───────────────────────────────────
# Reads the file line by line. A `// EXPECTED: <ID>` comment associates the
# given sequence ID with the immediately following C function definition.
# Functions without an annotation get an empty string.
declare -A EXPECTED_MAP
declare -a ALL_FUNCS

prev_tag=""
while IFS= read -r line; do
    # Capture annotation comment; value is a comma-separated list of sequence IDs
    if [[ "$line" =~ ^[[:space:]]*//[[:space:]]*EXPECTED:[[:space:]]*(.+) ]]; then
        prev_tag="${BASH_REMATCH[1]}"

    # Match a C function definition starting at column 0 (return type + name + '(')
    elif [[ "$line" =~ ^(int|long|void|char|short|unsigned|float|double)[[:space:]] ]]; then
        if [[ "$line" =~ ([a-zA-Z_][a-zA-Z0-9_]*)[[:space:]]*\( ]]; then
            fname="${BASH_REMATCH[1]}"
            # Skip bare type keywords that the regex can accidentally capture
            case "$fname" in
                int|long|void|char|short|unsigned|float|double) ;;
                *)
                    ALL_FUNCS+=("$fname")
                    EXPECTED_MAP["$fname"]="$prev_tag"
                    prev_tag=""
                    ;;
            esac
        fi
    fi
done < "$WORKSPACE/tests.c"

# ── Run main ───────────────────────────────────────────────────────────────────
RUNDIR=$(mktemp -d)
cp "$WORKSPACE/raw_sequences.csv" "$RUNDIR/"
[ -f "$WORKSPACE/subsequence_map" ] && cp "$WORKSPACE/subsequence_map" "$RUNDIR/"
cd "$RUNDIR"

echo "=== Running main ==="
OUTPUT=$(/root/main -s raw_sequences.csv -f "$IR" 2>&1)
echo "$OUTPUT"
echo ""

# ── Check results per function ────────────────────────────────────────────────
echo "=== Checking results ==="
for fname in "${ALL_FUNCS[@]}"; do
    raw="${EXPECTED_MAP[$fname]:-}"
    if [[ -z "$raw" ]]; then
        echo "WARNING: $fname has no EXPECTED annotation, skipping"
        continue
    fi
    # Split comma-separated sequence IDs and check each one
    IFS=',' read -ra seqs <<< "$raw"
    for seq in "${seqs[@]}"; do
        seq="${seq// /}"   # strip whitespace
        if echo "$OUTPUT" | grep -q "${fname}.*${seq}"; then
            pass "$fname matches $seq"
        else
            fail "$fname did not match $seq"
        fi
    done
done

# ── Summary ───────────────────────────────────────────────────────────────────
echo ""
echo "Results: $PASS passed, $FAIL failed"
rm -rf "$RUNDIR"
[ "$FAIL" -eq 0 ]
