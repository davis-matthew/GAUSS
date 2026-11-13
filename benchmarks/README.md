# GAUSS benchmark suite builder

`build_gauss_bench.py` collects the loop and recurrence benchmarks used by prior
work on closed forms and loop invariants. It turns each one into
integer-to-integer kernels that GAUSS can match, and computes their true
values.

| Suite | Origin | Used by |
|---|---|---|
| `svcomp` | SV-COMP `nla-digbench`, `loop-acceleration`, `loop-zilu`, `loop-invgen`, `loop-lit`, `loop-simple`, `loop-crafted`, `recursive`, `recursive-simple` | SV-COMP, DIG, code2inv, ICRA/CHORA |
| `icra` | `jbreck/duet-jbreck`: `test/chora/benchmarks/icrasuite` | ICRA (POPL'17), CRA revisited (PLDI'17), CHORA (PLDI'20) |
| `chora` | same repository: `assert`, `chatterjee`, `rba`, `nrec-*`, `other`, `case_studies`, `bench/tasks/{C4B,HOLA}` | CHORA |
| `duet-cra` | `zkincaid/duet`: `regression/cra` | Duet / CRA |
| `code2inv` | `PL-ML/code2inv`: linear and nonlinear C instances | code2inv and later invariant work |

You need Python 3.6 or later (standard library only), git, and a C compiler.
clang is preferred: it gives UBSan overflow detection and LLVM bitcode.

## Two evaluation modes

Both are built by default (`convert --modes kernel original`).

| | Kernel mode | Original mode |
|---|---|---|
| GAUSS runs on | `bench/<id>/kernel.O0.bc`: one extracted integer→integer function per (input, output) | `orig/<id>/program.O0.bc`: the program as-is |
| Ids to run | `selected.txt` | `selected_original.txt` |
| Measures | matching in isolation: match rate, replacement correctness, effect of sample count | region extraction and matching end to end |
| Answer key | the kernel's own values | the values of that program's kernels (`answer_key.jsonl`) |
| Use for | the matching evaluation, the LLM baseline (which needs a self-contained function) | the main result; head-to-head with ICRA/CHORA on their native inputs |

**What original mode changes.** Every program has its comments removed. Each
of the following changes is applied only where needed and is listed in
`orig/<id>/meta.json` under `modifications`:

- Prototypes for functions called before they're defined (79 programs).
- `main(int N, ...)` renamed to `gauss_main`, keeping its parameters, because C
  rejects that signature (ICRA/CHORA).
- `--orig-rewrites` (on by default; turn off with `--no-orig-rewrites`):
  - Nondeterministic loops `while (unknown())` become
    `while (c++ < iters)` with `iters = __VERIFIER_nondet_int()` (199 programs).
  - code2inv-style uninitialized inputs are read from
    `__VERIFIER_nondet_int()` (119 programs).

  Without these rewrites, those programs have no integer value flowing into
  the loop, so there is no integer→integer region to find.

Assertions, assumptions, error paths and `main()` are left alone. Programs are
compiled to bitcode only, never executed; their ground truth comes from the
kernels.

Of 1,176 programs, 350 need at least one of the changes above, and 9 (0.8%)
don't compile because the original source isn't valid C.

**Which kernels GAUSS should find in the original.** Each kernel's
`original_expectation` says whether the original program actually contains
that function:

| Value | When | Counts toward |
|---|---|---|
| `yes` | The input is the program's only integer input (a nondet value, a `main` parameter, or one made explicit by the rewrites) | headline recall |
| `if_callee` | The input is a constant in `main` (`fibo(10)`, `func(15)`), so it's findable only as the callee's own region | reported separately |
| `no` | Other inputs were fixed to `--fixed` in the kernel, the input is read inside a loop, or the loop bound is a constant | not counted |

On the current commits the kernel counts are 1,277 `yes`, 253 `if_callee` and
2,932 `no`, before trivial kernels are removed.

## Scoring GAUSS (`score`)

Have GAUSS write one JSON object per region it reports (JSON Lines):

```json
{"bench": "<kernel id or program id>",
 "region": "<anything identifying the region>",
 "samples": [[0, 1], [1, 13], [2, 55], ...],
 "match": {"oeis": "A005902", "offset": 0, "num": 1, "den": 1, "b": 0},
 "replacement_values": [[0, 1], [1, 13], ...]}
```

- `samples` are GAUSS's own sampled outputs for the region. They are required
  in original mode, because that's how a reported region is lined up with an
  expected kernel.
- `match` is `null` if the region didn't match any sequence.
- `replacement_values` is optional. It's the replacement evaluated on the same
  inputs, and lets `score` check correctness.

```bash
python3 build_gauss_bench.py --out gauss-bench-out score --mode kernel   --results gauss_kernel.jsonl
python3 build_gauss_bench.py --out gauss-bench-out score --mode original --results gauss_original.jsonl
```

**Kernel mode** reports, over the selected kernels:
- region reported
- samples correct (a sanity check on GAUSS's sampling harness)
- matched (the match rate)
- replacement correct on every valid input (replacement accuracy)

**Original mode** reports, separately for `yes` and `if_callee`:
- **extraction recall:** some reported region's samples agree with the
  expected kernel's values on at least `--min-overlap` inputs.
- **match recall:** that region was also matched.
- **`matches_not_in_answer_key`:** matched regions that correspond to no
  expected kernel, such as intermediate values. Review them by hand; they can
  be legitimate finds.

Per-item results go to `score_<mode>.csv`.

## Quick start (cluster)

```bash
# login node (needs network)
python3 build_gauss_bench.py --out gauss-bench-out fetch      # sparse, shallow clones at the commits in sources.lock.json
python3 build_gauss_bench.py --out gauss-bench-out convert    # ~1 s; writes bench/<id>/kernel.c + meta.json

# compute nodes (no network needed)
mkdir -p logs && sbatch run_slurm.sh                          # `run` as a 32-way array job
# or on one machine:  python3 build_gauss_bench.py --out gauss-bench-out --jobs 32 run --emit-bc

python3 build_gauss_bench.py --out gauss-bench-out summarize  # manifest, dedup, answer key, report

# run GAUSS on the bitcode, write results as JSON Lines (see "Scoring GAUSS"), then:
python3 build_gauss_bench.py --out gauss-bench-out score --mode original --results gauss_original.jsonl
```

`all` runs the four stages in sequence. `--only svcomp icra` restricts the run
to the named suites.

`fetch` and `convert` use the commits pinned in `sources.lock.json`, next to
`build_gauss_bench.py`, so a new `fetch` reproduces the same suite. To move to
the latest upstream commits, run `fetch --unpinned`: it rewrites the lock file
and warns about any repository that was already cloned at another commit (add
`--refetch`). `--lock <file>` reads and writes a different lock file.

`run` is resumable. Kernels that already have a `run.json` are skipped unless
you pass `--force`.

## What a kernel is

Each source program becomes one kernel per (input, output variable) pair:

```c
RET gauss_k(PARAM __gauss_n) { ...the program's main(), with: ... }
```

The **input** (`__gauss_n`) is chosen by the first rule that applies:

| `input_kind` | Rule | Typical source |
|---|---|---|
| `value` | First `__VERIFIER_nondet_*()` / `nondet()` / `rand()` value read in `main` | SV-COMP, ICRA |
| `iter` | Iteration bound of nondeterministic loops: `while (unknown())` → `while (c++ < n)` | code2inv |
| `param` | `main(int n)` parameter | ICRA, CHORA |
| `uninit` | Local that is read but never assigned. code2inv treats these as inputs. | code2inv |
| `litvar` | Constant local passed to a function: `int x = 10; fibo(x)` | SV-COMP `recursive-simple` |
| `literal` | Constant argument: `func(15)` | ICRA `recurrences/` |
| `bound` | Single constant in a loop bound: `while (y < 1000)` → `while (y < n)` | code2inv, snlee |

`value` and `iter` can both apply, and then the program produces both
variants. Every other input in the program, such as further nondet values,
other parameters, or other uninitialized inputs, is fixed to `--fixed`
(default 10).

The **outputs** are the integer scalars declared at the top level of `main`,
plus integer globals and the ICRA/CHORA cost counter `__cost`.

The conversion also makes these changes:

- **Assertions** (`__VERIFIER_assert`, `assert`, `reach_error`, and similar)
  are removed, including SV-COMP's `{reach_error(); abort();}` failure
  paths. The removed text is kept in `meta.json` under `removed_assertions`,
  which often states the closed form or invariant (e.g. `x == n*n*n`).
- **Assumptions** become `__gauss_assume(c)`. An input that violates one is
  recorded as `invalid`, not as a value.
- **Early returns** in `main` that come before the output variable is
  declared are input-range checks, so they also mark the input `invalid`.
- **Prototypes** are added for functions that are used before they are
  defined. Modern compilers reject that code, though the original tools
  accepted it.
- **Local headers** such as `tick.h` and `pow.h` are copied next to each
  kernel, with their internal assumption guards removed.

## Ground truth (`run`)

Each kernel is compiled with a small driver and evaluated on `n = --lo..--hi`
(default 0–23, matching GAUSS's 24 samples). Each input runs in its own
forked child with a `--timeout` (default 2 s). Every input gets one status:

`ok` (with its value) · `invalid` (an assumption failed) · `ub` (signed
overflow, bad shift or divide by zero) · `timeout` · `abort` · `crash`.

Overflow detection uses clang's UBSan when it's available. Otherwise it falls
back to `-ftrapv`, which only catches `+ - *` overflow. `run_config.json`
records which mode was used, so make sure the cluster's clang has
compiler-rt.

`--emit-bc` also writes `kernel.O0.bc`: clang `-O0` with `optnone` removed,
so GAUSS or `opt` can run its own pipeline on it.

## Outputs (`--out`)

```
sources/               sparse clones, at the commits in ../sources.lock.json
licenses/<suite>/      LICENSE/README files from each benchmark directory
runtime/               gauss_shim.h (force-included), gauss_runtime.c, gauss_driver.c
bench/<id>/            kernel mode: kernel.c, local headers, meta.json, values.csv, run.json, kernel.O0.bc
orig/<id>/             original mode: program.c, headers (unmodified), meta.json, build.json, program.O0.bc
convert_skips.jsonl    source files that produced no kernel, with the reason
manifest.jsonl         one record per kernel: meta + run results + shape + selection
summary.csv            the same, flattened
selected.txt           kernel ids to run GAUSS on (kernel mode)
answer_key.jsonl       per program: modifications, build status, expected kernels with values
selected_original.txt  program ids to run GAUSS on (original mode)
report.txt             per-suite funnel, skip reasons, original-mode counts
score_<mode>.json/csv  written by `score`
```

A program is **selected for original mode** when it isn't a duplicate (by
normalized program text), it compiles, and it has at least one usable kernel
whose expectation is `yes` or `if_callee`. A usable kernel is one that passes
the kernel-selection rules below, except that a duplicate kernel still counts
for its own program.

A kernel is **selected** when all of the following hold:
- It isn't a duplicate. Kernels are deduplicated on normalized text, and the
  copy from the earliest suite in the table above is kept.
- It compiled.
- It has at least `--min-valid` (default 12, GAUSS's minimum overlap) valid
  inputs.
- Its values aren't trivial (`constant`, `identity`, `arithmetic` or
  `periodic`, which GAUSS reports without an OEIS lookup).
- It has no uninitialized-variable warning.

`same_values_as` in the manifest groups distinct programs that compute the
same sequence. These are useful for the claim that matching is insensitive
to syntax.

## Expected size

On the pinned commits, `convert` gives 4,450 kernels from 1,183 source files,
of which 3,605 are distinct. 351 files are skipped: 123 by suite rules (such as
the `_unsafe` copies), 133 with no integer input, and the rest use threads or
heap allocation, read `argc`/`argv`, have no integer output or no `main()`, or
use floating point. 41 kernels (0.9%) don't compile because the original
source isn't valid C; the run stage records them as `compile_error`.

The selected count is only known after `run`. Expect a large share of
outputs to be trivial, such as loop counters and inputs passed through
unchanged.

## Caveats to state in the paper

- **Semantic choices.** The kernels are derived from verification tasks, so
  these choices are part of the benchmark definition: which value is the
  input, the fixed value for the other inputs, and nondeterministic loops
  becoming bounded iteration. Report `--fixed` and the input kinds.
  Nondeterministic *branching* (`if (unknown())`) becomes "true for the first
  n evaluations". These kernels are flagged with `nondet_branching` in the
  meta; consider excluding them.
- **Bias toward algebraic methods.** These suites were built to evaluate
  algebraic methods (ICRA, Aligator, DIG), so they are a fair head-to-head
  but favor that class of loop. Pair them with your real-software corpus and
  your own controlled benchmark.
- **Licenses and citation.** Check each suite's license in `licenses/` before
  redistributing kernels in your artifact, and cite each suite.
- **Dedup scope.** Deduplication only removes textual duplicates. The same
  program family appears across suites with small edits (cohencu, freire, ps2
  to ps6, …), so use `same_values_as` and `path` when you count "distinct
  programs".
