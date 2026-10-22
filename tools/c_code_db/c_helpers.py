"""
c_helpers.py -- helper functions shared across the OEIS C-code database.

Generated sequences routinely define the same small helpers -- gcd, lcm,
isqrt, is_prime, a binomial -- each in its own file. Once a sequence has been
validated, its helpers are moved into the database's utils directory, one
header per function, and the sequence includes them instead:

    c/utils/gcd.h          static seq_t gcd(seq_t, seq_t) {...}
    c/utils/lcm.h          #include "gcd.h", then lcm
    c/A003/A003418.c       #include "../utils/lcm.h" ... a(n) calls lcm

so every function compiles with no extra flags. A later sequence that defines
a helper of the same name reuses the existing header when the two are the same
code (comments and whitespace aside); a different body under a taken name stays
where it is.

A helper is moved only when its header compiles on its own -- it uses nothing
but standard headers and other moved helpers. That leaves in place, without any
C parsing beyond finding top-level function bodies, every helper tied to its
file: one reading a file-scope table, a macro, or a() itself. The rewritten
sequence is then compiled and checked against the same terms again before
anything is committed, so a move can never change what is in the database.
"""

import fcntl
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


# ── A MINIMAL C SCANNER ────────────────────────────────────────────────────

def mask(code, keep_strings=False):
    """`code` with comments (and, unless keep_strings, the contents of string
    and character literals) blanked, and each preprocessor directive replaced
    by spaces ending in ';' -- the same length, so positions carry over, and
    every brace and parenthesis left is real code."""
    out = list(code)
    n, i = len(code), 0

    def blank(a, b):
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        if code.startswith("//", i):
            j = code.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif code.startswith("/*", i):
            j = code.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
        elif code[i] in "\"'":
            quote, j = code[i], i + 1
            while j < n and code[j] != quote and code[j] != "\n":
                j += 2 if code[j] == "\\" else 1
            if not keep_strings:
                blank(i + 1, min(j, n))
            i = j + 1
        else:
            i += 1

    # preprocessor directives, with their continuation lines
    pos, continued = 0, False
    text = "".join(out)
    for line in text.split("\n"):
        if continued or line.lstrip().startswith("#"):
            for k in range(pos, pos + len(line)):
                out[k] = " "
            continued = line.rstrip().endswith("\\")
            if not continued and pos + len(line) < n:
                out[pos + len(line)] = ";"      # ends a top-level declaration
        pos += len(line) + 1
    return "".join(out)


def _match_brace(m, i):
    depth = 0
    for k in range(i, len(m)):
        if m[k] == "{":
            depth += 1
        elif m[k] == "}":
            depth -= 1
            if depth == 0:
                return k
    return None


@dataclass
class Func:
    name: str
    start: int          # first character of the definition
    end: int            # one past its closing brace
    text: str           # the definition
    prefix: str         # specifiers and return type, e.g. "static long long "
    doc_start: int      # start of the comment directly above it (= start if none)


def _doc_start(code, gap_start, start):
    """Where a comment sitting directly above a definition (no blank line in
    between) begins, or `start` if there is none."""
    gap = code[gap_start:start]
    m = re.search(r"((?:[ \t]*//[^\n]*\n)+)[ \t]*$", gap)
    if m:
        return gap_start + m.start(1)
    head = gap.rstrip(" \t")
    if head.endswith("\n") and head[:-1].rstrip(" \t").endswith("*/"):
        k = head.rfind("/*")
        if k >= 0:
            return gap_start + k
    return start


def top_level_functions(code):
    """Function definitions at file scope, in order."""
    m = mask(code)
    funcs, depth, start, i = [], 0, 0, 0
    while i < len(m):
        ch = m[i]
        if ch == "{":
            if depth == 0:
                # a body: `... name ( params ) {`
                j = i - 1
                while j >= start and m[j].isspace():
                    j -= 1
                if j >= start and m[j] == ")":
                    k, d = j, 0
                    while k >= start:
                        if m[k] == ")":
                            d += 1
                        elif m[k] == "(":
                            d -= 1
                            if d == 0:
                                break
                        k -= 1
                    end = _match_brace(m, i)
                    if end is None:
                        break
                    s0 = start
                    while s0 < i and m[s0].isspace():
                        s0 += 1
                    nm = re.search(r"([A-Za-z_]\w*)\s*$", m[s0:k]) if k > s0 else None
                    if nm:
                        funcs.append(Func(nm.group(1), s0, end + 1, code[s0:end + 1],
                                          m[s0:s0 + nm.start(1)], _doc_start(code, start, s0)))
                    i = start = end + 1
                    continue
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                start = i + 1
        elif ch == ";" and depth == 0:
            start = i + 1
        i += 1
    return funcs


def canonical(text):
    """A definition with comments, layout and leading static/inline removed:
    two definitions with equal canonical forms are the same function."""
    t = " ".join(mask(text, keep_strings=True).split())
    t = re.sub(r"^((static|inline|__inline__|__inline)\s+)+", "", t)
    return re.sub(r"\s*([^\w\s])\s*", r"\1", t)


def _calls(func, names):
    body = func.text[func.text.index("{"):]
    return {g for g in names if g != func.name and re.search(rf"\b{re.escape(g)}\s*\(", body)}


# Width and type suffixes that tell apart variants of one helper:
# is_prime_u64, isPrime, is_prime64 and is_prime all name the same idea.
_VARIANT_SUFFIX = re.compile(r"(u?int(8|16|32|64|128)t?|[ui](8|16|32|64|128)|64|128"
                             r"|ull|ul|ll|seqt|seq|idx|local|func|fn)$")


def helper_family(name):
    n = name.lower().replace("_", "")
    while True:
        m = _VARIANT_SUFFIX.sub("", n)
        if m == n or not m:
            return n
        n = m


def core_helpers(uses, min_uses):
    """The small core of a library worth listing in every prompt: helpers that
    at least `min_uses` sequences include, one per family (the most used).
    uses: name -> number of sequences that include it."""
    rank = lambda name: (uses[name], -len(name), name)   # ties: the plainer name
    best = {}
    for name, k in uses.items():
        if k < min_uses:
            continue
        fam = helper_family(name)
        if fam not in best or rank(name) > rank(best[fam]):
            best[fam] = name
    return set(best.values())


# ── THE LIBRARY ────────────────────────────────────────────────────────────

_LOCAL_INCLUDE = re.compile(r'^\s*#\s*include\s*"(\w+)\.h"', re.M)       # in a header
_UTILS_INCLUDE = re.compile(r'#\s*include\s*"\.\./utils/(\w+)\.h"')      # in a sequence

class HelperLibrary:
    """The utils directory of a database: one header per helper, NAME.h."""

    def __init__(self, root, header_ok):
        """header_ok(path) -> bool: does this header compile on its own, at
        every width the database builds?"""
        # absolute: staging directories link to these headers from elsewhere
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._header_ok = header_ok
        self._thread_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._known = {}           # name -> (canonical or None, headers it includes)

    @contextmanager
    def _locked(self):
        """Across threads (-j) and processes (shards sharing an output). Held
        only to commit new headers: see extract."""
        with self._thread_lock, open(self.root / ".lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def names(self):
        return {h.stem for h in self.root.glob("*.h")}

    def signatures(self, names=None):
        """One declaration per helper in the library (or just the given
        names), e.g. `long long gcd(long long x, long long y);` -- what a
        prompt lists."""
        sigs = []
        for h in sorted(self.root.glob("*.h")):
            if names is not None and h.stem not in names:
                continue
            for f in top_level_functions(h.read_text(errors="replace")):
                if f.name == h.stem:
                    head = f.text[:mask(f.text).index("{")]
                    head = re.sub(r"^((static|inline|__inline__|__inline)\s+)+", "",
                                  " ".join(head.split()))
                    sigs.append(head + ";")
        return sigs

    def _registry(self):
        """name -> (canonical definition, helpers its header includes), for
        every header in the library; the definition is None when the header
        holds no function of its name. A header is written once (atomically,
        see extract) and never changed, so each is read only the first time
        it is seen: a library of thousands costs a directory listing, not
        thousands of reads and parses."""
        with self._cache_lock:
            for e in os.scandir(self.root):
                if not e.name.endswith(".h") or e.name[:-2] in self._known:
                    continue
                stem = e.name[:-2]
                text = Path(e.path).read_text(errors="replace")
                canon = None
                for f in top_level_functions(text):
                    if f.name == stem:
                        canon = canonical(f.text)
                self._known[stem] = (canon, frozenset(_LOCAL_INCLUDE.findall(text)))
            return dict(self._known)

    @staticmethod
    def _header(func, code, includes, deps, anum):
        guard = f"OEIS_UTILS_{func.name.upper()}_H"
        text = func.text if re.search(r"\bstatic\b", func.prefix) else "static " + func.text
        doc = code[func.doc_start:func.start].strip()
        return "\n".join([
            f"/* {func.name}: first extracted from {anum} by create_c_code_database.py. */",
            f"#ifndef {guard}", f"#define {guard}", *includes,
            *[f'#include "{d}.h"' for d in deps], "", *([doc] if doc else []), text, "",
            "#endif", ""])

    def _stage(self, staging, new_headers, uses, known):
        """A directory standing in for the library, for trying things out: the
        new headers, plus the library headers they and `uses` (helpers the
        code includes) need -- transitively, but nothing else."""
        staging.mkdir(parents=True, exist_ok=True)
        todo = set(uses)
        for text in new_headers.values():
            todo |= set(_LOCAL_INCLUDE.findall(text))
        seen = set()
        while todo:
            name = todo.pop()
            if name in seen or name in new_headers:
                continue
            seen.add(name)
            if name in known:            # a missing one fails the compile, as it should
                dst = staging / f"{name}.h"
                if not dst.is_symlink() and not dst.exists():
                    dst.symlink_to(self.root / f"{name}.h")
                todo |= known[name][1]
        for name, text in new_headers.items():
            (staging / f"{name}.h").write_text(text)

    def extract(self, code, anum, verify, tries=3):
        """Move the helpers of a validated function into the library.

        verify(new_code, utils_dir) must compile new_code with utils_dir as
        ../utils and confirm it still gives the validated values. Returns
        (code, helpers it now includes, helpers newly added to the library);
        the code is unchanged when nothing could be moved.

        Everything slow -- compiling headers, re-verifying the function -- is
        done against a snapshot of the library, without the lock. The lock is
        taken only to commit: if meanwhile another job added a helper under
        one of the new names, the whole move is redone against the library as
        it is now (where that helper may simply be reused), up to `tries`
        times, after which the helpers stay in place."""
        funcs = [f for f in top_level_functions(code)
                 if f.name not in ("a", "main") and not f.name.startswith("__")]
        if not funcs:
            return code, [], []
        includes = [l.strip() for l in code.splitlines() if re.match(r"\s*#\s*include\s*<", l)]
        uses = set(_UTILS_INCLUDE.findall(code))
        local = {f.name for f in funcs}

        for _ in range(tries):
            known = self._registry()
            reg = {n: c for n, (c, _deps) in known.items() if c is not None}
            with tempfile.TemporaryDirectory(prefix="oeis_helpers_") as tmp:
                staging = Path(tmp) / "utils"
                reused, new, dropped = set(), {}, set()
                pending = list(funcs)
                while pending:
                    progress = False
                    for f in list(pending):
                        calls = _calls(f, local)
                        if f.name in reg:
                            # the same helper again: reuse it; a different one by
                            # that name stays in its file
                            (reused.add if reg[f.name] == canonical(f.text) else dropped.add)(f.name)
                        elif calls & dropped:
                            dropped.add(f.name)          # depends on a helper that stays put
                        elif calls - reused - set(new):
                            continue                     # move what it calls first
                        else:
                            text = self._header(f, code, includes, sorted(calls), anum)
                            self._stage(staging, {**new, f.name: text}, uses | reused, known)
                            if self._header_ok(staging / f"{f.name}.h"):
                                new[f.name] = text
                            else:
                                dropped.add(f.name)
                        pending.remove(f)
                        progress = True
                    if not progress:                     # mutual recursion: leave it
                        break

                moved = reused | set(new)
                if not moved:
                    return code, [], []
                # a new helper takes the comment above it along; a reused one's
                # comment stays, since there it may as well describe the file
                new_code = code
                for f in sorted((f for f in funcs if f.name in moved), key=lambda f: -f.start):
                    cut = f.doc_start if f.name in new else f.start
                    new_code = new_code[:cut] + new_code[f.end:]
                lines = new_code.split("\n")
                last_include = max((i for i, l in enumerate(lines)
                                    if re.match(r"\s*#\s*include\b", l)), default=-1)
                lines[last_include + 1:last_include + 1] = [
                    f'#include "../utils/{name}.h"' for name in sorted(moved)]
                new_code = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip() + "\n"

                self._stage(staging, new, uses | reused, known)
                if not verify(new_code, staging):
                    return code, [], []
                with self._locked():
                    if any(name in self._registry() for name in new):
                        continue                 # taken meanwhile: redo against it
                    for name, text in new.items():
                        part = self.root / f".{name}.h.tmp"
                        part.write_text(text)
                        os.replace(part, self.root / f"{name}.h")
                    return new_code, sorted(moved), sorted(new)
        return code, [], []
