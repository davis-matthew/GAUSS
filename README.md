# GAUSS

**G**enerating **A**lgebraic closed forms **U**sing **S**equence **S**earch

Scientific software is full of integer arithmetic written as loops: chemistry
codes count lattice points and enumerate neighbor shells, finite-element and
mesh codes size buffers for triangular or tetrahedral index spaces, and
statistics codes compute binomial coefficients and figurate numbers. These
loops follow directly from the math and are easy to write, but many take
polynomial time or worse to compute something that has a closed form.

Compilers catch only some of them. Scalar evolution finds closed forms for
the induction variables of a single loop nest, and loop idiom recognition
replaces a small, fixed set of patterns (`memset`, `popcount`) with
intrinsics. Neither works across function calls or through recursion.

GAUSS uses the [OEIS](https://oeis.org) instead. It finds regions of a
compiled C, C++ or Fortran program whose integer output depends on one integer
input, runs each region on its first few inputs, and matches the values
against the OEIS up to an index offset and an affine transform. A region can
run through calls, deep loop nests and recursion, so GAUSS finds closed forms
that existing optimizations miss. For each match it suggests a replacement: a
validated C implementation of the sequence, instantiated at the region's
integer widths, with the transform applied.

Take this function, after OpenMD's `Icosahedron.cpp`:

```cpp
int getNpoints(int nshells) {
  int count = 0;
  for (int i = 0; i <= nshells; i++)
    count += np(i);          // np() has a loop of its own
  return count;
}
```

GAUSS reports the region through the call into `np()`, in source terms:

```
icosahedron.cpp: Icosahedron::getNpoints():22-24 -> Icosahedron::np():7-19: count = f(nshells)   [26 nodes]
  ...
  f(0..23) = 1 13 55 147 309 561 923 1415 2057 2869 3871 5083 6525 8217 ...
  A005902 (0 1/1 0)  Centered icosahedral (or cuboctahedral) numbers, also crystal ball sequence for f.c.c. lattice.
```

`np()` itself is A005901, `10n^2 + 2`; together they are two nested loops that
compute `(2n+1)(5n^2+5n+3)/3`, an O(n^2) loop nest with an O(1) closed form.

On a benchmark assembled from prior work on closed forms and loop invariants
([benchmarks/](benchmarks/README.md)), GAUSS finds 187 closed forms that none
of clang `-O3`, CHORA and CRA find. On real scientific software it found 7,158
regions whose computation can be replaced by a closed form, some of them
asymptotically faster, such as O(n^3) to O(1).

## How it works

1. **Load the program** as LLVM IR, best compiled `-O0 -g`. Optimized IR also
   works: values are demoted back to stack slots first.
2. **Build an interprocedural control-flow graph** with a separate copy of each
   callee per call site, two levels deep by default, so a region can run
   through calls, recursion included, and start or end inside a callee.
3. **Find regions**: single-entry, single-exit pieces of that graph where one
   variable's value on the way out depends on exactly one variable's value on
   the way in. Variables are source variables, found through the debug info,
   including fields of `this` and of other objects reached through pointers.
4. **Keep the interesting ones**: a region must contain a loop or a call;
   straight-line code is skipped. Calls that only print (`printf`, `std::cout`)
   are dropped from the region.
5. **Run each region**: it is extracted into a function `i64 f(i64)`, JIT
   compiled, and sampled at f(0), ..., f(23), each input in a forked child
   that is killed after 500 ms, so a crash or a hang costs one sample.
6. **Match** the samples against every sequence in the database, up to an
   index offset and an affine rescale. Constant and linear results are
   discarded: under those transforms they match hundreds of sequences, which
   says nothing.
7. **Report** each match with the region's source lines, its output and input
   variables, and the sequence's name.

## Requirements

- LLVM and clang, 18 or 21 (both are tested), found through `llvm-config`.
- Python 3 with `tqdm`, git, and network access the first time the database
  is built.
- For the tools (see [tools/README.md](tools/README.md)): the packages in
  `tools/requirements.txt`; [gllvm](https://github.com/SRI-CSL/gllvm) and the
  `claude` CLI for `build_ir`; g++ and GMP's C++ interface (`libgmpxx`) for
  the C-code database; optionally a GitHub token for `find_repos`.

The [Dockerfile](Dockerfile) sets all of this up.

## Quick start

```bash
make            # the OEIS database (if missing) and the matcher, build/main
make test

clang -O0 -g -S -emit-llvm prog.c -o prog.ll
build/main -s data/raw_sequences.bin -m data/sequence_meta.tsv prog.ll
```

The first `make` clones [oeisdata](https://github.com/oeis/oeisdata) (bare and
shallow) into `data/oeisdata.git` and builds the database from it; later runs
reuse it.

| Target | |
|---|---|
| `make` | the database, if it is missing, and the matcher |
| `make matcher` | only the matcher |
| `make db` | only the database |
| `make test` | the tests |
| `make clean` | remove `build/` |
| `make distclean` | also remove the generated database |

`make LLVM_CONFIG=/path/to/llvm-config` picks the LLVM; `make
OEISDATA=/path/to/oeisdata.git` uses an existing clone of oeisdata.

## Using the matcher

```
build/main -s <raw_sequences.bin> -m <sequence_meta.tsv> <file.ll|file.bc>
```

For a whole project, [tools/build_ir](tools/README.md#build_ir--repository--llvm-ir)
builds it into one bitcode file per executable or library.

**Output.** Each match is printed as a block -- the region's location, its
source lines, the sampled values and the matching sequences -- followed by a
machine-readable line:

```
REGION,<ir file>,<root function>,<location>,<output>,<input>,<match>,<match>,...
```

- *location* is the region's source lines, with the call path when it runs
  into callees: `getNpoints():22-24 -> np():7-19`.
- *output* and *input* are source variables. Inside a callee copy they are
  qualified by function and depth: `np[1]::n` is `n` in the copy of `np()`
  one call below the region's top.
- each *match* is `A-number (offset num/den b)`, meaning that, with `T` the
  terms of that OEIS entry in order,

  > f(i) = num/den · T[i + offset] + b

  for every sampled input i (a negative offset shifts the other way). `(0 1/1
  0)` is an exact match. A region called with `argc + 3` is reported with
  offset 3.

A summary line at the end counts the regions examined, matched, discarded and
why.

**Environment variables**

| Variable | Effect |
|---|---|
| `OEIS_REGION_DEPTH=N` | levels of callee copies below each function (default 2) |
| `OEIS_REGION_STRICT=1` | require a single live-out variable for the whole region |
| `OEIS_REGION_KEEP_TRIVIAL=1` | also report straight-line regions |
| `OEIS_REGION_ALLOW_LINEAR=1` | also report linear and constant results |
| `OEIS_THREADS=N` | worker threads for sampling and matching (default: cores, at most 8) |
| `OEIS_VERBOSE=1` | also print the regions that matched nothing |

**Optimized code.** Above -O0 the compiler renames, merges and removes
variables, so the variable names in a report may be compiler temporaries; the
function and the matched sequence are still right.

## Limitations

- Only regions with one integer input and one integer output. A computation
  of two inputs, or one that fills an array, is not found.
- Values are 64-bit. The database stores terms beyond the 64-bit range as
  gaps, and a region whose values overflow will not match.
- Calls through function pointers, and callees with side effects beyond what
  the region reads and writes, are handled only in part. Calls deeper than
  `OEIS_REGION_DEPTH` are not followed.
- Constant and linear sequences are never reported (see above).
- On a loaded machine an input near the 500 ms limit can time out in one run
  and not the next, so results for slow regions can vary between runs.

## The OEIS database

`make db` builds two files in `data/` from oeisdata:

- `raw_sequences.bin` -- the first 32 terms of each sequence (the matcher
  samples 24 values), as int64; `-s` loads it.
- `sequence_meta.tsv` -- each sequence's name, and a closed form where its
  entry gives one; `-m` loads it.

About 317,000 of the OEIS's ~399,000 entries go in. Left out are entries with
keywords that make a match meaningless for code computing a function of n
(`dead`, `dumb`, `word`, `cons`, `base`, `fini`, `full`, ...), entries with
fewer than six terms, and constant sequences and arithmetic progressions. The
reasons are documented in
[tools/oeis_db/generate_oeis_db.py](tools/oeis_db/generate_oeis_db.py).

## Repository layout

```
src/        the matcher (main.cpp), built to build/main
tests/      annotated test programs and run_tests.sh (make test)
tools/      everything around the matcher -- see tools/README.md
  oeisdata.py     reads the OEIS out of a bare clone of oeisdata
  oeis_db/        builds the database the matcher reads
  find_repos/     finds C/C++ repositories worth matching
  build_ir/       builds a repository into LLVM bitcode
  c_code_db/      a validated C implementation of every OEIS sequence
data/       generated: the database and the oeisdata clone (not tracked)
FOUND.md    optimizations found in real projects
```

## Tools

Details and options for each are in [tools/README.md](tools/README.md).

- **find_repos** searches GitHub for C/C++ repositories under
  scientific-computing topics.
- **build_ir** clones a repository and has Claude Code build it with gllvm's
  compiler wrappers, then extracts one whole-program bitcode file per
  executable and library -- the matcher's input.
- **oeis_db** builds the OEIS database (`make db` runs it).
- **c_code_db** asks an LLM for a C implementation of each OEIS sequence and
  keeps the ones that check out against the sequence's terms (below).

### The C-code database

Each sequence is implemented once, as one generic function:

```c
seq_t a(idx_t n)
```

`a(n)` is the sequence's term at OEIS index n. `seq_t`, the type of the
values, is not fixed: the same source is built with `seq_t` an 8, 16, 32, 64
or 128-bit integer (unsigned for sequences whose terms are all non-negative,
signed otherwise) and, compiled as C++, an arbitrary-precision integer -- a
class over GMP in `c/runtime/oeis_big.hpp`. `idx_t`, the index, is unsigned
64-bit, or signed for the few sequences whose offset is negative.

A function is accepted when the arbitrary-precision build reproduces every
listed term and a random sample of further terms from the sequence's b-file,
and the 64-bit build every one of them that fits in 64 bits. Each file
starts with a standard header:

```c
/*
 * A000045  Fibonacci numbers: F(n) = F(n-1) + F(n-2) with F(0) = 0 and F(1) =
 *          1.
 * https://oeis.org/A000045
 *
 * Offset:    0    (a(0) is the first term)
 * Keywords:  nonn, core, nice, easy, hear, changed
 * Formula:   a(n) = a(n-1) + a(n-2), a(0) = 0, a(1) = 1
 * Range:     u8 n <= 13, u16 n <= 24, u32 n <= 47, u64 n <= 93, u128 n <= 186,
 *            big any n
 * Helpers:   none
 *
 * Sequence data from the OEIS (https://oeis.org), licensed CC BY-SA 4.0.
 */
```

- **Formula** is the formula the code implements, as the model stated it.
- **Range** gives, for each width, the largest n through which that build was
  checked exact; past it the values overflow. The arbitrary-precision build is
  exact for any n.
- **Helpers** are shared functions the code includes from `c/utils/`
  (`gcd`, `isqrt`, ...).

To use a sequence at one width, `instantiate.py` makes a standalone file with
the helpers inlined, the types defined, and `a` renamed:

```bash
tools/c_code_db/instantiate.py c_database/c/A000/A000045.c --width u64 -o A000045_u64.c
tools/c_code_db/instantiate.py c_database/c/A000/A000045.c --width big -o A000045_big.cpp
g++ -std=gnu++17 -I c_database/c/runtime ... -lgmpxx -lgmp     # for the big one
```

## Docker

```bash
docker build -t gauss .
docker run --rm gauss make test
docker run --rm -e ANTHROPIC_API_KEY=... gauss tools/build_ir/build_ir.py https://github.com/OpenMD/OpenMD
```

The image builds LLVM 21 from source, which takes a long time and a lot of
memory (lower `ninja -j` in the Dockerfile if it runs out). If `data/` already
holds a built database when the image is built, it is copied in rather than
regenerated.

## Tests

`make test` compiles `tests/tests_regions.c` and `tests/tests_regions_cpp.cpp`
at -O0, -O1 and -O2, runs the matcher on each, and checks the annotations in
the sources:

```c
// EXPECTED-REGION: <function> <output>=f(<input>) <A-number>    (at -O0)
// UNEXPECTED-REGION: <function> <output>=f(<input>)             (at -O0)
// EXPECTED-OPT: <function> <A-number>                           (at -O1 and -O2)
```

for example `// EXPECTED-REGION: Tri::value s=f(this->n) A000217`. To add a
case, write the code in one of the test files and annotate it. Variables in
callee copies are qualified as in the output (`bump[1]::x`); optimized builds
check only the function and the sequence.

## License

The project's license is not yet chosen.

The OEIS data -- the database in `data/` and everything derived from it,
including the C-code database -- is from [The On-Line Encyclopedia of Integer
Sequences](https://oeis.org), licensed
[CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/), and anything
built from it carries that license and attribution.
