# Tools

Everything around the matcher (`src/`): finding repositories, turning them into
LLVM IR, and building the databases the matcher and its users read. Python
dependencies: `pip install -r tools/requirements.txt`.

## oeisdata.py — reading the OEIS

Both tools below read the OEIS from a bare clone of
[oeisdata](https://github.com/oeis/oeisdata), never a checkout (that is ~380k
files): the sequence entries are streamed out of it with `git archive`, or
read one at a time with `git show`. The b-files under `files/` are Git LFS
pointers, so their contents come from the LFS store the repository's own
`.lfsconfig` names (oeis.org/lfs), checked against the pointer's sha256 and
cached. `make db` makes the clone, at `data/oeisdata.git`.

## oeis_db/ — the OEIS database

`generate_oeis_db.py REPO` writes `raw_sequences.bin` (every sequence's terms;
what the matcher's `-s` loads) and `sequence_meta.tsv` (names and closed forms;
`-m`). The top-level `make` (or `make db`) runs it into `data/` when the
database is missing, cloning oeisdata (bare, shallow) if needed:

```bash
make db                                    # clones into data/oeisdata.git
make db OEISDATA=/path/to/oeisdata.git     # or use an existing clone
```

## c_code_db/ — C implementations of OEIS sequences

`create_c_code_database.py` asks an LLM for a C function per sequence and
validates it against the listed terms and a random sample of the b-file. It
works through every sequence in the repository (`data/oeisdata.git`, or
`--repo`), or the ones given with `--anum`/`--list`. See the docstring at the
top for options (sharding, resuming, mock backend):

```bash
tools/c_code_db/create_c_code_database.py --anum A000045 -o c_database
```

**Validation.** The b-file sample is drawn from terms *beyond* the listed
ones, which the model was not shown; with none to draw from, a function is at
best `partial`. The exception is a finite sequence with every term known
(keywords `fini` and `full`): it is checked against all of them (up to
`--full-check-max`, 1000) and validates without unseen terms. Either way, code
that spells the terms out as literals -- a lookup table, or a search that falls
back to one -- is `partial` with `lookup_table: true` in its record; it goes
back to the model once more, and is kept if the retry does worse.

**Models and cost.** Failed attempts are retried with the compiler errors or
wrong terms as feedback (`--max-attempts`, 3). `--escalate-model` sends the
attempts after the first `--escalate-after` (1) to a stronger model, so a cheap
model handles the easy majority:

```bash
tools/c_code_db/create_c_code_database.py ... --model claude-haiku-4-5-20251001 \
    --escalate-model claude-opus-5-5 --escalate-after 1
```

On a 50-sequence sample this validated as many as Opus alone at 80% of the
cost. Every record carries its token use (`usage`, `usage_by_model`:
input, cache, output and thinking tokens, and cost) and `attempt_models`; the
logs keep each attempt's; a run ends with the totals.

**Local models.** `--backend openai` talks to any OpenAI-compatible server,
such as a vLLM server on a GPU node (`vllm serve openai/gpt-oss-20b
--reasoning-parser openai_gptoss`); `--openai-base-url`, `--reasoning-effort`
and `--max-tokens` (which counts a reasoning model's thinking) go with it.
`--from-anum`/`--to-anum` limit the range, and `--shard I/N` splits it across
jobs, which can share one output directory.

**B-files in bulk.** Fetched one per sequence, b-files come from oeis.org's
LFS endpoint, which answers 429 Too Many Requests when many jobs behind one
address ask at once -- and a sequence checked without its b-file is at best
`partial`. `prefetch_bfiles.py` fetches them up front, 100 per request, into
one SQLite file (one inode; ~10 GB for A100000 on), which `--bfile-db` reads:

```bash
tools/c_code_db/prefetch_bfiles.py --from-anum A100000 -o data/bfiles.sqlite
tools/c_code_db/create_c_code_database.py -o db --bfile-db data/bfiles.sqlite \
    --backend openai --model gpt-oss-20b --reasoning-effort medium \
    --max-tokens 16384 --from-anum A100000 --shard 0/48 -j 10
```

On resuming, `--redo-status STATUS` (e.g. `skipped_timeout`) redoes the
sequences whose latest record has that status, and `--redo-bfile-failed` those
that were checked without their b-file.

**One generic function, every width.** Each sequence is written once as
`seq_t a(idx_t n)` in code that is valid C and C++ alike (`variants.py`). The
value type `seq_t` is built at 8, 16, 32, 64 and 128 bits (unsigned for `nonn`
entries, signed otherwise) and as an arbitrary-precision integer -- the same
code compiled as C++ against `runtime/oeis_big.hpp`, a GMP wrapper. The index
`idx_t` is unsigned 64-bit, or signed for the 0.2% of entries with a negative
offset. A function validates when the arbitrary-precision build matches every
checked term and the 64-bit build every one that fits; the other widths are
measured into the header's Range line. Make one width with:

```bash
tools/c_code_db/instantiate.py c_database/c/A000/A000045.c --width u32 -o A000045_u32.c
tools/c_code_db/instantiate.py c_database/c/A000/A000045.c --width big -o A000045_big.cpp --check
```

which inlines its helpers, defines the types, and renames `a` to
`A000045_u32`; every output is its own translation unit, so any number link
together. The big build needs GMP's C++ interface (`-lgmpxx -lgmp`) and
`c_database/c/runtime/`.

**Headers.** Every file starts with the same comment: A-number and name, OEIS
link, `Offset`, `Keywords`, `Formula`, `Range` (per width, the largest n
through which it is exact, e.g. `u32 n <= 47, u64 n <= 93, ..., big any n`),
`Helpers`, and the OEIS licence. `Formula` is the one the code implements: the
model opens its answer with a `/* Formula: ... */` comment (a closed form, a
recurrence with its initial values, or a few words for a search or sieve),
which moves into the header; `not stated` if it gave none.

**Shared helpers** (`c_helpers.py`). When a sequence validates, each helper it
defines (`gcd`, `lcm`, `isqrt`, ...) moves to `c_database/c/utils/NAME.h` and
the sequence `#include`s it instead; prompts list the helpers already there as
plain signatures, so later sequences use them directly. Details:

- A helper moves only if its header compiles on its own at every width, so
  helpers tied to a file-scope table, a macro or `a()` stay put. A different
  definition under a name already taken also stays in its own file.
- The rewritten sequence is rebuilt and must give identical output at every
  width before anything is committed.
- `results.jsonl` records the helpers each sequence includes (`helpers`) and
  the ones it contributed (`helpers_new`), and per-width `ranges`.
- `--no-helper-extraction` turns it off.

## find_repos/ — repositories worth matching

`find_repos.py` searches GitHub for C/C++ repositories (50+ stars by default)
under a list of scientific-computing topics and appends them to `repos.csv`
(`full_name,topic,url,stars`; the checked-in file is the collection so far).
It resumes, skipping topics already in the file; `--urls` writes the plain
URL list `build_ir.py` takes. A token in `$GITHUB_TOKEN` is optional but
raises the rate limit.

```bash
tools/find_repos/find_repos.py --urls repos.txt
tools/find_repos/find_repos.py --topic quantum-computing --min-stars 100
```

## build_ir/ — repository → LLVM IR

`build_ir.py` clones a repository and has Claude Code (`claude -p`) build it
with [gllvm](https://github.com/SRI-CSL/gllvm)'s compiler wrappers, then
extracts one whole-program bitcode module per executable and library:

```bash
tools/build_ir/build_ir.py https://github.com/OpenMD/OpenMD     # -> ir/OpenMD/*.bc
parallel -j 8 tools/build_ir/build_ir.py {} < repos.txt
build/main -s data/raw_sequences.bin -m data/sequence_meta.tsv ir/OpenMD/<program>.bc
```

- The compilers: a private directory first on PATH maps `cc`/`gcc`/`clang`
  and `c++`/`g++`/`clang++` to `gclang`/`gclang++`, and `CC`/`CXX` and
  `CFLAGS`/`CXXFLAGS` (default `-g -O0`, `--cflags` to change) are set to
  match. The agent is told to use only these.
- The agent lists what it built in `work/<repo>/artifacts.txt`; anything else
  executable or archived that appeared during the build is picked up too, and
  each goes through `get-bc`.
- `work/<repo>/` keeps the clone, the agent's transcript (`agent.jsonl`) and
  prompt; `ir/<repo>/build.json` records the commit, the agent's summary and
  cost, and each artifact's bitcode (or why extraction failed).
- `--build-cmd "make -j8"` skips the agent when the build is known;
  `--model`, `--budget USD` and `--timeout` bound the agent.

Needs `gclang`/`gclang++`/`get-bc` (`go install
github.com/SRI-CSL/gllvm/cmd/...@latest`; `~/go/bin` is searched), an LLVM
with `clang`, `llvm-link` and `llvm-ar` (`--llvm-bin`, else
`$LLVM_COMPILER_PATH`, `llvm-config`, or `clang` on PATH), and the `claude`
CLI. The agent runs arbitrary build commands unattended: run it in the
project's Docker image or another sandbox.
