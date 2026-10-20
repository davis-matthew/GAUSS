#!/usr/bin/env python3
"""
create_c_code_database.py -- build and validate a C implementation of every
sequence in the OEIS.

For each OEIS sequence entry, streamed out of a bare clone of oeisdata (or
read from it by A-number; see tools/oeisdata.py):

  1. collect what is known: the entry's name (%N), offset (%O), keywords (%K),
     formulas (%F), comments, examples and listed terms (%S/%T/%U), plus its
     b-file -- the long term list, which the repo keeps in its LFS store;
  2. ask an LLM -- by default the `claude` CLI in -p mode -- for one function
     `seq_t a(idx_t n)`, generic over its value type seq_t and index type
     idx_t, valid as C11 and C++17 alike, opening with a `/* Formula: ... */`
     comment that states what it computes. Prompts list the helpers already in
     the database (c/utils) as signatures;
  3. build it at every width (variants.py): seq_t of 8 to 128 bits, unsigned
     for `nonn` entries, as C; and arbitrary precision as C++ against
     runtime/oeis_big.hpp. idx_t is uint64_t, or int64_t for a negative offset;
  4. check every build against the terms it can represent: the listed terms
     and a seeded UNIFORM RANDOM SAMPLE of the b-file beyond the listed terms,
     which is what separates a real implementation from a lookup table (with
     no such terms the best it can be is `partial`). A finite sequence with
     every term known (fini, full) is checked against all of them instead,
     up to --full-check-max, and code for it that spells out no table of
     terms validates even with nothing unseen. It validates when the
     arbitrary-precision build matches every one and the 64-bit build every
     one that fits; the other widths are measured, as the largest n through
     which each is exact;
  5. on failure, feed the compiler diagnostics or the mismatching
     (n, expected, got) rows back and retry, until the attempt budget
     (--max-attempts) or the per-sequence time budget (--seq-timeout) runs
     out -- then record `skipped_timeout` and move on, so nothing hard can
     stall a 380k-sequence run. With --escalate-model, the attempts after the
     first --escalate-after go to a stronger model. The model may instead
     answer NO_IMPLEMENTATION when there is no practical way to compute the
     sequence; that is recorded `declined` (after a fresh look from the
     escalation model, if there is one) and left for --retry-failed;
  6. move the helpers of a validated function into c/utils (c_helpers.py), one
     header each, shared with every sequence defining the same helper;
  7. write the function under a standard header -- A-number and name, link,
     offset, keywords, the formula from step 2, per-width ranges, helpers,
     OEIS licence -- and append a record to results.jsonl.

    outdir/
      c/A000/A000045.c          one validated generic function per sequence
      c/utils/gcd.h             shared helpers (#include "../utils/gcd.h")
      c/runtime/oeis_big.hpp    the arbitrary-precision seq_t
      failed/A000/A000045.c     the last answer for sequences that did not validate
      results.jsonl             one record per sequence (append-only, resumable)
      logs/A000/A000045.json    prompts, raw responses, build logs
      bfiles/A000/b000045.txt   b-files fetched from the repo's LFS store

instantiate.py turns a database function into a standalone file for one width.

Examples
--------
The repository is data/oeisdata.git (what `make db` clones) unless --repo
says otherwise.

    # a handful by A-number
    ./create_c_code_database.py --anum A000045 --anum A000217 -o db

    # the whole OEIS, 8 at a time, resumable (re-run to continue)
    ./create_c_code_database.py -o db -j 8

    # SLURM array shard k of 64 (submit with --array=0-63; the script itself
    # never submits jobs)
    ./create_c_code_database.py -o db --shard $SLURM_ARRAY_TASK_ID/64 -j $SLURM_CPUS_PER_TASK

    # Haiku first, Opus for whatever Haiku gets wrong once
    ./create_c_code_database.py -o db --model claude-haiku-4-5-20251001 \\
        --escalate-model claude-opus-5-5 --escalate-after 1

    # a local model behind an OpenAI-compatible server (vLLM), A200000 on;
    # slurm/submit.sh runs this as a GPU job array
    ./create_c_code_database.py -o db --backend openai --model gpt-oss-120b \\
        --openai-base-url http://localhost:8000/v1 --reasoning-effort medium \\
        --max-tokens 16384 --from-anum A200000

    # exercise the whole pipeline without spending tokens
    ./create_c_code_database.py --anum A000045 --backend mock -o /tmp/db
"""

import argparse
import json
import os
import random
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import variants as V
from c_helpers import HelperLibrary, core_helpers

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import oeisdata
from oeisdata import anum_dir

DEFAULT_REPO = Path(__file__).resolve().parents[2] / "data" / "oeisdata.git"

# The VS Code / native install exports its own binary here; falling back to a
# bare "claude" keeps the script usable from a plain shell.
DEFAULT_CLAUDE = os.environ.get("CLAUDE_CODE_EXECPATH") or "claude"

# Status values written to results.jsonl.
OK            = "validated"        # header terms and b-file sample both agree
PARTIAL       = "partial"          # header terms agree, b-file check incomplete
MISMATCH      = "mismatch"         # produced a value OEIS disagrees with
COMPILE_ERROR = "compile_error"
RUNTIME_ERROR = "runtime_error"    # crashed / non-zero exit
TIMEOUT       = "timeout"
NO_CODE       = "no_code"          # LLM returned nothing that looks like C
DECLINED      = "declined"         # LLM says there is no practical way to compute it
LLM_ERROR     = "llm_error"
SKIPPED       = "skipped"
SKIPPED_HARD  = "skipped_timeout"   # ate its time budget; abandoned


# ── OEIS .seq PARSING ──────────────────────────────────────────────────────
#
# The internal format is one `%X Annnnnn payload` line per field. %S/%T/%U
# hold the terms, signs included (oeisdata no longer has the separate signed
# %V/%W/%X lines of the old internal format). One detail is easy to get wrong:
#
#   * %O's first component is the index of the FIRST listed term -- the "n" the
#     generated function is indexed by. It is 0 or 1 for most entries but not
#     all, and getting it wrong shifts the whole sequence.

_FIELD = re.compile(r"^%(\w)\s+(A\d{6})\s?(.*)$")


@dataclass
class SeqEntry:
    anum: str
    name: str = ""
    offset: int = 0
    terms: list = field(default_factory=list)
    keywords: list = field(default_factory=list)
    formulas: list = field(default_factory=list)
    examples: list = field(default_factory=list)
    comments: list = field(default_factory=list)

    @property
    def indices(self):
        """The OEIS index of each listed term."""
        return range(self.offset, self.offset + len(self.terms))


def parse_seq_text(text):
    """Parse one .seq file. Returns a SeqEntry, or None if it has no terms."""
    anum = ""
    name = ""
    offset = None
    terms = []
    keywords, formulas, examples, comments = [], [], [], []

    for line in text.splitlines():
        m = _FIELD.match(line)
        if not m:
            continue
        tag, num, body = m.group(1), m.group(2), m.group(3).strip()
        anum = anum or num
        if tag in "STU":
            terms.extend(_split_terms(body))
        elif tag == "N":
            name = body
        elif tag == "O":
            try:
                offset = int(body.split(",")[0])
            except ValueError:
                pass
        elif tag == "K":
            keywords.extend(k for k in body.rstrip(",").split(",") if k)
        elif tag == "F":
            formulas.append(_strip_attribution(body))
        elif tag == "e":
            examples.append(_strip_attribution(body))
        elif tag == "C":
            comments.append(_strip_attribution(body))

    if not anum or not terms:
        return None
    return SeqEntry(anum=anum, name=name, offset=0 if offset is None else offset,
                    terms=terms, keywords=keywords, formulas=formulas,
                    examples=examples, comments=comments)


def _split_terms(body):
    out = []
    for tok in body.rstrip(",").split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            out.append(int(tok))
        except ValueError:
            # A malformed term would silently shift every index after it, so
            # the term list stops here rather than being quietly renumbered.
            break
    return out


def _strip_attribution(s):
    """Drop the `- _Author Name_, Jan 01 2001` tail OEIS appends to entries."""
    return re.split(r"\s+-\s+_", s)[0].strip()


# ── SEQUENCE SOURCES ───────────────────────────────────────────────────────
#
# The full oeisdata repo is ~380k .seq files plus ~300k b-files. Checking it
# out costs 675k inodes, which blows through the 1M inode quota on this
# cluster's /scratch. So the default source is a BARE clone streamed through
# `git archive` -- a handful of pack files, nothing ever extracted. (This is
# the same trick generate_oeis_db.py uses.)

def iter_entries(args):
    """SeqEntry for the requested A-numbers, read one at a time; or, with none
    requested, for every entry, streamed in repository order."""
    anums = list(args.anum or [])
    if args.list:
        with open(args.list) as fh:
            anums += [ln.strip().upper() for ln in fh
                      if ln.strip() and not ln.startswith("#")]
    if anums:
        for anum in dict.fromkeys(anums):
            text = oeisdata.show(args.repo, oeisdata.seq_path(anum))
            if text is None:
                print(f"[warn] {anum}: not in {args.repo}", file=sys.stderr)
                continue
            e = parse_seq_text(text)
            if e:
                yield e
        return
    for _path, text in oeisdata.iter_seq(args.repo):
        e = parse_seq_text(text)
        if e:
            yield e


# ── B-FILES ────────────────────────────────────────────────────────────────
#
# The b-file is the whole point of the second check. The entry itself lists
# ~30 terms and all of them go into the prompt, so a model that simply emits
# `static const long long t[] = {...}` passes the header check perfectly. The
# b-file holds thousands of terms the model never saw. They come from the
# repository's LFS store (oeisdata.BFileStore).

def parse_bfile(text):
    """b-file -> [(n, value)]. Lines are `n value`, with # comments."""
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            rows.append((int(parts[0]), int(parts[1])))
        except ValueError:
            continue
    rows.sort()
    return rows


# ── PROMPT ─────────────────────────────────────────────────────────────────
#
# The rules of the prompt exist for concrete
# reasons seen in generated output:
#
#   * "indexed at the OEIS offset" -- models default to 0-based, and half of
#     OEIS is 1-based, so without this the answer is right and off by one.
#   * "no lookup table of the terms below" -- the listed terms are in the
#     prompt, so a table passes the header check and fails the b-file sample.
#     Saying so up front is cheaper than burning a retry on it.
#   * "correct for any n in any order" -- memoization is fine, but the harness
#     is free to call in any order, and static state that assumes n increases
#     monotonically silently returns garbage.
#   * "no main" -- the driver supplies it; a second one is a link error.
#   * "seq_t a(idx_t n)", integer operations only, valid C and C++ -- one
#     source is built at every width (variants.py), the arbitrary-precision one
#     as C++ over a class, where floating point and printf of values cannot
#     work; "(seq_t)n * ..." because index arithmetic overflows before the
#     conversion otherwise.
#   * "exact whenever it fits" -- the 64-bit build is held to every term that
#     fits, so the narrow builds are trustworthy up to their Range.
#   * "/* Formula: ... */" -- the header shows the formula the code actually
#     implements, which only the model can say.

PROMPT_TEMPLATE = """\
Write a C function that computes OEIS sequence {anum}.

Name: {name}
Offset: {offset}   (so a({offset}) is the first term listed below)
Keywords: {keywords}
{formulas}{comments}{examples}
First {n_terms} terms, as (n, a(n)) pairs:
{terms}

Requirements:
1. Output EXACTLY ONE fenced code block, ```c ... ```, and nothing else that
   matters -- no prose before or after that I need to read. (The one
   exception is requirement 10.)
2. The block must define exactly this function, with external linkage
   (do NOT mark it `static`):
       seq_t a(idx_t n)
   seq_t and idx_t are integer types supplied by the build; do not define
   them.
   - idx_t, the index, is {idx_desc}.
   - seq_t, the value, is chosen per build: {seq_types},
     or an arbitrary-precision integer class (the same code is then compiled
     as C++17).
   So:
   - compute values in seq_t, converting the index first:
     (seq_t)n * ((seq_t)n + 1) / 2, not n * (n + 1) / 2;
   - on seq_t use only + - * / % (truncating, as in C), comparisons, ++ --,
     compound assignment and & | ^ << >>, mixed freely with integer
     constants and idx_t; no floating point and no <math.h> on values, and
     no printf of them; cast a value to a native integer, (long long)x, only
     where it is certain to be small (an array index, a loop bound);
   - the code must be valid C11 and C++17 alike: cast the result of malloc,
     no variable-length arrays or designated initializers, #include
     <stdbool.h> for bool, and nothing named new, class, or template.
   It may also define static helpers (over seq_t where they handle values),
   static tables of genuinely irregular constants, and #include any standard
   header.{helpers}
3. Do NOT define main(). Do not read or write files, stdin, or stdout.
4. Index it exactly the way OEIS does: a({offset}) is the first term above,
   and a(n) is the term at index n for every n >= {offset}. Behaviour below
   the offset does not matter.
5. COMPUTE the sequence. Do not hardcode a lookup table of the terms listed
   above -- the function is checked against thousands of further terms from
   the sequence's b-file that are not shown here.
6. It must return the correct value for any n >= {offset} in ANY order of
   calls (memoize with static state if you like, but do not assume calls
   arrive in increasing n).
7. It should stay well under {run_timeout} seconds per call for n up to about
   {max_n}. Prefer an O(n) or better method; if the sequence genuinely needs a
   search or a sieve, keep the constant factor small.
8. Every value must be exact whenever it fits in seq_t: the arbitrary-
   precision build is checked against every term, and the 64-bit build
   against every term that fits in 64 bits. So keep intermediate values no
   larger than they need to be (compute a binomial multiplicatively, say,
   not as a quotient of factorials).
9. Begin the code block with a comment stating the formula the code
   implements, in OEIS notation:
       /* Formula: a(n) = n*(n+1)/2 */
   For a recurrence give its initial values too (a(n) = a(n-1) + a(n-2),
   a(0) = 0, a(1) = 1); if the code computes by a search or a sieve rather
   than a formula, say that in a few words instead.
10. If there is NO practical way to compute this sequence, do not write
   code. Instead reply with exactly one line:
       NO_IMPLEMENTATION: <one sentence saying why>
   This is for sequences that cannot honestly be computed from a definition:
   - even the listed terms took a major search or a research result that no
     short program can redo within the time limit (keyword "hard" often
     means this);
   - the terms are empirical data, not derived from anything;
   - the definition is vague, or depends on an open problem.
   Do NOT use it just because the sequence is tricky or slow. A brute-force
   search or sieve that gets the listed terms within the limit is still
   worth writing.
"""

RETRY_TEMPLATE = """\
That C function is not correct. Here is what happened:

{feedback}

Send a corrected version: the same single ```c block defining
`seq_t a(idx_t n)`, under all of the original requirements. Fix the cause
rather than special-casing the indices listed above. (If it is now clear
that requirement 10 applies, give the NO_IMPLEMENTATION line instead.)
"""

_DECLINE = re.compile(r"^[\s>*_`]*NO_IMPLEMENTATION[*_`]*\s*:[\s*_`]*(.+)$", re.M)


HELPERS_TEMPLATE = """
   These helper functions are already written and tested. To use one,
   #include "../utils/NAME.h" for its NAME (e.g. #include "../utils/gcd.h")
   and call it; do not define a function with any of these names yourself:
{signatures}"""


class PromptHelpers:
    """The helper signatures a prompt lists. `all` lists the whole library,
    which grows with the sweep (2000+ helpers, ~25k tokens, by the end of a
    50k-sequence run); `core` lists only the helpers that at least min_uses
    validated or partial sequences include, one per family of variants
    (c_helpers.core_helpers), recounted from results.jsonl every few minutes.
    Every helper stays includable either way."""

    REFRESH = 600

    def __init__(self, library, results_path, mode, min_uses):
        self.library, self.results_path = library, Path(results_path)
        self.mode, self.min_uses = mode, min_uses
        self._lock = threading.Lock()
        self._at, self._sigs = 0.0, []

    def signatures(self):
        if self.mode == "all":
            return self.library.signatures()
        with self._lock:
            if time.time() - self._at > self.REFRESH:
                self._sigs = self.library.signatures(core_helpers(self._uses(), self.min_uses))
                self._at = time.time()
            return self._sigs

    def _uses(self):
        latest = {}
        if self.results_path.is_file():
            with open(self.results_path) as fh:
                for line in fh:
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    latest[rec["anum"]] = rec
        have = self.library.names()
        uses = {}
        for rec in latest.values():
            if rec.get("status") in (OK, PARTIAL):
                for h in set(rec.get("helpers") or ()) & have:
                    uses[h] = uses.get(h, 0) + 1
        return uses


def build_prompt(entry, n_terms, run_timeout, max_n, helpers=()):
    shown = list(zip(entry.indices, entry.terms))[:n_terms]
    terms = "\n".join(f"  a({n}) = {v}" for n, v in shown)

    def block(title, items, limit, width=300):
        items = [i[:width] for i in items[:limit] if i.strip()]
        if not items:
            return ""
        return title + "\n" + "\n".join("  " + i for i in items) + "\n\n"

    return PROMPT_TEMPLATE.format(
        anum=entry.anum,
        name=entry.name or "(no description)",
        offset=entry.offset,
        keywords=", ".join(entry.keywords) or "(none)",
        formulas=block("Formulas from the OEIS entry:", entry.formulas, 8),
        comments=block("Comments from the OEIS entry:", entry.comments, 4),
        examples=block("Examples from the OEIS entry:", entry.examples, 4),
        terms=terms,
        n_terms=len(shown),
        run_timeout=run_timeout,
        max_n=max_n,
        idx_desc=("uint64_t, unsigned: take care with n - 1 and with loops\n"
                  "     counting down to 0" if entry.offset >= 0 else "int64_t"),
        seq_types=("an unsigned integer of 8, 16, 32,\n     64 or 128 bits (uint8_t "
                   "... uint64_t, unsigned __int128)" if "nonn" in entry.keywords
                   else "a signed integer of 8, 16, 32,\n     64 or 128 bits (int8_t "
                        "... int64_t, __int128)"),
        helpers=HELPERS_TEMPLATE.format(
            signatures="\n".join("       " + sig for sig in helpers)) if helpers else "",
    )


# ── LLM BACKENDS ───────────────────────────────────────────────────────────

class LLMError(Exception):
    pass


class UsageLimitError(LLMError):
    """The account is out of usage. `resets_at` is when the message says it
    comes back (epoch seconds), or None if it does not say."""
    def __init__(self, msg, resets_at=None):
        super().__init__(msg)
        self.resets_at = resets_at


class Aborted(Exception):
    """Ctrl-C while waiting out a usage limit: drop the sequence unrecorded."""


# What the CLI says when the account is out of usage, in its various phrasings
# ("Claude AI usage limit reached|<epoch>", "5-hour limit reached ∙ resets
# 3pm", "You've hit your limit · resets Oct 9, 5pm (Europe/London)", ...).
_LIMIT = re.compile(r"usage limit|limit reached|hit your (?:usage )?limit"
                    r"|out of (?:extra )?usage|rate[ _-]?limit", re.I)
_RESET_EPOCH = re.compile(r"limit reached\|(\d{9,11})")
_RESET_IN = re.compile(r"resets?\s+in\s+(?:(\d+)\s*h\w*)?[\s,]*(?:(\d+)\s*m\w*)?", re.I)
_RESET_AT = re.compile(
    r"resets?\s+(?:at\s+|on\s+)?"
    r"(?:(?P<date>[a-z]{3,9}\.?\s+\d{1,2}),?\s+(?:at\s+)?"
    r"|(?P<wday>mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+(?:at\s+)?)?"
    r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ampm>[ap]\.?m\.?)?"
    r"(?:\s*\((?P<tz>[A-Za-z_]+(?:/[A-Za-z0-9_+\-]+)*)\))?", re.I)
_WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def parse_reset(text, now=None):
    """The reset time a usage-limit message names, as epoch seconds, or None.
    A bare clock time is the next one to come; without a (Zone/Name) it is in
    local time, which is the CLI's own."""
    now = time.time() if now is None else now
    if m := _RESET_EPOCH.search(text):
        return float(m.group(1))
    if (m := _RESET_IN.search(text)) and (m.group(1) or m.group(2)):
        return now + 3600 * int(m.group(1) or 0) + 60 * int(m.group(2) or 0)
    m = _RESET_AT.search(text)
    if not m or not (m["m"] or m["ampm"]):       # a lone number is not a time
        return None
    h, mi = int(m["h"]), int(m["m"] or 0)
    if m["ampm"]:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if m["ampm"][0].lower() == "p" else 0)
    if h > 23 or mi > 59:
        return None
    try:
        tz = ZoneInfo(m["tz"]) if m["tz"] else None
    except Exception:
        tz = None
    t = datetime.fromtimestamp(now, tz).replace(hour=h, minute=mi, second=0, microsecond=0)
    if m["date"]:
        day = m["date"].replace(".", "")
        for fmt in ("%b %d %Y", "%B %d %Y"):
            try:
                d = datetime.strptime(f"{day} {t.year}", fmt)
                break
            except ValueError:
                d = None
        if d is None:
            return None
        t = t.replace(month=d.month, day=d.day)
        if t.timestamp() < now - 86400:           # "Jan 2" seen on Dec 31
            t = t.replace(year=t.year + 1)
    elif m["wday"]:
        t += timedelta(days=(_WEEKDAYS.index(m["wday"][:3].lower()) - t.weekday()) % 7)
        if t.timestamp() <= now:
            t += timedelta(days=7)
    elif t.timestamp() <= now:
        t += timedelta(days=1)
    return t.timestamp()


class UsageGate:
    """Holds every worker while the account is out of usage.

    The first worker to hit the limit closes the gate until the reset the
    message names (or --limit-retry from now, if it names none), and every
    LLM call waits on it. When that time comes, one worker goes ahead alone:
    its call is the probe. Success reopens the gate for all; another limit
    message closes it again until the reset that one names. Without this, a
    limit hit on a long run turns everything after it into llm_error."""

    MARGIN = 60          # past the stated reset: clock skew, minute rounding

    def __init__(self, retry):
        self.retry = retry
        self.cond = threading.Condition()
        self.resume_at = 0.0             # closed until then; 0 = never closed
        self.probing = False
        self.stopped = False
        self.announced = 0.0

    def enter(self):
        """Wait until this worker may call the LLM. Returns (seconds waited,
        whether this call is the probe)."""
        t0 = time.time()
        with self.cond:
            while True:
                if self.stopped:
                    raise Aborted()
                now = time.time()
                if now < self.resume_at:
                    self.cond.wait(min(self.resume_at - now, 60))
                elif self.probing:
                    self.cond.wait(60)
                else:
                    probe = self.probing = bool(self.resume_at)
                    return time.time() - t0, probe

    def passed(self, probe):
        with self.cond:
            if self.resume_at and not probe:
                # a call sent before the limit hit, finishing late: says
                # nothing about now, so the gate stays shut for the probe
                return
            if self.resume_at:
                print(f"[usage limit] available again at {time.strftime('%H:%M')}; resuming",
                      flush=True)
            self.resume_at, self.probing = 0.0, False
            self.cond.notify_all()

    def released(self, probe):
        """The call failed some other way; if it was the probe, let another try."""
        if probe:
            with self.cond:
                self.probing = False
                self.cond.notify_all()

    def tripped(self, exc):
        with self.cond:
            now = time.time()
            stated = exc.resets_at is not None and now < exc.resets_at < now + 8 * 86400
            until = exc.resets_at + self.MARGIN if stated else now + self.retry
            # several workers trip at once; keep the latest
            self.resume_at = max(self.resume_at, until)
            self.probing = False
            if abs(self.resume_at - self.announced) > self.MARGIN:
                self.announced = self.resume_at
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(self.resume_at))
                print(f"[usage limit] {str(exc)[:200]}\n[usage limit] pausing all workers "
                      f"until {when} ({(self.resume_at - now) / 60:.0f} min"
                      f"{'' if stated else ', reset time not given; will probe'})",
                      flush=True)
            self.cond.notify_all()

    def abort(self):
        with self.cond:
            self.stopped = True
            self.cond.notify_all()


def call_llm(prompt, cfg, model):
    """The backend call, waiting out usage limits (unless --limit-retry 0).
    Returns (text, meta, seconds spent paused)."""
    paused = 0.0
    while True:
        waited, probe = cfg.gate.enter()
        paused += waited
        try:
            text, meta = BACKENDS[cfg.backend](prompt, cfg, model)
        except UsageLimitError as exc:
            if cfg.limit_retry <= 0:
                cfg.gate.released(probe)
                raise
            cfg.gate.tripped(exc)
            continue
        except BaseException:
            cfg.gate.released(probe)
            raise
        cfg.gate.passed(probe)
        return text, meta, paused


# Token accounting kept for every generation, per attempt (logs) and summed
# per sequence (results.jsonl). Thinking tokens are part of output_tokens,
# reported separately; cache tokens are input served from or written to the
# prompt cache (the claude CLI's own system prompt is most of them).
USAGE_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
              "output_tokens", "thinking_tokens", "cost_usd")


def add_usage(total, meta):
    for k in USAGE_KEYS:
        total[k] = total.get(k, 0) + (meta.get(k) or 0)
    return total


def call_claude_cli(prompt, cfg, model=None):
    """`claude -p` with the prompt on stdin. Returns (text, meta)."""
    cmd = [cfg.claude_path, "-p", "--output-format", "json"]
    if model:
        cmd += ["--model", model]
    # In -p mode a tool call that needs permission is denied anyway; naming the
    # tools keeps a generation turn from wandering into the filesystem at all.
    cmd += ["--disallowed-tools", "Bash Edit Write Read Glob Grep WebFetch WebSearch Task"]
    cmd += cfg.claude_extra_args
    try:
        p = subprocess.run(cmd, input=prompt, capture_output=True, text=True,
                           timeout=cfg.llm_timeout)
    except subprocess.TimeoutExpired:
        raise LLMError(f"claude CLI timed out after {cfg.llm_timeout}s")
    try:
        obj = json.loads(p.stdout)
    except json.JSONDecodeError:
        obj = None
    if not isinstance(obj, dict):
        obj = None
    # A failed turn still prints its JSON result, with the reason in "result".
    if p.returncode != 0 or (obj and obj.get("is_error")):
        msg = " ".join(s.strip() for s in (str(obj.get("result") or "") if obj else p.stdout,
                                           p.stderr) if s.strip())
        if _LIMIT.search(msg) or (obj and obj.get("api_error_status") == 429):
            raise UsageLimitError(f"claude CLI: {msg[:300]}", parse_reset(msg))
        raise LLMError(f"claude CLI exit {p.returncode}: {msg[:500]}")
    if obj is None:
        # Older/newer CLIs that ignore --output-format still give usable text.
        return p.stdout, {"backend": "claude-cli"}
    text = obj.get("result") or obj.get("content") or ""
    if isinstance(text, list):  # content-block form
        text = "".join(b.get("text", "") for b in text if isinstance(b, dict))
    # modelUsage covers every model the CLI called (it may make small side
    # calls of its own), so the totals come from there; the generating model
    # is the one that wrote the most.
    per_model = obj.get("modelUsage") or {}
    def total(key):
        return sum((m.get(key) or 0) for m in per_model.values())
    meta = {"backend": "claude-cli",
            "model": max(per_model, key=lambda k: per_model[k].get("outputTokens") or 0)
                     if per_model else model,
            "session_id": obj.get("session_id"),
            "input_tokens": total("inputTokens"),
            "cache_creation_input_tokens": total("cacheCreationInputTokens"),
            "cache_read_input_tokens": total("cacheReadInputTokens"),
            "output_tokens": total("outputTokens"),
            "thinking_tokens": total("thinkingTokens"),
            "cost_usd": obj.get("total_cost_usd"),
            "duration_ms": obj.get("duration_api_ms"),
            "model_usage": per_model}
    if not text.strip():
        raise LLMError("claude CLI returned an empty result")
    return text, meta


def call_anthropic_api(prompt, cfg, model=None):
    """Direct Messages API call; needs ANTHROPIC_API_KEY and the anthropic SDK."""
    try:
        import anthropic
    except ImportError:
        raise LLMError("backend=api needs the `anthropic` package")
    client = anthropic.Anthropic(timeout=cfg.llm_timeout)
    try:
        msg = client.messages.create(
            model=model or "claude-sonnet-5",
            max_tokens=cfg.max_tokens,
            messages=[{"role": "user", "content": prompt}])
    except anthropic.RateLimitError as exc:
        try:
            wait = float(exc.response.headers.get("retry-after"))
        except (AttributeError, TypeError, ValueError):
            wait = None
        raise UsageLimitError(f"anthropic API: {exc}",
                              time.time() + wait if wait is not None else None)
    except Exception as exc:                       # SDK raises a family of these
        raise LLMError(f"anthropic API: {exc}")
    text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
    u = msg.usage
    return text, {"backend": "api", "model": msg.model,
                  "input_tokens": u.input_tokens,
                  "cache_creation_input_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0,
                  "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
                  "output_tokens": u.output_tokens,
                  "thinking_tokens": 0}                  # no extended thinking requested


_THINK = re.compile(r"<think>.*?</think>\s*", re.S)


def call_openai_compat(prompt, cfg, model=None):
    """An OpenAI-compatible /chat/completions endpoint: a local vLLM server
    (tools/c_code_db/slurm/) or anything else that speaks the protocol.

    A local server has no usage limit, but it can be briefly unreachable --
    still loading, or restarting -- so connection failures and 5xx answers
    are retried for up to --openai-wait seconds before the call fails;
    otherwise a dead server would turn the rest of a shard into llm_error."""
    import urllib.error
    import urllib.request
    body = {"model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": cfg.max_tokens}
    if cfg.reasoning_effort:
        body["reasoning_effort"] = cfg.reasoning_effort
    if cfg.temperature is not None:
        body["temperature"] = cfg.temperature
    headers = {"Content-Type": "application/json"}
    if key := os.environ.get("OPENAI_API_KEY"):
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(cfg.openai_base_url.rstrip("/") + "/chat/completions",
                                 json.dumps(body).encode(), headers)
    deadline = time.time() + cfg.openai_wait
    while True:
        try:
            with urllib.request.urlopen(req, timeout=cfg.llm_timeout) as r:
                obj = json.load(r)
            break
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            if exc.code < 500 and exc.code != 429:     # bad request: retrying will not help
                raise LLMError(f"openai-compat HTTP {exc.code}: {detail}")
            err = f"HTTP {exc.code}: {detail}"
        except TimeoutError:
            raise LLMError(f"openai-compat call timed out after {cfg.llm_timeout}s")
        except (urllib.error.URLError, OSError) as exc:
            err = str(exc)
        if time.time() >= deadline:
            raise LLMError(f"openai-compat server unavailable for {cfg.openai_wait:.0f}s: {err}")
        time.sleep(10)
    try:
        choice = obj["choices"][0]
        msg = choice["message"]
    except (KeyError, IndexError, TypeError):
        raise LLMError(f"openai-compat: unexpected response {str(obj)[:300]}")
    # vLLM's reasoning parsers put the chain of thought in its own field; a
    # server started without one leaves <think> blocks in the content.
    text = _THINK.sub("", msg.get("content") or "")
    reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
    u = obj.get("usage") or {}
    meta = {"backend": "openai", "model": obj.get("model") or model,
            "input_tokens": u.get("prompt_tokens", 0),
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0,
            "output_tokens": u.get("completion_tokens", 0),
            "thinking_tokens": (u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0,
            "cost_usd": 0.0,
            "finish_reason": choice.get("finish_reason"),
            "reasoning_chars": len(reasoning)}
    if not text.strip():
        raise LLMError(f"openai-compat returned no answer (finish_reason="
                       f"{choice.get('finish_reason')}; raise --max-tokens if 'length')")
    return text, meta


def call_mock(prompt, cfg, model=None):
    """No LLM: emits a deliberately wrong function.

    For smoke-testing the plumbing -- parsing, compiling, running, sampling,
    the retry loop and the record format -- without spending tokens. It is
    supposed to come back as a mismatch."""
    return "```c\nseq_t a(idx_t n) { return (seq_t)n; }\n```", {"backend": "mock"}


BACKENDS = {"claude": call_claude_cli, "api": call_anthropic_api, "openai": call_openai_compat,
            "mock": call_mock}


# ── C EXTRACTION, COMPILATION, EXECUTION ───────────────────────────────────

_FENCE = re.compile(r"```[ \t]*(?:c|C|cpp|c\+\+)?[ \t]*\n(.*?)```", re.S)


def extract_c_code(text):
    """Pull the function out of the model's reply, or None."""
    blocks = _FENCE.findall(text)
    if blocks:
        # More than one block happens (an explanation snippet alongside the
        # answer); the one that actually defines `a` is the answer.
        defining = [b for b in blocks if re.search(r"\ba\s*\(\s*(idx_t|long\s+long)", b)]
        return (max(defining, key=len) if defining else max(blocks, key=len)).strip()
    # Unfenced replies are common enough to be worth salvaging.
    if re.search(r"\b(seq_t|long\s+long)\s+a\s*\(", text):
        return text.strip()
    return None


def build_files(cfg, variant, idx_ctype):
    """The prelude defining seq_t/idx_t for one variant, and its driver,
    written once per run into cfg.build_dir."""
    d = Path(cfg.build_dir)
    pre = d / f"prelude_{variant.name}_{idx_ctype}.h"
    drv = d / ("driver.cpp" if variant.big else "driver.c")
    if not pre.exists():
        pre.write_text(V.prelude(variant, idx_ctype))
    if not drv.exists():
        drv.write_text(V.DRIVER_CXX if variant.big else V.DRIVER_C)
    return pre, drv


def compile_variant(code, workdir, cfg, variant, idx_ctype, utils_dir=None):
    """Compile the generic code for one variant. Returns (exe or None, log).

    With utils_dir, the code is laid out as it is in the database -- a
    directory beside utils/ -- so its `#include "../utils/NAME.h"` resolve."""
    workdir = Path(workdir) / variant.name
    workdir.mkdir()
    src = workdir / "gen.c"
    if utils_dir is not None:
        (workdir / "utils").symlink_to(Path(utils_dir).resolve())
        (workdir / "src").mkdir()
        src = workdir / "src" / "gen.c"
    src.write_text(code + "\n")
    exe = workdir / "prog"
    pre, drv = build_files(cfg, variant, idx_ctype)
    cmd = V.compile_command(variant, cfg.cc, cfg.cflags, cfg.cxx, pre, src, drv, exe)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=cfg.compile_timeout)
    except subprocess.TimeoutExpired:
        return None, f"compiler timed out after {cfg.compile_timeout}s"
    log = (p.stdout + p.stderr).strip()
    return (exe if p.returncode == 0 else None), log


def _limits(cfg):
    """Applied in the child: a runaway generated function should not be able to
    take the node down with it."""
    def apply():
        mem = cfg.mem_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
        cpu = int(cfg.run_timeout) + 1
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
        resource.setrlimit(resource.RLIMIT_FSIZE, (1 << 20, 1 << 20))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    return apply


def run_indices(exe, indices, cfg):
    """Evaluate a(n) for each index. Returns (values, status, note).

    Partial output is kept: a timeout or a crash on index 5000 does not throw
    away the 4999 values that were already correct."""
    if not indices:
        return {}, OK, ""
    payload = "".join(f"{n}\n" for n in indices)
    # One process for the whole batch; the wall clock is scaled by the number
    # of indices but capped, so a slow-per-call function is caught rather than
    # amortised away.
    wall = min(cfg.run_timeout * max(1, len(indices)), cfg.batch_timeout)
    proc = subprocess.Popen([str(exe)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, preexec_fn=_limits(cfg),
                            start_new_session=True)
    status, note = OK, ""
    try:
        out, err = proc.communicate(payload, timeout=wall)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            proc.kill()
        out, err = proc.communicate()
        status, note = TIMEOUT, f"killed after {wall:.0f}s"
    else:
        if proc.returncode != 0:
            status = RUNTIME_ERROR
            sig = -proc.returncode if proc.returncode < 0 else None
            note = (f"killed by signal {sig} ({signal.Signals(sig).name})" if sig
                    else f"exit status {proc.returncode}")
            if err.strip():
                note += f": {err.strip()[:200]}"

    values = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2:
            try:
                values[int(parts[0])] = int(parts[1])
            except ValueError:
                pass
    return values, status, note


# ── VALIDATION ─────────────────────────────────────────────────────────────

def checkable(pairs, max_n):
    """(n, expected) pairs inside the index cap. Values of any size: the
    arbitrary-precision build checks them all, each fixed width those that fit."""
    return [(n, v) for n, v in pairs if n <= max_n]


def compare(expected, values):
    """Returns (n_ok, mismatches, missing)."""
    ok, mismatches, missing = 0, [], []
    for n, exp in expected:
        if n not in values:
            missing.append(n)
        elif values[n] == exp:
            ok += 1
        else:
            mismatches.append((n, exp, values[n]))
    return ok, mismatches, missing


def describe(label, mismatches, missing, note):
    lines = []
    if mismatches:
        lines.append(f"{label}: {len(mismatches)} wrong value(s). "
                     f"First few (n, expected, your function returned):")
        lines += [f"    a({n}) should be {exp}, got {got}"
                  for n, exp, got in mismatches[:6]]
    if missing:
        lines.append(f"{label}: no value produced for {len(missing)} index/indices, "
                     f"starting at n = {missing[0]}"
                     + (f" ({note})" if note else ""))
    elif note and not mismatches:
        lines.append(f"{label}: {note}")
    return "\n".join(lines)


# ── PER-SEQUENCE PIPELINE ──────────────────────────────────────────────────

def is_complete(entry):
    """Finite, with every term known (keywords fini and full)."""
    return {"fini", "full"} <= set(entry.keywords)


def sample_bfile(entry, rows, cfg):
    """A uniform random sample of checkable b-file indices beyond the entry's
    listed terms.

    Only unseen terms tell an implementation from a table of the terms in the
    prompt (or in the model's memory of the entry); for sequences whose b-file
    is just the listed terms -- often the hard ones, posets or groups of order
    n -- the sample is empty and the function can at best be `partial`.
    Seeded per sequence so a re-run (or a re-run of one shard) draws the same
    indices and a mismatch stays reproducible."""
    listed = set(entry.indices)
    pool = [r for r in checkable(rows, cfg.bfile_max_n) if r[0] not in listed]
    if not pool:
        return []
    if is_complete(entry) and len(pool) <= cfg.full_check_max:
        return pool          # a finite sequence short enough to check outright
    rng = random.Random(f"{cfg.seed}:{entry.anum}")
    k = min(cfg.bfile_samples, len(pool))
    return sorted(rng.sample(pool, k))


class Plan:
    """What one sequence is checked against, per variant."""

    def __init__(self, entry, header, sample, rows, max_n):
        self.idx_ctype = V.index_type(entry.offset)
        self.variants = V.variants_for(entry)
        known = dict(zip(entry.indices, entry.terms))
        known.update(rows)
        self.known = sorted(known.items())        # every term on record, any n
        self.checks = {}
        base = dict(header + sample)
        for v in self.variants:
            pts = {n: val for n, val in base.items() if v.fits(val)}
            # also the last index whose value still fits: where an overflow in
            # the middle of the computation is most likely to show
            edge = V.fits_through(v, self.known)
            if edge is not None and edge <= max_n:
                pts[edge] = known[edge]
            self.checks[v.name] = sorted(pts.items())


def evaluate(code, cfg, plan, utils_dir=None):
    """Build and run every variant. Returns {name: {exe_ok, log, values, status, note}}."""
    results = {}
    with tempfile.TemporaryDirectory(prefix="oeis_eval_", dir=cfg.tmpdir) as wd:
        for v in plan.variants:
            exe, clog = compile_variant(code, wd, cfg, v, plan.idx_ctype, utils_dir)
            r = {"exe_ok": exe is not None, "log": clog, "values": {}, "status": OK, "note": ""}
            if exe is not None:
                r["values"], r["status"], r["note"] = run_indices(
                    exe, [n for n, _ in plan.checks[v.name]], cfg)
            results[v.name] = r
            if exe is None:
                break                             # one compile error is enough to report
    return results


def same_results(code, utils_dir, previous, cfg, plan):
    """Does code, compiled against utils_dir, behave exactly as before at every width?"""
    now = evaluate(code, cfg, plan, utils_dir)
    return all(now.get(k, {}).get("exe_ok") and now[k]["values"] == r["values"]
               for k, r in previous.items())


_FORMULA = re.compile(r"/\*\s*Formula:\s*(.*?)\*/[ \t]*\n?|//[ \t]*Formula:[ \t]*([^\n]*)\n?", re.S)


_INT_LITERAL = re.compile(r"(?<![\w.])(0[xX][0-9a-fA-F]+|0[0-7]*|[1-9][0-9]*)[uUlL]*(?![\w.])")


def tabulated_terms(code, terms, min_value=10, min_hits=4):
    """The listed terms the code spells out as integer literals, if they look
    like a lookup table: at least `min_hits` of the distinct terms with
    |value| >= min_value, and at least half of them. Small terms are left out
    because 0, 1, 2 ... turn up in any code; a recurrence's initial values
    are a few terms, not half. Returns the sorted hits, or [] if no table."""
    code = re.sub(r"/\*.*?\*/|//[^\n]*", " ", code, flags=re.S)
    literals = set()
    for m in _INT_LITERAL.finditer(code):
        t = m.group(1)
        literals.add(int(t, 16) if t[:2] in ("0x", "0X") else int(t, 8) if len(t) > 1 and t[0] == "0"
                     else int(t))
    big = {abs(t) for t in terms if abs(t) >= min_value}
    hits = big & literals
    return sorted(hits) if len(hits) >= max(min_hits, (len(big) + 1) // 2) else []


def split_formula(code):
    """The model's `/* Formula: ... */` comment, taken out of the code: it goes
    in the file header instead. Returns (code, formula or None)."""
    m = _FORMULA.search(code)
    if not m:
        return code, None
    formula = " ".join((m.group(1) or m.group(2) or "").split()).rstrip(" .")
    return (code[:m.start()] + code[m.end():]).strip(), formula or None


# what a partial result is restored from if a later attempt does worse
BEST_FIELDS = ("status", "note", "ranges", "formula", "mismatches", "bfile_samples_checked",
               "max_n_verified", "lookup_table")


def attempt_model(cfg, attempt):
    """The model for a 1-based attempt: --model for the first --escalate-after
    attempts, --escalate-model for the rest (if given)."""
    if cfg.escalate_model and attempt > cfg.escalate_after:
        return cfg.escalate_model
    return cfg.model


def process_sequence(entry, cfg, store, out):
    """Generate, validate and record one sequence. Returns the record dict."""
    started = time.time()
    header = checkable(list(zip(entry.indices, entry.terms)), cfg.bfile_max_n)
    text, bsource = store.get(entry.anum)
    rows = parse_bfile(text) if text else []
    sample = sample_bfile(entry, rows, cfg)
    plan = Plan(entry, header, sample, rows, cfg.bfile_max_n)
    results = {}

    rec = {"anum": entry.anum, "name": entry.name, "offset": entry.offset,
           "keywords": entry.keywords, "status": SKIPPED, "attempts": 0,
           "header_terms_checked": len(header), "header_terms_listed": len(entry.terms),
           "bfile_source": bsource, "bfile_terms": len(rows),
           "bfile_samples_checked": 0, "max_n_verified": None,
           "mismatches": [], "note": "", "llm": {}, "code_path": None,
           "helpers": [], "helpers_new": [], "ranges": {}, "formula": None,
           "lookup_table": False, "model": None, "attempt_models": [], "usage": {}, "usage_by_model": {},
           "seconds": 0.0, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S")}

    prompt = build_prompt(entry, cfg.prompt_terms,
                          cfg.run_timeout, cfg.bfile_max_n,
                          helpers=cfg.prompt_helpers.signatures() if cfg.helpers else ())
    log = {"anum": entry.anum, "prompt": prompt, "attempts": []}
    feedback, code, best = None, None, None

    # A hard sequence gets a fixed budget and then gets abandoned. Some
    # entries are open research problems, and on a sweep of the whole OEIS the
    # tail of those is long enough to stall a job array; better to bank
    # `skipped_timeout` and move on. (`--retry-failed` picks them back up.)
    deadline = started + cfg.seq_timeout if cfg.seq_timeout else None
    paused = 0.0       # waiting out usage limits, not counted against the budget

    for attempt in range(1, cfg.max_attempts + 1):
        if deadline and time.time() - paused > deadline and attempt > 1:
            rec["status"] = SKIPPED_HARD
            rec["note"] = (f"gave up after {time.time() - started:.0f}s "
                           f"({attempt - 1} attempt(s), budget {cfg.seq_timeout:.0f}s)")
            break
        rec["attempts"] = attempt
        model = attempt_model(cfg, attempt)
        this_prompt = prompt if feedback is None else (
            prompt + "\n\nYour previous answer:\n```c\n" + (code or "") + "\n```\n\n"
            + RETRY_TEMPLATE.format(feedback=feedback))

        try:
            text, meta, waited = call_llm(this_prompt, cfg, model)
            paused += waited
        except LLMError as exc:
            # A generation that timed out will time out again; anything else
            # (auth, rate limit, a transport hiccup) is worth one more go
            # inside the budget.
            timed_out = "timed out" in str(exc)
            rec["status"] = SKIPPED_HARD if timed_out else LLM_ERROR
            rec["note"] = str(exc)
            log["attempts"].append({"n": attempt, "model": model, "error": str(exc)})
            if timed_out or attempt == cfg.max_attempts:
                break
            continue
        rec["llm"] = {k: v for k, v in meta.items() if k != "model_usage"}
        rec["model"] = meta.get("model") or model or rec["model"]
        rec["attempt_models"].append(rec["model"])
        add_usage(rec["usage"], meta)
        add_usage(rec["usage_by_model"].setdefault(rec["model"] or "default", {}), meta)

        code = extract_c_code(text)
        if code:
            code, rec["formula"] = split_formula(code)
        entry_log = {"n": attempt, "response": text, "meta": meta}
        if feedback is not None:
            # Only the retry prompts are logged in full; the first one is
            # log["prompt"] and repeating it per attempt bloats the file.
            entry_log["retry_prompt"] = this_prompt
        declined = None if code else _DECLINE.search(text)
        if declined:
            rec["status"], rec["note"] = DECLINED, declined.group(1).strip()[:300]
            log["attempts"].append(entry_log)
            # The cheap model's word is not final: the escalation model gets a
            # fresh look, without the decline in front of it to agree with.
            if attempt < cfg.max_attempts and attempt_model(cfg, attempt + 1) != model:
                feedback, code = None, None
                continue
            break
        if not code:
            rec["status"], rec["note"] = NO_CODE, "no C code block in the response"
            feedback = "Your reply contained no ```c code block at all."
            log["attempts"].append(entry_log)
            continue

        results = evaluate(code, cfg, plan, cfg.helpers.root if cfg.helpers else None)
        failed_build = next((V.parse_variant(k) for k, r in results.items() if not r["exe_ok"]), None)
        entry_log["builds"] = {k: {"log": r["log"][:2000], "status": r["status"]}
                               for k, r in results.items()}
        if failed_build:
            clog = results[failed_build.name]["log"]
            rec["status"], rec["note"] = COMPILE_ERROR, clog[:400]
            feedback = (f"It does not compile {V.describe(failed_build, plan.idx_ctype)}:"
                        f"\n\n" + clog[:3000])
            log["attempts"].append(entry_log)
            continue

        # The arbitrary-precision build is the reference: every term. The
        # 64-bit build must be exact wherever the value fits. Narrower and
        # wider widths are only measured, into the Range line.
        big = results["big"]
        wide = next(v for v in plan.variants if v.bits == 64)
        w64 = results[wide.name]
        bok, bbad, bmiss = compare(plan.checks["big"], big["values"])
        wok, wbad, wmiss = compare(plan.checks[wide.name], w64["values"])
        rec["ranges"] = {}
        for v in plan.variants:
            if v.big:
                rec["ranges"]["big"] = {"ok": not bbad and not bmiss}
            else:
                exact, wrong = V.exact_through(v, plan.known, results[v.name]["values"])
                rec["ranges"][v.name] = {"fits_to": V.fits_through(v, plan.known),
                                         "exact_to": exact, "first_wrong": wrong}
        rec["bfile_samples_checked"] = sum(1 for n, v in sample if big["values"].get(n) == v)
        rec["mismatches"] = [{"n": n, "expected": e, "got": g, "build": b}
                             for b, bad in (("big", bbad), (wide.name, wbad))
                             for n, e, g in bad][:10]
        entry_log.update({"big_ok": bok, "big_bad": bbad[:10], "w64_ok": wok,
                          "w64_bad": wbad[:10]})
        log["attempts"].append(entry_log)

        if bbad or wbad:
            rec["status"] = MISMATCH
            rec["note"] = (f"{len(bbad)} wrong with arbitrary precision, {len(wbad)} wrong "
                           f"at 64 bits, of {len(plan.checks['big'])} checked")
        elif bmiss or wmiss:
            rec["status"] = TIMEOUT if TIMEOUT in (big["status"], w64["status"]) else RUNTIME_ERROR
            rec["note"] = big["note"] or w64["note"]
        else:
            # Every term checked agrees. It validates if some of them were
            # unseen (the b-file sample), or if they are all there are (a
            # finite sequence with every term listed: keywords fini and full)
            # -- unless the code spells the terms out. A table, or a search
            # that falls back to one, passes either check (the model may know
            # the b-file too), so it stays partial and goes back once more.
            complete = (is_complete(entry) and
                        {n for n, _ in plan.known} <= {n for n, _ in header + sample})
            # a complete sequence may have only a handful of terms to spell out
            table = tabulated_terms(code, entry.terms, min_hits=2 if complete else 4)
            rec["lookup_table"] = bool(table)
            if table:
                rec["status"] = PARTIAL
                rec["note"] = f"lookup table: {len(table)} of the terms appear as literals"
            elif complete:
                rec["status"] = OK
                rec["note"] = "finite and complete: every term checked"
            elif sample:
                rec["status"], rec["note"] = OK, ""
            else:
                rec["status"] = PARTIAL
                rec["note"] = (f"no b-file terms beyond the listed ones ({bsource})" if rows
                               else f"no b-file sample ({bsource})")

        verified = [n for n, _ in plan.checks["big"] if n in big["values"]] if not bbad else []
        rec["max_n_verified"] = max(verified) if verified else None

        if rec["status"] == PARTIAL and rec["lookup_table"] and attempt < cfg.max_attempts:
            # kept in case the retry comes back worse
            best = (code, results, {k: rec[k] for k in BEST_FIELDS})
            feedback = (f"It is a lookup table: {len(table)} of the terms appear as "
                        "literals. Compute the terms from the definition instead; a "
                        "function that only reproduces known terms is of no use here.")
            continue
        if rec["status"] in (OK, PARTIAL):
            break

        feedback = "\n".join(x for x in (
            describe("With arbitrary-precision seq_t, against the OEIS terms",
                     bbad, bmiss, big["note"]),
            describe(f"With seq_t = {wide.ctype}, against the terms that fit in it "
                     "(an intermediate value overflowing?)", wbad, wmiss, w64["note"]),
        ) if x)

    if best and rec["status"] not in (OK, PARTIAL):
        last = rec["status"]
        code, results, kept = best
        rec.update(kept)
        rec["note"] += f" (kept: the retry came back {last})"
    # A validated function's helpers go to c/utils, shared with every other
    # sequence that defines the same one (see c_helpers.py); it is rechecked
    # against the same terms once rewritten to include them.
    if code and cfg.helpers and rec["status"] in (OK, PARTIAL):
        try:
            code, _moved, rec["helpers_new"] = cfg.helpers.extract(
                code, entry.anum, lambda c, d: same_results(c, d, results, cfg, plan))
        except Exception as exc:          # the function stands as validated, unshared
            rec["note"] = f"helper extraction failed: {type(exc).__name__}: {exc}"[:300]
    # the helpers it includes: the ones the model chose from the list in the
    # prompt, and the ones just moved out of it
    if code:
        rec["helpers"] = sorted(set(re.findall(r'#\s*include\s*"\.\./utils/(\w+)\.h"', code)))

    if code and rec["status"] in (OK, PARTIAL, MISMATCH, TIMEOUT,
                                  RUNTIME_ERROR, SKIPPED_HARD):
        rec["code_path"] = str(write_code(out, entry, code, rec, cfg))
    if cfg.save_logs:
        write_log(cfg.log_dir or Path(out) / "logs", entry, log)
    rec["seconds"] = round(time.time() - started - paused, 2)
    if paused:
        rec["paused_seconds"] = round(paused)
    return rec


HEADER_COMMENT = """\
/*
 * {anum}  {name}
 * https://oeis.org/{anum}
 *
 * Offset:    {offset}    (a({offset}) is the first term)
 * Keywords:  {keywords}
 * Formula:   {formula}
 * Range:     {range}
 * Helpers:   {helpers}
 *
 * Sequence data from the OEIS (https://oeis.org), licensed CC BY-SA 4.0.
 */
"""


def _header_field(text, first_indent, indent, width=78, limit=300, sep=" "):
    """One header value, comment-safe and wrapped under its label -- between
    words, or between list items when sep is ", "."""
    text = " ".join(text.replace("*/", "*_/").split())
    if len(text) > limit:
        text = text[:limit - 3].rstrip() + "..."
    lines, line, room = [], "", width - first_indent
    for word in text.split(sep):
        if line and len(line) + len(sep) + len(word) > room:
            lines.append(line + sep.rstrip())
            line, room = word, width - indent
        else:
            line = f"{line}{sep}{word}" if line else word
    lines.append(line)
    return ("\n *" + " " * (indent - 2)).join(lines)


def write_code(out, entry, code, rec, cfg):
    d = Path(out) / ("c" if rec["status"] in (OK, PARTIAL) else "failed") / anum_dir(entry.anum)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{entry.anum}.c"
    head = HEADER_COMMENT.format(
        anum=entry.anum,
        name=_header_field(entry.name or "(no name)", 12, 12),
        offset=entry.offset,
        keywords=_header_field(", ".join(entry.keywords) or "none", 14, 14),
        formula=_header_field(rec.get("formula") or "not stated", 14, 14),
        range=_header_field(V.range_text(entry, rec["ranges"]), 14, 14, sep=", "),
        helpers=_header_field(", ".join(rec["helpers"]) or "none", 14, 14))
    path.write_text(head + "\n" + code.strip() + "\n")
    return path


def write_log(log_dir, entry, log):
    d = Path(log_dir) / anum_dir(entry.anum)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{entry.anum}.json").write_text(json.dumps(log, indent=1))


# ── BATCH DRIVER ───────────────────────────────────────────────────────────

class ResultWriter:
    """Append-only results.jsonl. Append-only is what makes the run resumable:
    a sweep of 380k sequences will be interrupted -- by a walltime limit, a
    preempted node, or Ctrl-C -- and everything already validated has to
    survive that."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        # One os.write per record on an O_APPEND descriptor, so the shards of
        # a SLURM array can share one results.jsonl without interleaving lines.
        self.fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        self.counts = {}
        self.usage = {}
        self.usage_by_model = {}

    def add(self, rec):
        with self.lock:
            line = (json.dumps(rec) + "\n").encode()
            while line:
                line = line[os.write(self.fd, line):]
            self.counts[rec["status"]] = self.counts.get(rec["status"], 0) + 1
            add_usage(self.usage, rec.get("usage") or {})
            for m, u in (rec.get("usage_by_model") or {}).items():
                add_usage(self.usage_by_model.setdefault(m, {}), u)

    def close(self):
        os.close(self.fd)


def load_done(path, retry_failed, redo_status=(), redo_bfile_failed=False):
    """A-numbers already recorded; with --retry-failed only the successful ones
    count as done, and a sequence whose latest record has a --redo-status
    status does not count either."""
    last = {}
    if not Path(path).is_file():
        return set()
    with open(path) as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            st = rec.get("status")
            if redo_bfile_failed and rec.get("bfile_source") == "lfs fetch failed" \
                    and st != OK:
                st = "bfile_failed"
            last[rec["anum"]] = st
    return {a for a, st in last.items()
            if (not retry_failed or st in (OK, PARTIAL)) and st not in redo_status
            and st != "bfile_failed"}


def in_shard(anum, shard):
    if not shard:
        return True
    i, n = shard
    try:
        return int(anum[1:]) % n == i
    except ValueError:
        return True


def in_range(anum, lo, hi):
    try:
        k = int(anum[1:])
    except ValueError:
        return True
    return (lo is None or k >= lo) and (hi is None or k <= hi)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__.split("Examples")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Examples" + __doc__.split("Examples")[1])

    src = ap.add_argument_group("sequences (all of them, unless --anum or --list)")
    src.add_argument("--repo", type=Path, default=DEFAULT_REPO,
                     help="bare clone of oeisdata (default: data/oeisdata.git, as `make db` "
                          "clones it); never checked out")
    src.add_argument("--anum", action="append", metavar="Annnnnn",
                     help="one specific sequence (repeatable)")
    src.add_argument("--list", metavar="FILE", help="file of A-numbers, one per line")
    src.add_argument("--from-anum", metavar="Annnnnn",
                     help="skip sequences numbered below this one (e.g. A200000)")
    src.add_argument("--to-anum", metavar="Annnnnn",
                     help="skip sequences numbered above this one")
    src.add_argument("--limit", type=int, help="stop after this many sequences")
    src.add_argument("--shard", metavar="I/N",
                     help="process only shard I of N (for SLURM job arrays)")

    out = ap.add_argument_group("output")
    out.add_argument("-o", "--out", default="c_database", help="database directory")
    out.add_argument("--force", action="store_true", help="redo sequences already recorded")
    out.add_argument("--retry-failed", action="store_true",
                     help="resume, but retry everything that did not validate")
    out.add_argument("--redo-status", action="append", default=[], metavar="STATUS",
                     help="resume, but redo sequences whose latest record has this status "
                          "(repeatable), e.g. skipped_timeout")
    out.add_argument("--redo-bfile-failed", action="store_true",
                     help="resume, but redo sequences whose b-file could not be fetched "
                          "last time (so were checked without one)")
    out.add_argument("--no-helper-extraction", dest="extract_helpers", action="store_false",
                     help="leave helper functions in each sequence's file instead of "
                          "moving them to c/utils (and do not list c/utils in the prompt)")
    out.add_argument("--prompt-helpers", choices=("all", "core"), default="all",
                     help="which c/utils helpers the prompt lists: all of them (default), or "
                          "only the core that --core-min-uses validated sequences include")
    out.add_argument("--core-min-uses", type=int, default=3, metavar="K",
                     help="--prompt-helpers core: list helpers included by at least K "
                          "validated or partial sequences (default 3)")
    out.add_argument("--no-logs", dest="save_logs", action="store_false",
                     help="do not keep per-sequence prompt/response logs")
    out.add_argument("--log-dir", default=None,
                     help="where the per-sequence logs go (default: OUT/logs); e.g. node-local "
                          "disk, to be archived afterwards, when the output's filesystem is "
                          "short on inodes")
    out.add_argument("-q", "--quiet", action="store_true")

    llm = ap.add_argument_group("LLM")
    llm.add_argument("--backend", choices=sorted(BACKENDS), default="claude")
    llm.add_argument("--model", help="model name passed to the backend")
    llm.add_argument("--claude-path", default=DEFAULT_CLAUDE)
    llm.add_argument("--claude-arg", action="append", default=[], dest="claude_extra_args",
                     metavar="ARG", help="extra argument for the claude CLI (repeatable)")
    llm.add_argument("--llm-timeout", type=float, default=300.0)
    llm.add_argument("--max-tokens", type=int, default=4096,
                     help="backend=api and openai only; for a reasoning model this "
                          "includes its thinking, so give it room (e.g. 16384)")
    llm.add_argument("--openai-base-url",
                     default=os.environ.get("OPENAI_BASE_URL", "http://localhost:8000/v1"),
                     help="backend=openai: the server's /v1 URL (default: $OPENAI_BASE_URL, "
                          "else %(default)s)")
    llm.add_argument("--openai-wait", type=float, default=600.0, metavar="SECONDS",
                     help="backend=openai: how long to keep retrying an unreachable server "
                          "before a call fails")
    llm.add_argument("--reasoning-effort", choices=["low", "medium", "high"],
                     help="backend=openai: reasoning_effort sent with each request "
                          "(gpt-oss and other models that take it)")
    llm.add_argument("--temperature", type=float, help="backend=openai: sampling temperature")
    llm.add_argument("--max-attempts", type=int, default=3,
                     help="generation attempts per sequence, errors fed back between them")
    llm.add_argument("--escalate-model", metavar="MODEL",
                     help="model for the attempts after the first --escalate-after; a cheap "
                          "--model handles the easy sequences, this one the rest (it still "
                          "gets the failed answer and its errors as feedback)")
    llm.add_argument("--escalate-after", type=int, default=1, metavar="K",
                     help="attempts with --model before switching to --escalate-model (default 1)")
    llm.add_argument("--seq-timeout", type=float, default=600.0,
                     help="wall-clock budget per sequence; a sequence still failing "
                          "when it runs out is recorded skipped_timeout and the sweep "
                          "moves on. Checked between attempts, so an in-flight "
                          "attempt can overrun it by up to --llm-timeout (0 disables)")
    llm.add_argument("--limit-retry", type=float, default=600.0, metavar="SECONDS",
                     help="on hitting a usage limit, every worker pauses until the reset "
                          "time the message gives (plus a minute), or this long when it "
                          "gives none, then one call probes; 0 records llm_error instead "
                          "(default: %(default)s)")
    llm.add_argument("--prompt-terms", type=int, default=24,
                     help="listed terms to put in the prompt")

    bld = ap.add_argument_group("build and run")
    bld.add_argument("--cc", default=os.environ.get("CC", "gcc"))
    bld.add_argument("--cxx", default=os.environ.get("CXX", "g++"),
                     help="C++ compiler for the arbitrary-precision build (needs GMP's gmpxx)")
    bld.add_argument("--cflag", action="append", dest="cflags",
                     default=None, metavar="FLAG",
                     help="compiler flag (repeatable; default: -std=c11 -O2 -fwrapv -Wall)")
    bld.add_argument("--compile-timeout", type=float, default=30.0)
    bld.add_argument("--run-timeout", type=float, default=2.0,
                     help="seconds allowed per index")
    bld.add_argument("--batch-timeout", type=float, default=60.0,
                     help="wall-clock cap for one batch of indices")
    bld.add_argument("--mem-mb", type=int, default=2048, help="address-space cap")
    bld.add_argument("--tmpdir", default=None, help="scratch for builds")
    bld.add_argument("-j", "--jobs", type=int, default=1)

    bf = ap.add_argument_group("b-file validation")
    bf.add_argument("--bfile-samples", type=int, default=16,
                    help="uniformly sampled b-file indices to check")
    bf.add_argument("--bfile-max-n", type=int, default=10000,
                    help="largest index ever evaluated")
    bf.add_argument("--bfile-cache", default=None,
                    help="where fetched b-files are kept (default: OUT/bfiles); "
                         "shards of one sweep can share one")
    bf.add_argument("--bfile-db", default=None, metavar="SQLITE",
                    help="b-files prefetched by prefetch_bfiles.py, read before the "
                         "cache and the network")
    bf.add_argument("--full-check-max", type=int, default=1000, metavar="N",
                    help="a finite sequence with every term known (fini, full) and at most "
                         "N b-file terms beyond the listed ones is checked against all of "
                         "them rather than a sample (default 1000)")
    bf.add_argument("--seed", default="oeis", help="sampling seed")

    cfg = ap.parse_args(argv)

    if not (cfg.repo / "HEAD").is_file():
        ap.error(f"no oeisdata repository at {cfg.repo} (run `make db`, or pass --repo)")
    if cfg.cflags is None:
        cfg.cflags = ["-std=c11", "-O2", "-fwrapv", "-Wall"]
    if cfg.shard:
        try:
            i, n = (int(x) for x in cfg.shard.split("/"))
            cfg.shard = (i, n)
        except ValueError:
            ap.error("--shard wants I/N, e.g. 3/64")
    def anum_number(flag, value):
        if value is None:
            return None
        m = re.fullmatch(r"A?(\d+)", value.strip().upper())
        if not m:
            ap.error(f"{flag} wants an A-number, e.g. A200000")
        return int(m.group(1))
    cfg.from_anum = anum_number("--from-anum", cfg.from_anum)
    cfg.to_anum = anum_number("--to-anum", cfg.to_anum)
    if cfg.backend == "openai" and not cfg.model:
        ap.error("backend=openai needs --model (the server's model name)")
    if shutil.which(cfg.cc) is None:
        ap.error(f"compiler not found: {cfg.cc}")
    if cfg.backend == "claude" and shutil.which(cfg.claude_path) is None \
            and not Path(cfg.claude_path).is_file():
        ap.error(f"claude CLI not found: {cfg.claude_path} "
                 "(pass --claude-path, or set CLAUDE_CODE_EXECPATH)")

    outdir = Path(cfg.out)
    outdir.mkdir(parents=True, exist_ok=True)
    if cfg.tmpdir:
        Path(cfg.tmpdir).mkdir(parents=True, exist_ok=True)

    # preludes and drivers for every width, written once per run
    build_dir = tempfile.TemporaryDirectory(prefix="oeis_build_", dir=cfg.tmpdir)
    cfg.build_dir = build_dir.name
    # the arbitrary-precision runtime, beside the database that needs it
    (outdir / "c" / "runtime").mkdir(parents=True, exist_ok=True)
    shutil.copy2(V.RUNTIME_DIR / "oeis_big.hpp", outdir / "c" / "runtime" / "oeis_big.hpp")

    def header_ok(path):
        """A helper header compiles alone, as C (64-bit seq_t) and as C++ (big)."""
        for v in (V.fixed(64, False), V.BIG):
            pre, _drv = build_files(cfg, v, "uint64_t")
            cmd = ([cfg.cxx, "-std=gnu++17", "-I", str(V.RUNTIME_DIR), "-x", "c++"] if v.big
                   else [cfg.cc] + cfg.cflags + ["-x", "c"])
            cmd += ["-fsyntax-only", "-Werror=implicit-function-declaration",
                    "-include", str(pre), str(path)]
            if subprocess.run(cmd, capture_output=True, timeout=cfg.compile_timeout).returncode:
                return False
        return True

    cfg.helpers = (HelperLibrary(outdir / "c" / "utils", header_ok)
                   if cfg.extract_helpers else None)
    if cfg.helpers:
        # failed/ mirrors c/, so its files' ../utils includes resolve as well
        (outdir / "failed").mkdir(exist_ok=True)
        if not (outdir / "failed" / "utils").exists():
            (outdir / "failed" / "utils").symlink_to(Path("..") / "c" / "utils")

    cfg.prompt_helpers = (PromptHelpers(cfg.helpers, outdir / "results.jsonl",
                                        cfg.prompt_helpers, cfg.core_min_uses)
                          if cfg.helpers else None)

    store = oeisdata.BFileStore(cfg.repo, cfg.bfile_cache or (outdir / "bfiles"), db=cfg.bfile_db)
    cfg.gate = UsageGate(cfg.limit_retry)

    results_path = outdir / "results.jsonl"
    done = set() if cfg.force else load_done(results_path, cfg.retry_failed, set(cfg.redo_status),
                                              cfg.redo_bfile_failed)
    writer = ResultWriter(results_path)
    if done and not cfg.quiet:
        print(f"[resume] {len(done)} sequence(s) already recorded in {results_path}")

    def selected():
        n = 0
        for entry in iter_entries(cfg):
            if entry.anum in done or not in_shard(entry.anum, cfg.shard) \
                    or not in_range(entry.anum, cfg.from_anum, cfg.to_anum):
                continue
            yield entry
            n += 1
            if cfg.limit and n >= cfg.limit:
                return

    def work(entry):
        try:
            rec = process_sequence(entry, cfg, store, outdir)
        except Aborted:                               # unrecorded: redone on resume
            return None
        except Exception as exc:                      # one bad entry, not the run
            rec = {"anum": entry.anum, "status": LLM_ERROR,
                   "note": f"{type(exc).__name__}: {exc}",
                   "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S")}
        writer.add(rec)
        if not cfg.quiet:
            mark = {OK: "ok", PARTIAL: "ok?", SKIPPED_HARD: "skipped"}.get(
                rec["status"], rec["status"])
            extra = f" n<={rec['max_n_verified']}" if rec.get("max_n_verified") else ""
            print(f"{rec['anum']:>8}  {mark:<14} "
                  f"terms={rec.get('header_terms_checked', 0)} "
                  f"bfile={rec.get('bfile_samples_checked', 0)}{extra} "
                  f"attempts={rec.get('attempts', 0)} "
                  f"{rec.get('seconds', 0)}s  {rec.get('note', '')[:60]}",
                  flush=True)
        return rec

    started = time.time()
    try:
        if cfg.jobs > 1:
            # Submission is bounded rather than draining the generator up
            # front: the source is a 380k-entry stream and the point of
            # streaming it is not to hold it all in memory.
            with ThreadPoolExecutor(max_workers=cfg.jobs) as pool:
                try:
                    pending = set()
                    for entry in selected():
                        pending.add(pool.submit(work, entry))
                        if len(pending) >= cfg.jobs * 2:
                            _done, pending = _wait_any(pending)
                    for f in pending:
                        f.result()
                except KeyboardInterrupt:
                    # leaving the `with` waits for the workers; free any
                    # waiting out a usage limit, and start no more
                    cfg.gate.abort()
                    pool.shutdown(wait=False, cancel_futures=True)
                    raise
        else:
            for entry in selected():
                work(entry)
    except KeyboardInterrupt:
        print("\n[interrupted] progress is in results.jsonl; re-run to resume",
              file=sys.stderr)
    finally:
        writer.close()
        build_dir.cleanup()

    total = sum(writer.counts.values())
    print(f"\n{total} sequence(s) processed in {time.time() - started:.0f}s")
    for status, n in sorted(writer.counts.items(), key=lambda kv: -kv[1]):
        print(f"  {status:<14} {n:>7}  ({n / total:.1%})" if total else "")
    def tokens(label, u):
        print(f"{label}{u.get('input_tokens', 0):,} input, "
              f"{u.get('cache_creation_input_tokens', 0):,} cache write, "
              f"{u.get('cache_read_input_tokens', 0):,} cache read, "
              f"{u.get('output_tokens', 0):,} output "
              f"(of which {u.get('thinking_tokens', 0):,} thinking); "
              f"cost ${u.get('cost_usd', 0):.2f}")
    if writer.usage:
        tokens("tokens: ", writer.usage)
        if len(writer.usage_by_model) > 1:
            for m, u in sorted(writer.usage_by_model.items()):
                tokens(f"  {m}: ", u)
    print(f"database: {outdir}")
    return 0 if writer.counts.get(OK, 0) or not total else 1


def _wait_any(futures):
    from concurrent.futures import wait, FIRST_COMPLETED
    done, pending = wait(futures, return_when=FIRST_COMPLETED)
    for f in done:
        f.result()
    return done, pending


if __name__ == "__main__":
    sys.exit(main())
