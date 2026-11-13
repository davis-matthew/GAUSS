#!/usr/bin/env python3
"""
build_gauss_bench.py -- assemble an integer->integer benchmark suite for GAUSS
from the loop/recurrence benchmarks used by prior work (SV-COMP, ICRA/CHORA,
Duet CRA, code2inv).

Pipeline (each stage is a subcommand; `all` runs them in order):

  fetch      Sparse, shallow git clones of each source repository, at the commits
             pinned in sources.lock.json (next to this script; --unpinned fetches
             the latest commits and rewrites it).
  convert    Turns every verification task into one or more integer->integer
             kernels:  RET gauss_<id>(PARAM __gauss_n)
               * main() is renamed to the kernel; one kernel per (free input,
                 output variable) pair, written to <out>/bench/<id>/kernel.c
               * the free input is the first nondet value read in main, or the
                 iteration bound of nondeterministic loops (while(unknown())),
                 or a constant argument such as func(15) when there is no
                 nondeterminism; all other nondet values are fixed (--fixed)
               * assertions are removed (and kept in meta.json as ground-truth
                 relations); assumptions become __gauss_assume(), which marks
                 the input invalid at run time
  run        Compiles each kernel with a small driver and evaluates it on
             n = --lo..--hi in forked children, recording value / invalid
             (assumption) / ub (signed overflow etc., via UBSan) / timeout /
             crash. Shardable for cluster array jobs (--shard K/N).
             In original mode, also compiles each program (compile only).
  summarize  Deduplicates kernels across suites, classifies trivial sequences
             (constant, arithmetic progression, periodic) and writes
             manifest.jsonl, summary.csv, selected.txt and report.txt; for
             original mode, answer_key.jsonl and selected_original.txt.
  score      Grades a GAUSS results file (JSON Lines) in either mode.

Two evaluation modes (convert --modes, default both):
  kernel     bench/<id>/kernel.c -- one extracted integer->integer function per
             (input, output). Measures matching in isolation.
  original   orig/<id>/program.c -- the program as-is: comments stripped, plus only
             what is needed to compile it and (unless --no-orig-rewrites) to give it
             an integer input. Assertions and main() stay. Measures region
             extraction + matching end to end; the kernels' values are the answer key.

Only the Python 3.6+ standard library, git, and a C compiler (clang preferred,
for UBSan overflow detection and LLVM bitcode) are needed.
"""

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------
# Each entry is one *suite*. Several suites can share a repository; the
# repository is cloned once with the union of their paths.
SOURCES = [
    {
        "name": "svcomp",
        "url": "https://gitlab.com/sosy-lab/benchmarking/sv-benchmarks.git",
        "mirrors": ["https://github.com/sosy-lab/sv-benchmarks.git"],
        "paths": ["c/nla-digbench", "c/loop-acceleration", "c/loop-zilu",
                  "c/loop-invgen", "c/loop-lit", "c/loop-simple",
                  "c/loop-crafted", "c/recursive", "c/recursive-simple"],
        # machine-reduced variants of preprocessed programs (not hand-written loops)
        "exclude": [r"reducer\.c$", r"\.i\.p\+"],
        "used_by": "SV-COMP; DIG; code2inv; ICRA/CHORA evaluations",
    },
    {
        "name": "icra",
        "url": "https://github.com/jbreck/duet-jbreck.git",
        "paths": ["test/chora/benchmarks/icrasuite"],
        # *_unsafe files are copies of the safe ones with a wrong assertion.
        "exclude": [r"_unsafe\.c$", r"/rec-sv-benchmarks/"],
        "used_by": "ICRA (POPL'17), CRA revisited (PLDI'17), CHORA (PLDI'20)",
    },
    {
        "name": "chora",
        "url": "https://github.com/jbreck/duet-jbreck.git",
        "paths": ["test/chora/benchmarks/assert", "test/chora/benchmarks/chatterjee",
                  "test/chora/benchmarks/rba", "test/chora/benchmarks/nrec-assert",
                  "test/chora/benchmarks/nrec-new", "test/chora/benchmarks/nrec-rba",
                  "test/chora/benchmarks/other", "test/chora/benchmarks/case_studies",
                  "bench/tasks/C4B", "bench/tasks/HOLA"],
        "exclude": [r"_unsafe\.c$"],
        "used_by": "CHORA (PLDI'20)",
    },
    {
        "name": "duet-cra",
        "url": "https://github.com/zkincaid/duet.git",
        "paths": ["regression/cra"],
        "exclude": [],
        "used_by": "Duet / compositional recurrence analysis regression suite",
    },
    {
        "name": "code2inv",
        "url": "https://github.com/PL-ML/code2inv.git",
        "paths": ["benchmarks/C_instances/c", "benchmarks/nl-bench/c"],
        "exclude": [],
        "used_by": "code2inv (NeurIPS'18 / CAV'20) and later LLM invariant work",
    },
]

# Pinned commit of every source repository; `dir` is relative to --out.
LOCK_DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sources.lock.json")

FIXED_DEFAULT = 10          # value for nondet inputs that are not the free input
LO_DEFAULT, HI_DEFAULT = 0, 23   # GAUSS samples f(0)..f(23)
TIMEOUT_DEFAULT = 2         # seconds per evaluated input
MIN_VALID_DEFAULT = 12      # GAUSS's minimum overlap

# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def log(*a):
    print(*a, file=sys.stderr, flush=True)


def sh(cmd, cwd=None, check=True, timeout=None, env=None):
    p = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True, timeout=timeout, env=env)
    if check and p.returncode != 0:
        raise RuntimeError("command failed (%d): %s\n%s" % (p.returncode, " ".join(cmd), p.stderr[-2000:]))
    return p


def sha1(s):
    return hashlib.sha1(s.encode("utf-8", "replace")).hexdigest()


def read(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def sanitize(s):
    return re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_")


def repo_dir(out, url):
    return os.path.join(out, "sources", sanitize(re.sub(r"\.git$", "", url.split("://", 1)[-1])))

# ---------------------------------------------------------------------------
# Stage 1: fetch
# ---------------------------------------------------------------------------

def fetch(args):
    out = args.out
    lock = {}
    if os.path.exists(args.lock):
        with open(args.lock) as f:
            lock = json.load(f)
    pins = {} if args.unpinned else lock
    repos = {}
    for s in SOURCES:
        if args.only and s["name"] not in args.only:
            continue
        r = repos.setdefault(s["url"], {"mirrors": s.get("mirrors", []), "paths": set()})
        r["paths"].update(s["paths"])
    result = {}
    for url, r in repos.items():
        d = repo_dir(out, url)
        pin = pins.get(url, {}).get("commit")
        if os.path.isdir(os.path.join(d, ".git")) and not args.refetch:
            log("[fetch] reuse", d)
        else:
            if os.path.isdir(d):
                shutil.rmtree(d)
            ok = False
            for u in [url] + r["mirrors"]:
                try:
                    clone_sparse(u, d, sorted(r["paths"]), pin)
                    ok = True
                    if u != url:
                        log("[fetch] used mirror", u)
                    break
                except Exception as e:  # noqa: BLE001
                    log("[fetch] %s failed: %s" % (u, str(e).splitlines()[0]))
                    shutil.rmtree(d, ignore_errors=True)
            if not ok:
                log("[fetch] ERROR could not fetch", url)
                continue
        commit = sh(["git", "-C", d, "rev-parse", "HEAD"]).stdout.strip()
        result[url] = {"commit": commit, "dir": os.path.relpath(d, out)}
        log("[fetch] %s @ %s" % (url, commit[:12]))
        if pin and commit != pin:
            log("[fetch] WARNING %s is at %s, not the pinned %s" % (url, commit[:12], pin[:12]))
    lock.update(result)   # --only fetches a subset: keep the other suites' pins
    write(args.lock, json.dumps(lock, indent=2) + "\n")
    log("[fetch] commits recorded in", args.lock)


def clone_sparse(url, d, paths, pin=None):
    env = dict(os.environ, GIT_LFS_SKIP_SMUDGE="1", GIT_TERMINAL_PROMPT="0")
    try:
        sh(["git", "clone", "--depth", "1", "--filter=blob:none", "--no-checkout", url, d], env=env, timeout=1800)
        sh(["git", "-C", d, "sparse-checkout", "init", "--cone"], env=env)
        sh(["git", "-C", d, "sparse-checkout", "set"] + paths, env=env)
        if pin:
            sh(["git", "-C", d, "fetch", "--depth", "1", "origin", pin], env=env, timeout=1800)
            sh(["git", "-C", d, "checkout", pin], env=env, timeout=1800)
        else:
            sh(["git", "-C", d, "checkout"], env=env, timeout=1800)
    except RuntimeError:
        # Old git (no sparse-checkout / partial clone): plain shallow clone.
        shutil.rmtree(d, ignore_errors=True)
        sh(["git", "clone", "--depth", "1", url, d], env=env, timeout=3600)
        if pin:
            sh(["git", "-C", d, "fetch", "--depth", "1", "origin", pin], env=env, timeout=1800)
            sh(["git", "-C", d, "checkout", pin], env=env, timeout=1800)

# ---------------------------------------------------------------------------
# C text helpers
# ---------------------------------------------------------------------------

def strip_comments(src):
    """Remove // and /* */ comments, respecting string and char literals."""
    out, i, n = [], 0, len(src)
    while i < n:
        c = src[i]
        if c == '"' or c == "'":
            q, j = c, i + 1
            while j < n and src[j] != q:
                j += 2 if src[j] == "\\" else 1
            out.append(src[i:j + 1]); i = j + 1
        elif src.startswith("//", i):
            j = src.find("\n", i)
            i = n if j < 0 else j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            seg = src[i:(n if j < 0 else j + 2)]
            out.append("\n" * seg.count("\n")); i = n if j < 0 else j + 2
        else:
            out.append(c); i += 1
    return "".join(out)


def match_close(s, i, open_ch, close_ch):
    """s[i] == open_ch; return index of the matching close_ch (or -1)."""
    depth = 0
    for j in range(i, len(s)):
        if s[j] == open_ch:
            depth += 1
        elif s[j] == close_ch:
            depth -= 1
            if depth == 0:
                return j
    return -1


C_KEYWORDS_BEFORE_CALL = {"return", "else", "do", "case", "goto"}


def is_call_site(s, start):
    """Is the identifier at s[start] used as a call (not a definition/declaration)?"""
    j = start - 1
    while j >= 0 and s[j] in " \t\r\n":
        j -= 1
    if j < 0:
        return True
    if s[j] == "*":                      # `void *f(` declaration / pointer decl
        k = j - 1
        while k >= 0 and s[k] in " \t":
            k -= 1
        return not (k >= 0 and (s[k].isalnum() or s[k] == "_"))
    if s[j].isalnum() or s[j] == "_":
        k = j
        while k >= 0 and (s[k].isalnum() or s[k] == "_"):
            k -= 1
        return s[k + 1:j + 1] in C_KEYWORDS_BEFORE_CALL
    return True


def find_calls(s, names):
    """Yield (name, start, end_exclusive) of call sites name(...)."""
    pat = re.compile(r"\b(%s)\s*\(" % "|".join(re.escape(x) for x in names))
    pos = 0
    while True:
        m = pat.search(s, pos)
        if not m:
            return
        lp = m.end() - 1
        rp = match_close(s, lp, "(", ")")
        if rp < 0:
            return
        if is_call_site(s, m.start()):
            yield m.group(1), m.start(), rp + 1
            pos = rp + 1
        else:
            pos = m.end()


ASSERT_NAMES = ["__VERIFIER_assert", "assert", "sassert", "assertion", "__VERIFIER_print_hull",
                "__VERIFIER_error", "reach_error", "__assert_fail", "static_assert"]
ASSUME_NAMES = ["__VERIFIER_assume", "__VERIFIER_assum", "assume_abort_if_not", "assume"]
NONDET_RE = re.compile(r"\b(__VERIFIER_nondet_?[A-Za-z_]*|nondet[A-Za-z0-9_]*|unknown[0-9]*|rand)\s*\(\s*(void)?\s*\)")


def rewrite_checks(text, header=False):
    """Remove assertion calls (returned separately) and rename assumptions."""
    removed = []
    calls = list(find_calls(text, ASSERT_NAMES))
    for name, a, b in reversed(calls):
        if name not in ("__VERIFIER_error", "reach_error", "__assert_fail", "__VERIFIER_print_hull"):
            removed.append(re.sub(r"\s+", " ", text[a:b]))
        text = text[:a] + "((void)0)" + text[b:]
    # SV-COMP error paths are `{reach_error(); abort();}`: drop the abort that belongs to them
    text = re.sub(r"\(\(void\)0\)\s*;\s*abort\s*\(\s*\)\s*;", "((void)0);", text)
    calls = list(find_calls(text, ASSUME_NAMES))
    for name, a, b in reversed(calls):
        lp = text.index("(", a)
        if header:   # guards inside helper headers (e.g. tick.h) are dropped
            text = text[:a] + "((void)0)" + text[b:]
        else:
            text = text[:a] + "__gauss_assume" + text[lp:]
    return text, list(reversed(removed))


INT_WORDS = {"int", "long", "short", "unsigned", "signed"}
SKIP_TYPE_WORDS = {"char", "_Bool", "bool", "float", "double", "void", "struct", "union", "enum"}
QUAL_WORDS = {"const", "volatile", "register", "static", "auto"}


def top_level_statements(body, spans=False):
    """Split a function body (without outer braces) into depth-0 statements.
    With spans=True, return (text, index_of_terminating_semicolon) pairs."""
    stmts, depth, par, start = [], 0, 0, 0
    for i, c in enumerate(body):
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0 and par == 0:
                start = i + 1
        elif c == "(":
            par += 1
        elif c == ")":
            par -= 1
        elif c == ";" and depth == 0 and par == 0:
            t = body[start:i].strip()
            stmts.append((t, i) if spans else t); start = i + 1
    return stmts


ASSIGN_OPS = r"(?:=(?!=)|\+=|-=|\*=|/=|%=|<<=|>>=|&=|\|=|\^=|\+\+|--)"


def is_assigned(var, text):
    v = re.escape(var)
    return bool(re.search(r"\b%s\s*%s" % (v, ASSIGN_OPS), text) or
                re.search(r"(\+\+|--)\s*\b%s\b" % v, text) or re.search(r"&\s*\b%s\b" % v, text))


def decl_initializers(stmt):
    """Map declarator name -> initializer text (or None) for an integer declaration statement."""
    res = {}
    m = re.match(r"^((?:\s*\b(?:%s)\b)+)\s+(.*)$" % "|".join(sorted(INT_WORDS | QUAL_WORDS)), stmt, re.S)
    if not m:
        return res
    depth, cur = 0, ""
    for c in m.group(2) + ",":
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        if c == "," and depth == 0:
            parts = cur.split("=", 1)
            name = parts[0].strip()
            if re.fullmatch(r"[A-Za-z_]\w*", name):
                res[name] = parts[1].strip() if len(parts) > 1 else None
            cur = ""
        else:
            cur += c
    return res


def parse_int_decls(stmt):
    """'unsigned int a, b = 3, c;' -> [('unsigned int','a'), ...] (integer scalars only)."""
    m = re.match(r"^((?:\s*\b(?:%s)\b)+)\s+(.*)$" % "|".join(sorted(INT_WORDS | QUAL_WORDS | SKIP_TYPE_WORDS)), stmt, re.S)
    if not m:
        return []
    words = m.group(1).split()
    if not (set(words) & INT_WORDS) or set(words) & SKIP_TYPE_WORDS:
        return []
    typ = " ".join(w for w in words if w not in QUAL_WORDS)
    if typ in ("unsigned", "signed"):
        typ += " int"
    res, depth, cur = [], 0, ""
    for c in m.group(2) + ",":
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        if c == "," and depth == 0:
            decl = cur.split("=", 1)[0].strip()
            if re.fullmatch(r"[A-Za-z_]\w*", decl):
                res.append((typ, decl))
            cur = ""
        else:
            cur += c
    return res


def enclosing_paren_keyword(s, pos):
    """Keyword (while/if/for) owning the innermost unclosed '(' before pos, else None."""
    depth = 0
    for j in range(pos - 1, -1, -1):
        c = s[j]
        if c == ")":
            depth += 1
        elif c == "(":
            if depth == 0:
                k = j - 1
                while k >= 0 and s[k] in " \t\r\n":
                    k -= 1
                e = k
                while k >= 0 and (s[k].isalnum() or s[k] == "_"):
                    k -= 1
                word = s[k + 1:e + 1]
                if word in ("while", "if", "for", "switch"):
                    return word
                return enclosing_paren_keyword(s, j) if word == "" else None
            depth -= 1
        elif c in ";{}" and depth == 0:
            return None
    return None


def nondet_type(name):
    n = name.lower()
    if "double" in n or "float" in n or "pointer" in n or n.endswith("char") or "uchar" in n:
        return None
    if "ulonglong" in n or "u64" in n:
        return "unsigned long long"
    if "longlong" in n:
        return "long long"
    if "ulong" in n:
        return "unsigned long"
    if n.endswith("long"):
        return "long"
    if "ushort" in n:
        return "unsigned short"
    if "short" in n:
        return "short"
    if "uint" in n or "unsigned" in n:
        return "unsigned int"
    return "int"


def has_recursion(text):
    for m in re.finditer(r"\b([A-Za-z_]\w*)\s*\([^;{}()]*(?:\([^()]*\)[^;{}()]*)*\)\s*\{", text):
        name = m.group(1)
        if name in ("if", "while", "for", "switch", "main"):
            continue
        end = match_close(text, m.end() - 1, "{", "}")
        if end > 0 and re.search(r"\b%s\s*\(" % re.escape(name), text[m.end():end]):
            return True
    return False

# ---------------------------------------------------------------------------
# Stage 2: convert
# ---------------------------------------------------------------------------

FUNC_DEF_RE = re.compile(
    r"(?m)^[ \t]*((?:(?:static|inline|extern)\s+)*(?:(?:unsigned|signed)\s+)?"
    r"(?:long\s+long|long|short|int|void|char|_Bool|unsigned|signed)(?:\s+int)?[\s\*]*?)\s*"
    r"\b([A-Za-z_]\w*)\s*\(([^;{}()]*)\)\s*\{")


def add_prototypes(text):
    """Benchmarks often call functions before defining them (accepted by their
    original front ends, rejected by modern C compilers): add prototypes before
    the first function definition."""
    defs = [m for m in FUNC_DEF_RE.finditer(text)
            if m.group(2) not in ("main", "if", "while", "for", "switch", "return")]
    protos = []
    for m in defs:
        # only functions that are used before their definition need a prototype
        if not re.search(r"\b%s\s*\(" % re.escape(m.group(2)), text[:m.start()]):
            continue
        params = m.group(3).strip()
        if "struct" in params or not re.fullmatch(r"[\w\s\*,\[\]]*", params):
            continue
        if params and params != "void" and any(len(re.findall(r"\w+|\*", p)) < 2 for p in params.split(",")):
            continue   # K&R-style `f(a, b)`: no types to put in a prototype
        protos.append("%s %s(%s);" % (re.sub(r"\s+", " ", m.group(1).strip()), m.group(2), params or "void"))
    if not protos:
        return text
    first = min(m.start() for m in FUNC_DEF_RE.finditer(text))
    return text[:first] + "\n".join(protos) + "\n" + text[first:]


MAIN_RE = re.compile(r"(^|[;}\n])\s*((?:int|void|signed\s+int)?\s*\bmain\s*\(([^)]*)\)\s*)\{")


def program_id(src_name, rel):
    pid = sanitize("%s__%s" % (src_name, re.sub(r"\.c$", "", rel)))
    return pid if len(pid) <= 140 else pid[:110] + "_" + sha1(pid)[:10]


def make_original(job):
    """Original mode: the program as-is (comments stripped), with only the changes
    needed to compile it and, with --orig-rewrites, to give it an integer input:
      * prototypes for functions used before their definition
      * nondeterministic loops   while (unknown())  ->  while (c++ < iters),
        with  iters = __VERIFIER_nondet_int()
      * uninitialized input locals (code2inv)  ->  initialized from __VERIFIER_nondet_int()
    Assertions, assumptions, error paths and main() itself are left untouched."""
    (src_name, c_path, rel, repo_url, commit, out, fixed, all_value_sites, rewrites) = job
    pid = program_id(src_name, rel)
    try:
        original = read(c_path)
    except OSError as e:
        return {"program_id": pid, "error": str(e)}
    stripped = strip_comments(original)
    text = add_prototypes(stripped)
    mods = ["comments removed"] + (["prototypes added"] if text != stripped else [])
    m = MAIN_RE.search(text)
    if m is None:
        return {"program_id": pid, "error": "no main()"}
    params = m.group(3).strip()
    if params not in ("", "void") and not re.search(r"\bchar\b", params):
        # ICRA/CHORA write main(int N) or main(int a, int b, ...), which C rejects;
        # keep the function and its parameters (the inputs) under another name.
        mw = re.search(r"\bmain\b", m.group(2))
        a = m.start(2) + mw.start()
        text = text[:a] + "gauss_main" + text[a + 4:]
        mods.append("main(%s) renamed to gauss_main (non-standard main parameters)" % params)
        m = re.compile(r"\bgauss_main\s*\(([^)]*)\)\s*\{").search(text, a)
    if rewrites:
        lb = m.end() - 1
        rb = match_close(text, lb, "{", "}")
        if rb > 0:
            body = text[lb + 1:rb]
            edits = []
            ctrl = [nm for nm in NONDET_RE.finditer(body) if enclosing_paren_keyword(body, nm.start())]
            for k, nm in enumerate(ctrl):
                edits.append((nm.start(), nm.end(), "(__gauss_c%d++ < __gauss_iters)" % k))
            if ctrl:
                mods.append("nondeterministic loops bounded by an integer input (__gauss_iters)")
            uninit = []
            for st, semi in top_level_statements(body, spans=True):
                decls = parse_int_decls(st)
                if not decls:
                    continue
                inits = decl_initializers(st)
                rest = body[:semi - len(st)] + body[semi:]
                for _, name in decls:
                    if inits.get(name) is None and not is_assigned(name, rest) and \
                            re.search(r"\b%s\b" % re.escape(name), rest):
                        edits.append((semi + 1, semi + 1, " %s = __VERIFIER_nondet_int();" % name))
                        uninit.append(name)
            if uninit:
                mods.append("uninitialized inputs read from __VERIFIER_nondet_int(): " + ", ".join(uninit))
            for a, b, r in sorted(edits, key=lambda e: (e[0], e[1]), reverse=True):
                body = body[:a] + r + body[b:]
            prefix = ""
            if ctrl:
                prefix = " int __gauss_iters = __VERIFIER_nondet_int();" + "".join(
                    " int __gauss_c%d = 0;" % k for k in range(len(ctrl)))
            if edits:
                text = text[:lb + 1] + prefix + body + text[rb:]
                text = "extern int __VERIFIER_nondet_int(void);\n" + text
    odir = os.path.join(out, "orig", pid)
    banner = ("/* GAUSS original-mode program %s\n   source: %s  %s\n   repo:   %s @ %s\n"
              "   changes: %s\n*/\n") % (pid, src_name, rel, repo_url, commit[:12], "; ".join(mods))
    write(os.path.join(odir, "program.c"), banner + text.strip() + "\n")
    headers = local_headers(c_path, original)
    for h in headers:   # headers are copied unmodified
        write(os.path.join(odir, os.path.relpath(h, os.path.dirname(c_path))), read(h))
    meta = {"program_id": pid, "source": src_name, "path": rel, "repo": repo_url, "commit": commit,
            "modifications": mods, "program_norm_sha1": sha1(re.sub(r"\s+", "", text)),
            "headers": sorted(os.path.relpath(h, os.path.dirname(c_path)) for h in headers)}
    write(os.path.join(odir, "meta.json"), json.dumps(meta, indent=2))
    return meta


def local_headers(c_path, text, seen=None):
    seen = set() if seen is None else seen
    d = os.path.dirname(c_path)
    for inc in re.findall(r'#\s*include\s*"([^"]+)"', text):
        p = os.path.normpath(os.path.join(d, inc))
        if p in seen or not os.path.exists(p):
            continue
        seen.add(p)
        local_headers(p, read(p), seen)
    return seen


# ---------------------------------------------------------------------------
# Kernel mode: no global data
# ---------------------------------------------------------------------------
# A kernel must not read or write global data: every file-scope variable becomes
# a local of gauss_k, and every function defined in the kernel takes pointers to
# them as extra leading parameters. Two kinds of macro keep the code unchanged
# otherwise:
#   #define G (*__gl_G)                               a use of G in any function
#   #define f(...) (f)(__gl_G, ..., __VA_ARGS__)      a call passes the pointers on
# Definitions and prototypes are written `int (f)(int (*__gl_G), int n)`, which
# the call macro doesn't expand. In gauss_k the value macros are #undef'd, so
# the output and the rest of main's body name the locals directly; they sit in
# an outer block, so a local of main that shadowed a global still does.
# Local headers are inlined first, since they declare globals too (tick.h's __cost).

INCOMPLETE_ARRAY_SIZE = 1024   # `int memory[];` is a 1-element tentative definition
GLOBAL_SPEC_RE = re.compile(r"^((?:(?:static|const|volatile|register|unsigned|signed|int|long|short|char|"
                            r"_Bool|bool|float|double|size_t)\b\s*)+)(.*)$", re.S)
DECLARATOR_RE = re.compile(r"^\s*(\**)\s*([A-Za-z_]\w*)\s*((?:\[[^\]]*\]\s*)*)(?:=\s*(.*))?$", re.S)


def inline_local_headers(text, c_dir, seen=None):
    seen = set() if seen is None else seen

    def repl(m):
        p = os.path.normpath(os.path.join(c_dir, m.group(1)))
        if not os.path.exists(p):
            return m.group(0)
        if p in seen:
            return ""
        seen.add(p)
        h, _ = rewrite_checks(strip_comments(read(p)), header=True)
        return "\n" + inline_local_headers(h, os.path.dirname(p), seen) + "\n"
    return re.sub(r'^[ \t]*#\s*include\s*"([^"]+)"[^\n]*$', repl, text, flags=re.M)


def toplevel_items(text):
    """Depth-0 items of a C file: ("pp", s, e), ("decl", s, e) ending in ';', ("func", s, e, lbrace)."""
    items, i, n = [], 0, len(text)
    while i < n:
        while i < n and text[i] in " \t\r\n":
            i += 1
        if i >= n:
            break
        if text[i] == "#":
            k = i
            while True:
                k = text.find("\n", k)
                if k < 0:
                    k = n
                    break
                if text[k - 1] == "\\":
                    k += 1
                    continue
                break
            items.append(("pp", i, k))
            i = k
            continue
        s, par = i, 0
        while i < n:
            c = text[i]
            if c in "\"'":
                j = i + 1
                while j < n and text[j] != c:
                    j += 2 if text[j] == "\\" else 1
                i = j
            elif c == "(":
                par += 1
            elif c == ")":
                par -= 1
            elif c == "{" and par == 0:
                e = match_close(text, i, "{", "}")
                if e < 0:
                    return None
                if text[s:i].rstrip().endswith(")"):
                    items.append(("func", s, e + 1, i))
                    i = e + 1
                    break
                i = e          # struct body or initializer: keep going to the ';'
            elif c == ";" and par == 0:
                items.append(("decl", s, i + 1))
                i += 1
                break
            i += 1
        else:
            return None
    return items


def split_header(text, s, e):
    """For `type name(params)` in text[s:e]: (name_start, name_end, lparen, rparen), else None."""
    h = text[s:e].rstrip()
    if not h.endswith(")"):
        return None
    rp = s + len(h) - 1
    depth, lp = 0, None
    for j in range(rp, s - 1, -1):
        if text[j] == ")":
            depth += 1
        elif text[j] == "(":
            depth -= 1
            if depth == 0:
                lp = j
                break
    if lp is None:
        return None
    m = re.search(r"([A-Za-z_]\w*)\s*$", text[s:lp])
    if not m:
        return None
    return s + m.start(1), s + m.end(1), lp, rp


def split_top_commas(s):
    parts, depth, cur = [], 0, ""
    for c in s:
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        if c == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += c
    parts.append(cur)
    return parts


SHADOW_DECL_RE = r"\b(?:int|long|short|unsigned|signed|char|_Bool|bool|size_t)\b[^;(){}]*?(?<![.>])\b%s\b"


def unshadow(params, body, names):
    """A function whose parameter or top-level local has a global's name can't see that
    global, so the name is renamed to <name>__l there before the global's macro applies.
    Returns (params, body), or None when a local shadows only part of the function."""
    for g in names:
        word = re.compile(r"(?<![.>\w])%s\b" % re.escape(g))
        if word.search(params):
            params, body = word.sub(g + "__l", params), word.sub(g + "__l", body)
            continue
        m = re.search(SHADOW_DECL_RE % re.escape(g), body)
        if not m:
            continue
        decl = word.search(body, m.start())
        before = body[:decl.start()]
        if word.search(before) or before.count("{") - before.count("}") != 1:
            return None
        body = word.sub(g + "__l", body)
    return params, body


def localize_globals(text, entry="gauss_k"):
    """Move file-scope variables into `entry` (see above). Returns (text, info);
    info["status"] is "none", "localized" or "kept: <reason>"."""
    items = toplevel_items(text)
    if items is None:
        return text, {"status": "kept: unparsable"}
    funcs, globs, removals, protos = {}, [], [], []
    for it in items:
        kind, s, e = it[:3]
        if kind == "func":
            hs = split_header(text, s, it[3])
            if hs:
                funcs.setdefault(text[hs[0]:hs[1]], []).append((it, hs))
            continue
        if kind != "decl":
            continue
        stmt = text[s:e - 1].strip()
        if re.match(r"(typedef|extern)\b", stmt) or not stmt:
            continue
        head = stmt.split("=", 1)[0]
        if "(" in head:      # prototype (or a macro invocation such as DECLARE_POW(2))
            hs = split_header(text, s, s + len(text[s:e - 1].rstrip()))
            if hs:
                protos.append((it, hs))
            continue
        m = GLOBAL_SPEC_RE.match(stmt)
        if not m or re.match(r"(struct|union|enum)\b", stmt):
            return text, {"status": "kept: unsupported global declaration `%s`" % stmt[:60]}
        spec = " ".join(w for w in m.group(1).split() if w != "static")
        for d in split_top_commas(m.group(2)):
            dm = DECLARATOR_RE.match(d)
            if not dm:
                return text, {"status": "kept: unsupported declarator `%s`" % d.strip()[:60]}
            stars, name, dims, init = dm.group(1), dm.group(2), re.sub(r"\s+", "", dm.group(3)), dm.group(4)
            incomplete = "[]" in dims and init is None
            if incomplete:
                dims = dims.replace("[]", "[%d]" % INCOMPLETE_ARRAY_SIZE, 1)
            globs.append({"name": name, "spec": spec, "stars": stars, "dims": dims,
                          "init": init.strip() if init else ("{0}" if dims else "0"), "incomplete": incomplete})
        removals.append((s, e))
    if not globs:
        return text, {"status": "none"}
    if entry not in funcs:
        return text, {"status": "kept: no %s" % entry}
    names = [g["name"] for g in globs]
    if len(set(names)) != len(names):
        return text, {"status": "kept: global declared twice"}
    clash = set(names) & set(funcs)
    if clash:
        return text, {"status": "kept: global and function share a name (%s)" % ", ".join(sorted(clash))}

    ptr_decl = {g["name"]: "%s %s(*__gl_%s)%s" % (g["spec"], g["stars"], g["name"], g["dims"]) for g in globs}
    gl_params = ", ".join(ptr_decl[n] for n in names)
    gl_args = ", ".join("__gl_" + n for n in names)
    value_macros = "".join("#define %s (*__gl_%s)\n" % (n, n) for n in names)
    undefs = "".join("#undef %s\n" % n for n in names)
    helpers = [f for f in funcs if f != entry]
    # `, ##__VA_ARGS__` (for f()) stops the arguments being macro-expanded first, which a
    # nested call f(a, f(b)) needs, so it's used only for functions without parameters
    def no_params(f):
        it, (ns, ne, lp, rp) = funcs[f][-1]
        return text[lp + 1:rp].strip() in ("", "void")
    call_macros = "".join("#define %s(...) (%s)(%s, %s__VA_ARGS__)\n" % (f, f, gl_args, "##" if no_params(f) else "")
                          for f in helpers)

    edits = []   # (pos, end, replacement[, rank]); at one position a lower rank comes first
    for s, e in removals:
        edits.append((s, e, ""))
    for f in helpers:
        for it, (ns, ne, lp, rp) in funcs[f] + [p for p in protos if text[p[1][0]:p[1][1]] == f]:
            params = text[lp + 1:rp].strip()
            if it[0] == "func":
                lb, e = it[3], it[2]
                u = unshadow(params, text[lb:e], names)
                if u is None:
                    return text, {"status": "kept: a local in %s() shadows a global in part of it" % f}
                params, body = u
                edits.append((lb, e, body))
            else:
                params = unshadow(params, "", names)[0]
            new = gl_params if params in ("", "void") else gl_params + ", " + params
            edits.append((ns, rp + 1, "(%s)(%s)" % (f, new)))
    (eit, _), = funcs[entry][-1:]
    _, es, ee, elb = eit
    storage = "".join(" %s %s%s%s = %s;" % (g["spec"], g["stars"], g["name"], g["dims"], g["init"]) for g in globs)
    pointers = "".join(" %s = &%s;" % (ptr_decl[n], n) for n in names)
    edits.append((elb + 1, elb + 1, storage + pointers + " {"))
    edits.append((ee - 1, ee - 1, "}"))
    edits.append((es, es, undefs, 1))
    edits.append((ee, ee, "\n" + value_macros))
    # the macros go before the first function or prototype, after any #includes there
    first = min([it[1] for it in items if it[0] == "func"] + [p[0][1] for p in protos])
    edits.append((first, first, "/* global data moved into %s */\n%s%s" % (entry, value_macros, call_macros), 0))
    out = text
    for ed in sorted(edits, key=lambda x: (x[0], x[1], x[3] if len(x) > 3 else 0), reverse=True):
        a, b, r = ed[:3]
        out = out[:a] + r + out[b:]
    # nothing after the kernel (the driver's __gauss_entry(long long n, ...)) may see the macros
    out = out.rstrip() + "\n" + undefs + "".join("#undef %s\n" % f for f in helpers)
    return out, {"status": "localized", "globals": names,
                 "incomplete_arrays": [g["name"] for g in globs if g["incomplete"]]}


def syntax_ok(text, cwd):
    cc = shutil.which("clang") or shutil.which("gcc")
    if not cc:
        return True, ""
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "kernel.c")
        shim = os.path.join(d, "shim.h")
        write(src, text)
        write(shim, "void __gauss_assume(int cond);\nlong long __gauss_ipow(long long b, long long e);\n")
        p = subprocess.run([cc, "-std=gnu11", "-fsyntax-only", "-w", "-Wno-error=implicit-function-declaration", "-Wno-error=parentheses",
                            "-Wno-error=implicit-int", "-Wno-error=int-conversion", "-include", shim, "-I", cwd, src],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    return p.returncode == 0, p.stderr[-600:]


def convert_one(job):
    """Convert one C file into kernels. Returns list of meta dicts and list of skip records."""
    (src_name, c_path, rel, repo_url, commit, out, fixed, all_value_sites, orig_rewrites) = job
    metas, skips = [], []

    def skip(reason):
        skips.append({"source": src_name, "path": rel, "reason": reason})
        return metas, skips

    try:
        original = read(c_path)
    except OSError as e:
        return skip("unreadable: %s" % e)
    text = strip_comments(original)
    if re.search(r"\b(pthread_|__VERIFIER_atomic|malloc\s*\(|calloc\s*\()", text):
        return skip("uses threads or heap allocation")
    text, removed = rewrite_checks(text)
    text = add_prototypes(text)
    m = MAIN_RE.search(text)
    if not m:
        return skip("no main()")
    params = m.group(3).strip()
    hdr_start = m.start(2)
    lb = m.end() - 1
    rb = match_close(text, lb, "{", "}")
    if rb < 0:
        return skip("unbalanced braces in main")
    body = text[lb + 1:rb]
    if params not in ("", "void") and re.search(r"\b(argc|argv)\b", body):
        return skip("main reads argc/argv")
    if re.search(r"\b(float|double)\b", body):
        return skip("floating-point code in main")

    # --- nondeterminism sites in main ------------------------------------
    value_sites, control_sites = [], []
    for nm in NONDET_RE.finditer(body):
        kw = enclosing_paren_keyword(body, nm.start())
        depth = body[:nm.start()].count("{") - body[:nm.start()].count("}")
        site = {"start": nm.start(), "end": nm.end(), "name": nm.group(1), "depth": depth}
        (control_sites if kw else value_sites).append(site)

    funcs = set(re.findall(r"\b([A-Za-z_]\w*)\s*\([^;{}()]*\)\s*\{", text)) - {"main", "if", "while", "for", "switch"}
    INT_T = r"((?:unsigned\s+|signed\s+)?(?:long\s+long|long|short|int|unsigned)(?:\s+int)?)"

    # main(int n, ...) parameters: inputs (ICRA/CHORA convention)
    main_params = []
    if params not in ("", "void"):
        for p_ in params.split(","):
            pm = re.match(r"^\s*%s\s+([A-Za-z_]\w*)\s*$" % INT_T, p_)
            if pm and re.search(r"\b%s\b" % re.escape(pm.group(2)), body):
                main_params.append((re.sub(r"\s+", " ", pm.group(1)), pm.group(2)))

    # uninitialized locals that are read but never assigned: inputs (code2inv convention);
    # constant-initialized locals passed to a defined function: candidate inputs (SV-COMP recursive)
    uninit_inputs, lit_locals = [], []
    for st, semi in top_level_statements(body, spans=True):
        decls = parse_int_decls(st)
        if not decls:
            continue
        inits = decl_initializers(st)
        for typ, name in decls:
            init = inits.get(name)
            rest = body[:semi - len(st)] + body[semi:]
            if init is None:
                if not is_assigned(name, rest) and re.search(r"\b%s\b" % re.escape(name), rest):
                    uninit_inputs.append({"name": name, "type": typ, "pos": semi + 1})
            elif re.fullmatch(r"-?\d+", init) and not is_assigned(name, rest):
                if any(re.search(r"\b%s\s*\([^;]*\b%s\b" % (re.escape(f), re.escape(name)), rest) for f in funcs):
                    lit_locals.append({"name": name, "type": typ, "pos": semi + 1})

    lit_site = None
    if not (value_sites or control_sites or main_params or uninit_inputs or lit_locals):
        for lm in re.finditer(r"\b([A-Za-z_]\w*)\s*\(\s*(\d+)\s*\)", body):
            if lm.group(1) in funcs:
                lit_site = {"start": lm.start(2), "end": lm.end(2), "name": "literal:%s(%s)" % lm.groups(), "depth": 0}
                break
    # constant loop bound, e.g. while (y < 1000): the bound becomes the input
    bound_site = None
    if not (value_sites or control_sites or main_params or uninit_inputs or lit_locals or lit_site):
        for lm in re.finditer(r"\b(while|for)\s*\(", body):
            lp = lm.end() - 1
            rp = match_close(body, lp, "(", ")")
            if rp < 0:
                continue
            cond_start, cond = lp + 1, body[lp + 1:rp]
            if lm.group(1) == "for":
                parts = cond.split(";")
                if len(parts) != 3:
                    continue
                cond_start += len(parts[0]) + 1
                cond = parts[1]
            lits = list(re.finditer(r"(?<![\w.])(\d+)(?![\w.])", cond))
            if len(lits) == 1 and re.search(r"(<=|<|>=|>|!=)", cond) and 0 < int(lits[0].group(1)) <= 10 ** 9:
                a = cond_start + lits[0].start(1)
                bound_site = {"start": a, "end": a + len(lits[0].group(1)),
                              "name": "loop bound %s" % re.sub(r"\s+", " ", cond.strip()), "depth": 0}
                break

    variants = []
    if value_sites:
        ordered = sorted(value_sites, key=lambda s: (s["depth"] > 0, s["start"]))
        cands = ordered if all_value_sites else ordered[:1]
        for k, s in enumerate(cands):
            typ = nondet_type(s["name"])
            if typ is None:
                continue
            variants.append({"kind": "value", "tag": "v%d" % k if all_value_sites else "v", "site": s,
                             "ptype": typ, "desc": s["name"] + "()"})
    if control_sites:
        variants.append({"kind": "iter", "tag": "iter", "site": None, "ptype": "int",
                         "desc": "iteration bound of nondeterministic loop(s)"})
    for k, (typ, name) in enumerate(main_params if all_value_sites else main_params[:1]):
        variants.append({"kind": "param", "tag": "p_" + name, "site": None, "var": name, "ptype": typ,
                         "desc": "main parameter %s" % name})
    for u in (uninit_inputs if all_value_sites else uninit_inputs[:1]):
        variants.append({"kind": "uninit", "tag": "u_" + u["name"], "site": None, "var": u["name"],
                         "ptype": u["type"], "desc": "uninitialized local %s" % u["name"]})
    if not variants:
        for l in lit_locals[:1]:
            variants.append({"kind": "litvar", "tag": "l_" + l["name"], "site": None, "var": l["name"],
                             "ptype": l["type"], "desc": "constant local %s" % l["name"]})
    if not variants and lit_site:
        variants.append({"kind": "literal", "tag": "lit", "site": lit_site, "ptype": "int", "desc": lit_site["name"]})
    if not variants and bound_site:
        variants.append({"kind": "bound", "tag": "bound", "site": bound_site, "ptype": "int", "desc": bound_site["name"]})
    if not variants:
        return skip("no integer input (no nondet value, nondet loop, parameter, uninitialized input, or constant argument)")

    # --- output candidates ----------------------------------------------------
    outs = []
    for st in top_level_statements(body):
        outs += parse_int_decls(st)
    uses_cost = bool(re.search(r"\b__cost\b", text)) or any(
        re.search(r"\b__cost\b", read(h)) for h in local_headers(c_path, original))
    if uses_cost:
        outs.append(("int", "__cost"))
    # global integer scalars (outside any function) are also outputs
    local_names = {v for _, v in outs}
    for st in top_level_statements(text):
        st = "\n".join(l for l in st.splitlines() if not l.strip().startswith("#")).strip()
        for t, v in parse_int_decls(st):
            if v in local_names or v == "__cost":
                continue
            if re.search(r"\b%s\b" % re.escape(v), body) or is_assigned(v, text):
                outs.append((t, v))
    seen_names, uniq = set(), []
    for t, v in outs:
        if v not in seen_names:
            seen_names.add(v); uniq.append((t, v))
    outs = uniq
    if not outs:
        return skip("no integer output variable in main")

    headers = local_headers(c_path, original)
    flags = {
        "nondet_branching": any(enclosing_paren_keyword(body, s["start"]) in ("if", "switch") for s in control_sites),
        "nondet_nested": any(s["depth"] > 0 for s in value_sites),
        "n_value_sites": len(value_sites),
        "n_control_sites": len(control_sites),
        "has_recursion": has_recursion(text),
        "n_loops": len(re.findall(r"\b(while|for)\s*\(", text)),
        "multiple_inputs_fixed": max(0, len(value_sites) - 1),
    }

    for var in variants:
        free = var["site"]
        edits = []    # (start, end, replacement) within body
        for s in value_sites:
            if free is not None and s is free:
                edits.append((s["start"], s["end"], "(__gauss_n)"))
            else:
                edits.append((s["start"], s["end"], "(%d)" % fixed))
        bound = "__gauss_n" if var["kind"] == "iter" else str(fixed)
        for k, s in enumerate(control_sites):
            edits.append((s["start"], s["end"], "(__gauss_c%d++ < %s)" % (k, bound)))
        if var["kind"] in ("literal", "bound"):
            edits.append((free["start"], free["end"], "__gauss_n"))
        # uninitialized inputs are always assigned: the free one gets __gauss_n, others the fixed value
        for u in uninit_inputs:
            val = "__gauss_n" if var.get("var") == u["name"] and var["kind"] == "uninit" else str(fixed)
            edits.append((u["pos"], u["pos"], " %s = %s;" % (u["name"], val)))
        if var["kind"] == "litvar":
            l = [x for x in lit_locals if x["name"] == var["var"]][0]
            edits.append((l["pos"], l["pos"], " %s = __gauss_n;" % l["name"]))
        new_body = body
        for a, b, r in sorted(edits, key=lambda e: (e[0], e[1]), reverse=True):
            new_body = new_body[:a] + r + new_body[b:]
        counters = "".join(" int __gauss_c%d = 0;" % k for k in range(len(control_sites)))
        for typ, name in main_params:   # main's parameters become locals
            val = "__gauss_n" if var["kind"] == "param" and var["var"] == name else str(fixed)
            counters += " %s %s = %s;" % (typ, name, val)

        # Can GAUSS be expected to find this function in the *original* program?
        kind = var["kind"]
        n_fixed = ((len(value_sites) - (1 if kind == "value" else 0))
                   + ((1 if control_sites else 0) if kind != "iter" else 0)
                   + (len(main_params) - (1 if kind == "param" else 0))
                   + (len(uninit_inputs) - (1 if kind == "uninit" else 0)))
        if n_fixed > 0:
            expect, why = "no", "other inputs were fixed to %d in the kernel" % fixed
        elif kind == "value" and free["depth"] > 0:
            expect, why = "no", "input is read inside a loop or branch"
        elif kind in ("value", "param"):
            expect, why = "yes", "single integer input in the original"
        elif kind in ("iter", "uninit"):
            expect, why = (("yes", "input made explicit by the original-mode rewrite") if orig_rewrites
                           else ("no", "no integer live-in without --orig-rewrites"))
        elif kind in ("litvar", "literal"):
            expect, why = "if_callee", "constant in main; findable only as the callee's own region"
        else:
            expect, why = "no", "loop bound is a constant in the original"

        for otype, ovar in outs:
            fname = "gauss_k"
            # A return before the output variable is declared means the program did not
            # compute an output for this input (e.g. an input-range check): mark it invalid.
            decl_pos = None
            if ovar in local_names:
                for st, semi in top_level_statements(new_body, spans=True):
                    if any(v == ovar for _, v in parse_int_decls(st)):
                        decl_pos = semi
                        break

            def _ret(mm, _ovar=ovar, _dp=decl_pos):
                if _dp is not None and mm.start() < _dp:
                    return "{ __gauss_assume(0); return 0; }"
                return "return %s;" % _ovar
            ob = re.sub(r"\breturn\b[^;]*;", _ret, new_body)
            k_text = (text[:hdr_start] + "%s %s(%s __gauss_n) {%s" % (otype, fname, var["ptype"], counters)
                      + ob.rstrip() + "\n  return %s;\n}" % ovar + text[rb + 1:])
            with_globals = None
            loc_text, ginfo = localize_globals(inline_local_headers(k_text, os.path.dirname(c_path)), fname)
            if ginfo["status"] == "localized":
                ok, err = syntax_ok(loc_text, os.path.dirname(c_path))
                if ok:
                    with_globals, k_text = k_text, loc_text
                else:
                    ginfo = {"status": "kept: localized kernel does not compile", "error": err}
            bid = sanitize("%s__%s__%s__%s" % (src_name, re.sub(r"\.c$", "", rel), var["tag"], ovar))
            if len(bid) > 150:
                bid = bid[:120] + "_" + sha1(bid)[:10]
            unsigned = otype.startswith("unsigned")
            entry = ("\n#ifdef GAUSS_DRIVER\n#include <stdio.h>\n"
                     "void __gauss_entry(long long n, char *buf, int len) {\n"
                     "  snprintf(buf, len, \"%s\", (%s)%s((%s)n));\n}\n#endif\n") % (
                "%llu" if unsigned else "%lld", "unsigned long long" if unsigned else "long long", fname, var["ptype"])
            banner = ("/* GAUSS benchmark %s\n   source: %s  %s\n   repo:   %s @ %s\n"
                      "   input:  %s; other inputs fixed to %d\n   output: %s %s\n*/\n") % (
                bid, src_name, rel, repo_url, commit[:12], var["desc"], fixed, otype, ovar)
            kernel = banner + k_text.strip() + "\n" + entry
            bdir = os.path.join(out, "bench", bid)
            os.makedirs(bdir, exist_ok=True)
            write(os.path.join(bdir, "kernel.c"), kernel)
            gpath = os.path.join(bdir, "kernel.globals.c")
            if with_globals is not None:   # the kernel before its globals were moved, for reference
                write(gpath, banner + with_globals.strip() + "\n" + entry)
            elif os.path.exists(gpath):
                os.remove(gpath)
            for h in headers:   # copy (and clean) local headers next to the kernel
                hr = os.path.relpath(h, os.path.dirname(c_path))
                ht, _ = rewrite_checks(strip_comments(read(h)), header=True)
                write(os.path.join(bdir, hr), ht)
            norm = re.sub(r"\s+", "", strip_comments(k_text))
            meta = {
                "id": bid, "program_id": program_id(src_name, rel),
                "source": src_name, "path": rel, "repo": repo_url, "commit": commit,
                "original_expectation": expect, "original_expectation_reason": why,
                "fixed_inputs": n_fixed,
                "input_kind": var["kind"], "input_site": var["desc"],
                "input_type": var["ptype"], "output_var": ovar, "output_type": otype,
                "fixed_value": fixed, "flags": flags,
                "removed_assertions": removed[:50],
                "kernel_sha1": sha1(kernel), "kernel_norm_sha1": sha1(norm),
                "global_data": ginfo,
                "headers": sorted(os.path.relpath(h, os.path.dirname(c_path)) for h in headers),
            }
            write(os.path.join(bdir, "meta.json"), json.dumps(meta, indent=2))
            metas.append(meta)
    return metas, skips


def convert(args):
    out = args.out
    with open(args.lock) as f:
        lock = json.load(f)
    if args.clean:
        for d in ("bench", "orig"):
            if os.path.isdir(os.path.join(out, d)):
                shutil.rmtree(os.path.join(out, d))
    write_runtime(out)
    rw = not args.no_orig_rewrites
    jobs, skips = [], []
    for s in SOURCES:
        if args.only and s["name"] not in args.only:
            continue
        if s["url"] not in lock:
            log("[convert] %s not fetched, skipping" % s["name"]); continue
        rdir = os.path.join(out, lock[s["url"]]["dir"])
        if not os.path.isdir(rdir):
            sys.exit("%s is not fetched: run `fetch` first (no %s)" % (s["name"], rdir))
        commit = lock[s["url"]]["commit"]
        lic_dir = os.path.join(out, "licenses", s["name"])
        copy_licenses(rdir, s["paths"] + [""], lic_dir)
        for sp in s["paths"]:
            base = os.path.join(rdir, sp)
            for root, _, files in os.walk(base):
                for fn in sorted(files):
                    if not fn.endswith(".c"):
                        continue
                    p = os.path.join(root, fn)
                    rel = os.path.relpath(p, rdir)
                    if any(re.search(x, "/" + rel) for x in s["exclude"]):
                        skips.append({"source": s["name"], "path": rel, "reason": "excluded by suite rule"}); continue
                    jobs.append((s["name"], p, rel, s["url"], commit, out, args.fixed, args.all_value_sites, rw))
    log("[convert] %d source files" % len(jobs))
    metas, kernel_pids = [], set()
    # Kernels are always built: in original mode they are the answer key.
    with cf.ProcessPoolExecutor(max_workers=args.jobs) as ex:
        for ms, sk in ex.map(convert_one, jobs, chunksize=8):
            metas += ms; skips += sk
            kernel_pids.update(m["program_id"] for m in ms)
    if "original" in args.modes:
        # only programs that yielded at least one kernel have an answer key
        ojobs = [j for j in jobs if program_id(j[0], j[2]) in kernel_pids]
        with cf.ProcessPoolExecutor(max_workers=args.jobs) as ex:
            progs = [p for p in ex.map(make_original, ojobs, chunksize=8) if "error" not in p]
        log("[convert] original mode: %d programs" % len(progs))
    write(os.path.join(out, "convert_skips.jsonl"), "".join(json.dumps(s) + "\n" for s in skips))
    write(os.path.join(out, "convert_files.json"), json.dumps(
        {"files": len(jobs), "kernels": len(metas), "skipped_files": len(skips)}, indent=2))
    log("[convert] %d kernels from %d candidate files; %d files skipped (see convert_skips.jsonl)"
        % (len(metas), len(jobs), len(skips)))


def copy_licenses(rdir, paths, dest):
    for sp in paths:
        d = os.path.join(rdir, sp)
        if not os.path.isdir(d):
            continue
        for fn in os.listdir(d):
            if re.match(r"(?i)(license|copying|readme)", fn) and os.path.isfile(os.path.join(d, fn)):
                tgt = os.path.join(dest, sanitize(sp) or "root", fn)
                os.makedirs(os.path.dirname(tgt), exist_ok=True)
                shutil.copyfile(os.path.join(d, fn), tgt)

# ---------------------------------------------------------------------------
# Runtime support files
# ---------------------------------------------------------------------------

SHIM_H = r"""/* gauss_shim.h -- force-included (-include) when compiling kernels. */
#ifndef GAUSS_SHIM_H
#define GAUSS_SHIM_H
void __gauss_assume(int cond);            /* input outside the program's domain */
long long __gauss_ipow(long long b, long long e);
#endif
"""

RUNTIME_C = r"""/* gauss_runtime.c -- definitions for externals left in kernels.
   All are weak, so a benchmark's own definitions take precedence. */
#include <stdlib.h>
#include <unistd.h>
#define W __attribute__((weak))
W void __gauss_assume(int c) { if (!c) _exit(78); }
W long long __gauss_ipow(long long b, long long e) { long long r = 1; while (e-- > 0) r *= b; return r; }
W int __VERIFIER_nondet_int(void) { return 0; }
W unsigned int __VERIFIER_nondet_uint(void) { return 0; }
W _Bool __VERIFIER_nondet_bool(void) { return 0; }
W int unknown(void) { return 0; }
W int unknown1(void) { return 0; }
W int unknown2(void) { return 0; }
W int unknown3(void) { return 0; }
W int unknown4(void) { return 0; }
W int unknown5(void) { return 0; }
W void __VERIFIER_error(void) { _exit(79); }
W void reach_error(void) { _exit(79); }
W void __VERIFIER_assume(int c) { if (!c) _exit(78); }
"""

DRIVER_C = r"""/* gauss_driver.c -- evaluate a kernel on n = lo..hi, one forked child per input.
   Output lines: n,status,value   status in {ok,invalid,ub,timeout,abort,crash,error_path} */
#define _POSIX_C_SOURCE 200809L
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>
void __gauss_entry(long long n, char *buf, int len);
int main(int argc, char **argv) {
  if (argc < 4) { fprintf(stderr, "usage: %s lo hi timeout_s\n", argv[0]); return 2; }
  long long lo = atoll(argv[1]), hi = atoll(argv[2]); int to = atoi(argv[3]);
  for (long long n = lo; n <= hi; n++) {
    int fd[2]; if (pipe(fd)) { perror("pipe"); return 1; }
    fflush(stdout);
    pid_t pid = fork();
    if (pid == 0) {
      close(fd[0]);
      int dn = open("/dev/null", O_WRONLY); if (dn >= 0) { dup2(dn, 1); dup2(dn, 2); }
      alarm(to);
      char buf[64]; buf[0] = 0;
      __gauss_entry(n, buf, sizeof buf);
      if (write(fd[1], buf, strlen(buf)) < 0) _exit(3);
      _exit(0);
    }
    close(fd[1]);
    char buf[64]; ssize_t k = 0, r;
    while ((r = read(fd[0], buf + k, sizeof(buf) - 1 - k)) > 0) k += r;
    buf[k > 0 ? k : 0] = 0; close(fd[0]);
    int st; waitpid(pid, &st, 0);
    const char *s = "crash";
    if (WIFEXITED(st)) {
      int c = WEXITSTATUS(st);
      s = c == 0 ? "ok" : c == 78 ? "invalid" : c == 77 ? "ub" : c == 79 ? "error_path" : "crash";
    } else if (WIFSIGNALED(st)) {
      int sg = WTERMSIG(st);
      s = sg == SIGALRM ? "timeout" : sg == SIGABRT ? "abort" : sg == SIGILL || sg == SIGTRAP ? "ub" : "crash";
    }
    printf("%lld,%s,%s\n", n, s, strcmp(s, "ok") == 0 ? buf : "");
  }
  return 0;
}
"""

SLURM_SH = r"""#!/bin/bash
# Example SLURM array job for the `run` stage. Edit partition/time as needed.
#SBATCH --job-name=gauss-bench
#SBATCH --array=0-31
#SBATCH --cpus-per-task=8
#SBATCH --time=02:00:00
#SBATCH --output=logs/gauss-bench-%A_%a.out
#
# Before submitting (login node, needs network):
#   python3 build_gauss_bench.py --out gauss-bench-out fetch
#   python3 build_gauss_bench.py --out gauss-bench-out convert
#   mkdir -p logs && sbatch run_slurm.sh
set -euo pipefail
OUT=${OUT:-gauss-bench-out}
python3 build_gauss_bench.py --out "$OUT" --jobs "$SLURM_CPUS_PER_TASK" \
    run --emit-bc --shard "$SLURM_ARRAY_TASK_ID/$SLURM_ARRAY_TASK_COUNT"
# After all array tasks finish:
#   python3 build_gauss_bench.py --out "$OUT" summarize
# Then run GAUSS on bench/<id>/kernel.O0.bc (ids in selected.txt) and/or
# orig/<id>/program.O0.bc (ids in selected_original.txt), and score:
#   python3 build_gauss_bench.py --out "$OUT" score --mode kernel   --results gauss_kernel.jsonl
#   python3 build_gauss_bench.py --out "$OUT" score --mode original --results gauss_original.jsonl
"""


def write_runtime(out):
    rd = os.path.join(out, "runtime")
    write(os.path.join(rd, "gauss_shim.h"), SHIM_H)
    write(os.path.join(rd, "gauss_runtime.c"), RUNTIME_C)
    write(os.path.join(rd, "gauss_driver.c"), DRIVER_C)

# ---------------------------------------------------------------------------
# Stage 3: run (ground truth)
# ---------------------------------------------------------------------------

def pick_cc(pref):
    for cc in ([pref] if pref else []) + ["clang", "gcc", "cc"]:
        if shutil.which(cc):
            return cc
    sys.exit("no C compiler found")


def ubsan_flags(cc):
    """Return (flags, mode). Prefer UBSan; fall back to -ftrapv."""
    flags = ["-fsanitize=signed-integer-overflow,shift,integer-divide-by-zero,vla-bound",
             "-fno-sanitize-recover=all"]
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "t.c")
        write(src, "int main(int c, char **v){ return c * 2147483647; }\n")
        p = subprocess.run([cc] + flags + [src, "-o", os.path.join(d, "t")],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if p.returncode == 0:
            return flags, "ubsan"
    return ["-ftrapv"], "ftrapv"


COMMON_CFLAGS = ["-std=gnu11", "-O0", "-w", "-Wno-error=implicit-function-declaration", "-Wno-error=parentheses",
                 "-Wno-error=implicit-int", "-Wno-error=int-conversion"]


RUN_VERSION = 2   # bump when run_one's results change meaning; cached run.json files are then redone
# Values read from uninitialized memory. MemorySanitizer tracks it bit by bit; without it,
# every local is filled with a pattern and a point whose value changes is flagged (this
# misses arrays whose result doesn't depend on which value they hold, such as a sort).
UNINIT_CHECKS = [("msan", ["-fsanitize=memory"], False), ("pattern", ["-ftrivial-auto-var-init=pattern"], True)]


def run_driver(exe, lo, hi, timeout):
    env = dict(os.environ, UBSAN_OPTIONS="halt_on_error=1:exitcode=77:print_stacktrace=0:print_summary=0",
               MSAN_OPTIONS="exitcode=76")   # 76: the driver reports it as a crash
    try:
        r = subprocess.run([exe, str(lo), str(hi), str(timeout)], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, env=env,
                           timeout=(hi - lo + 1) * (timeout + 1) + 30)
        return [l.split(",", 2) for l in r.stdout.strip().splitlines() if l.count(",") >= 2]
    except subprocess.TimeoutExpired:
        return None


def run_one(job):
    bdir, out, cc, sanflags, lo, hi, timeout, emit_bc, bc_cc, force = job
    res_path = os.path.join(bdir, "run.json")
    ksha = sha1(read(os.path.join(bdir, "kernel.c")))
    if os.path.exists(res_path) and not force:
        with open(res_path) as f:
            old = json.load(f)
            if old.get("kernel_sha1") == ksha and old.get("run_version") == RUN_VERSION:
                return None   # redo if the kernel or this step changed
    rt = os.path.join(out, "runtime")
    shim = os.path.join(rt, "gauss_shim.h")
    res = {"compiled": False, "kernel_sha1": ksha, "run_version": RUN_VERSION}
    with tempfile.TemporaryDirectory() as tmp:
        exe = os.path.join(tmp, "k")
        srcs = ["-DGAUSS_DRIVER", "-include", shim, os.path.join(bdir, "kernel.c"),
                os.path.join(rt, "gauss_runtime.c"), os.path.join(rt, "gauss_driver.c")]
        cmd = [cc] + COMMON_CFLAGS + sanflags + srcs + ["-o", exe]
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if p.returncode != 0:
            res["compile_error"] = p.stderr[-1500:]
        else:
            res["compiled"] = True
            # uninitialized-variable warnings (values then depend on the stack)
            w = subprocess.run([cc, "-std=gnu11", "-fsyntax-only", "-Wuninitialized",
                                "-Wno-implicit-function-declaration", "-include", shim,
                                os.path.join(bdir, "kernel.c")] +
                               (["-Wsometimes-uninitialized"] if "clang" in os.path.basename(cc) else ["-Wmaybe-uninitialized", "-O1"]),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            res["maybe_uninitialized"] = "uninitialized" in w.stderr
            rows = run_driver(exe, lo, hi, timeout)
            if rows is None:
                rows = []
                res["driver_timeout"] = True
            # Values read from uninitialized memory (see UNINIT_CHECKS). Warnings miss many of
            # these (a variable updated from itself in a loop), and the stack often happens to
            # hold 0, so the values look plausible.
            res["uninit_check"] = "unsupported"
            for name, flags, keep_ubsan in UNINIT_CHECKS:
                exe2 = exe + "_" + name
                p2 = subprocess.run([cc] + COMMON_CFLAGS + (sanflags if keep_ubsan else []) + flags + srcs
                                    + ["-o", exe2], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    universal_newlines=True)
                if p2.returncode != 0:
                    continue
                rows2 = {x[0]: (x[1], x[2]) for x in (run_driver(exe2, lo, hi, timeout) or [])}
                if name == "msan":   # a report aborts that n; slower runs that time out don't count
                    bad = [n for n, st, v in rows if st == "ok" and n in rows2
                           and rows2[n][0] not in ("ok", "timeout")]
                else:
                    bad = [n for n, st, v in rows if st == "ok" and n in rows2 and rows2[n] != (st, v)]
                res["uninit_check"] = name
                res["uninit_points"] = [int(n) for n in bad]
                rows = [[n, "uninit", ""] if n in bad else [n, st, v] for n, st, v in rows]
                break
            write(os.path.join(bdir, "values.csv"), "n,status,value\n" + "".join(",".join(x) + "\n" for x in rows))
            res["status_counts"] = {}
            for _, st, _ in rows:
                res["status_counts"][st] = res["status_counts"].get(st, 0) + 1
            res["values"] = [[int(n), int(v)] for n, st, v in rows if st == "ok" and v.lstrip("-").isdigit()]
        if emit_bc and res["compiled"]:
            for kind, flags in (("O0", ["-O0", "-Xclang", "-disable-O0-optnone"]),):
                bp = os.path.join(bdir, "kernel.%s.bc" % kind)
                q = subprocess.run([bc_cc, "-std=gnu11", "-w", "-Wno-error=implicit-function-declaration", "-Wno-error=parentheses",
                                    "-include", shim, "-c", "-emit-llvm", os.path.join(bdir, "kernel.c"), "-o", bp] + flags,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
                res["bitcode"] = os.path.basename(bp) if q.returncode == 0 else None
    write(res_path, json.dumps(res))
    return bdir


def list_bench(out):
    bd = os.path.join(out, "bench")
    if not os.path.isdir(bd):
        return []
    return sorted(os.path.join(bd, d) for d in os.listdir(bd) if os.path.exists(os.path.join(bd, d, "kernel.c")))


def list_orig(out):
    od = os.path.join(out, "orig")
    if not os.path.isdir(od):
        return []
    return sorted(os.path.join(od, d) for d in os.listdir(od) if os.path.exists(os.path.join(od, d, "program.c")))


def build_orig_one(job):
    """Original mode: compile only (syntax check + optional bitcode). Nothing is executed."""
    odir, cc, emit_bc, bc_cc, force = job
    res_path = os.path.join(odir, "build.json")
    if os.path.exists(res_path) and not force:
        return None
    flags = ["-std=gnu11", "-w", "-Wno-error=implicit-function-declaration", "-Wno-error=parentheses",
             "-Wno-error=implicit-int", "-Wno-error=int-conversion"]
    src = os.path.join(odir, "program.c")
    p = subprocess.run([cc, "-fsyntax-only"] + flags + [src], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, universal_newlines=True)
    res = {"compiled": p.returncode == 0}
    if p.returncode != 0:
        res["compile_error"] = p.stderr[-1500:]
    elif emit_bc:
        bp = os.path.join(odir, "program.O0.bc")
        q = subprocess.run([bc_cc] + flags + ["-O0", "-Xclang", "-disable-O0-optnone", "-c", "-emit-llvm",
                                              src, "-o", bp],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        res["bitcode"] = os.path.basename(bp) if q.returncode == 0 else None
    write(res_path, json.dumps(res))
    return odir


def run(args):
    out = args.out
    write_runtime(out)
    cc = pick_cc(args.cc)
    sanflags, mode = ubsan_flags(cc)
    bc_cc = shutil.which(args.clang or "clang") if args.emit_bc else None
    if args.emit_bc and not bc_cc:
        log("[run] clang not found; not emitting bitcode")
    benches = list_bench(out)
    k, nshard = (int(x) for x in args.shard.split("/")) if args.shard else (0, 1)
    benches = [b for i, b in enumerate(benches) if i % nshard == k]
    log("[run] cc=%s overflow detection=%s; %d kernels in shard %d/%d" % (cc, mode, len(benches), k, nshard))
    write(os.path.join(out, "run_config.json"), json.dumps(
        {"cc": cc, "overflow_detection": mode, "lo": args.lo, "hi": args.hi, "timeout_s": args.timeout}, indent=2))
    jobs = [(b, out, cc, sanflags, args.lo, args.hi, args.timeout, bool(bc_cc), bc_cc, args.force) for b in benches]
    done = 0
    with cf.ProcessPoolExecutor(max_workers=args.jobs) as ex:
        for r in ex.map(run_one, jobs, chunksize=4):
            done += 1
            if done % 500 == 0:
                log("[run] %d/%d" % (done, len(jobs)))
    origs = [o for i, o in enumerate(list_orig(out)) if i % nshard == k]
    if origs:
        log("[run] original mode: compiling %d programs (not executed)" % len(origs))
        ojobs = [(o, cc, bool(bc_cc), bc_cc, args.force) for o in origs]
        with cf.ProcessPoolExecutor(max_workers=args.jobs) as ex:
            list(ex.map(build_orig_one, ojobs, chunksize=8))
    log("[run] done")

# ---------------------------------------------------------------------------
# Stage 4: summarize
# ---------------------------------------------------------------------------

def classify(values):
    """values: [(n, v)] sorted. Classify trivial shapes over consecutive n."""
    if len(values) < 3:
        return "too_few"
    vs = [v for _, v in values]
    ns = [n for n, _ in values]
    if len(set(vs)) == 1:
        return "constant"
    if all(v == n for n, v in values):
        return "identity"
    # affine in n (also over non-consecutive valid inputs)
    if all((v - vs[0]) * (ns[1] - ns[0]) == (vs[1] - vs[0]) * (n - ns[0]) for n, v in values):
        return "arithmetic"
    consecutive = all(b - a == 1 for a, b in zip(ns, ns[1:]))
    if consecutive:
        for p in range(2, 5):
            if len(vs) >= 2 * p and all(vs[i] == vs[i + p] for i in range(len(vs) - p)):
                return "periodic"
    return "nontrivial"


SOURCE_PRIORITY = {s["name"]: i for i, s in enumerate(SOURCES)}


def summarize(args):
    out = args.out
    rows = []
    for b in list_bench(out):
        try:
            meta = json.load(open(os.path.join(b, "meta.json")))
        except (OSError, ValueError):
            continue
        rp = os.path.join(b, "run.json")
        run_ = json.load(open(rp)) if os.path.exists(rp) else None
        meta["run"] = run_
        if run_ and run_.get("compiled"):
            vals = sorted(run_.get("values", []))
            meta["n_valid"] = len(vals)
            meta["shape"] = classify(vals)
            meta["seq_sha1"] = sha1(json.dumps(vals))
        else:
            meta["n_valid"] = 0
            meta["shape"] = "not_run" if run_ is None else "compile_error"
            meta["seq_sha1"] = None
        rows.append(meta)
    # dedup by normalized kernel text, keeping the highest-priority source
    groups = {}
    for r in rows:
        groups.setdefault(r["kernel_norm_sha1"], []).append(r)
    for g in groups.values():
        g.sort(key=lambda r: (SOURCE_PRIORITY.get(r["source"], 99), r["id"]))
        for i, r in enumerate(g):
            r["duplicate_of"] = None if i == 0 else g[0]["id"]
    seqgroups = {}
    for r in rows:
        if r["seq_sha1"] and r["duplicate_of"] is None:
            seqgroups.setdefault(r["seq_sha1"], []).append(r["id"])
    for r in rows:
        r["same_values_as"] = [x for x in seqgroups.get(r["seq_sha1"], []) if x != r["id"]][:20] if r["seq_sha1"] else []
        reasons = []
        if r["duplicate_of"]:
            reasons.append("duplicate")
        if r["shape"] in ("not_run", "compile_error"):
            reasons.append(r["shape"])
        elif r["n_valid"] < args.min_valid:
            reasons.append("fewer_than_%d_valid" % args.min_valid)
        elif r["shape"] != "nontrivial":
            reasons.append("trivial_" + r["shape"])
        if r["source"] in args.exclude_source:
            reasons.append("excluded_source")          # suite dropped from the benchmark set
        if r["run"] and r["run"].get("maybe_uninitialized"):
            reasons.append("maybe_uninitialized")
        if r["run"] and r["run"].get("uninit_points"):
            reasons.append("uninitialized_memory")   # some values came from uninitialized memory
        g = r.get("global_data") or {}
        if g.get("status", "").startswith("kept"):
            reasons.append("global_data")              # still reads or writes globals
        if g.get("incomplete_arrays"):
            reasons.append("incomplete_global_array")  # values depended on out-of-bounds global writes
        r["selected"] = not reasons
        r["exclusion_reasons"] = reasons

    with open(os.path.join(out, "manifest.jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    cols = ["id", "source", "path", "input_kind", "input_type", "output_var", "output_type", "n_valid", "shape",
            "selected", "exclusion_reasons", "duplicate_of", "has_recursion", "n_loops", "nondet_branching", "bitcode"]
    import csv
    with open(os.path.join(out, "summary.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for r in rows:
            w.writerow([r["id"], r["source"], r["path"], r["input_kind"], r["input_type"], r["output_var"],
                        r["output_type"], r["n_valid"], r["shape"], r["selected"], ";".join(r["exclusion_reasons"]),
                        r["duplicate_of"] or "", r["flags"]["has_recursion"], r["flags"]["n_loops"],
                        r["flags"]["nondet_branching"], (r["run"] or {}).get("bitcode") or ""])
    sel = [r for r in rows if r["selected"]]
    write(os.path.join(out, "selected.txt"), "".join(r["id"] + "\n" for r in sel))
    orig_lines = summarize_original(out, rows, args.min_valid, set(args.exclude_source))

    skips = []
    sp = os.path.join(out, "convert_skips.jsonl")
    if os.path.exists(sp):
        skips = [json.loads(l) for l in open(sp)]
    lines = ["GAUSS benchmark suite report", "=" * 28, ""]
    try:
        lines.append("run config: " + open(os.path.join(out, "run_config.json")).read().replace("\n", " "))
    except OSError:
        pass
    lines.append("")
    lines.append("%-10s %8s %8s %8s %8s %8s %8s %8s" % ("source", "skipped", "kernels", "unique", "compiled", ">=min", "nontriv", "selected"))
    for s in SOURCES:
        rs = [r for r in rows if r["source"] == s["name"]]
        if not rs and not any(k["source"] == s["name"] for k in skips):
            continue
        lines.append("%-10s %8d %8d %8d %8d %8d %8d %8d" % (
            s["name"], sum(1 for k in skips if k["source"] == s["name"]), len(rs),
            sum(1 for r in rs if not r["duplicate_of"]),
            sum(1 for r in rs if r["run"] and r["run"].get("compiled")),
            sum(1 for r in rs if r["n_valid"] >= args.min_valid),
            sum(1 for r in rs if r["shape"] == "nontrivial"),
            sum(1 for r in rs if r["selected"])))
    lines.append("")
    lines.append("selected kernels: %d   (distinct value sequences among them: %d)" % (
        len(sel), len({r["seq_sha1"] for r in sel})))
    lines.append("source programs contributing a selected kernel: %d" % len({(r["source"], r["path"]) for r in sel}))
    lines.append("")
    lines.append("shape counts (unique kernels):")
    shapes = {}
    for r in rows:
        if not r["duplicate_of"]:
            shapes[r["shape"]] = shapes.get(r["shape"], 0) + 1
    for k, v in sorted(shapes.items(), key=lambda x: -x[1]):
        lines.append("  %-16s %d" % (k, v))
    lines.append("")
    lines.append("convert skip reasons:")
    reasons = {}
    for k in skips:
        key = k["reason"].split(":")[0]
        reasons[key] = reasons.get(key, 0) + 1
    for k, v in sorted(reasons.items(), key=lambda x: -x[1]):
        lines.append("  %-60s %d" % (k[:60], v))
    lines += orig_lines
    write(os.path.join(out, "report.txt"), "\n".join(lines) + "\n")
    print("\n".join(lines))


def kernel_is_usable(r, min_valid):
    """A kernel is a usable answer-key entry regardless of textual duplication."""
    return (r["shape"] == "nontrivial" and r["n_valid"] >= min_valid
            and not (r["run"] or {}).get("maybe_uninitialized")
            and not (r["run"] or {}).get("uninit_points"))


def summarize_original(out, rows, min_valid, exclude_source=()):
    """Write answer_key.jsonl and selected_original.txt for original mode."""
    progs = []
    for o in list_orig(out):
        try:
            meta = json.load(open(os.path.join(o, "meta.json")))
        except (OSError, ValueError):
            continue
        bp = os.path.join(o, "build.json")
        meta["build"] = json.load(open(bp)) if os.path.exists(bp) else None
        progs.append(meta)
    if not progs:
        return []
    by_pid = {}
    for r in rows:
        by_pid.setdefault(r.get("program_id"), []).append(r)
    groups = {}
    for p in progs:
        groups.setdefault(p["program_norm_sha1"], []).append(p)
    for g in groups.values():
        g.sort(key=lambda p: (SOURCE_PRIORITY.get(p["source"], 99), p["program_id"]))
        for i, p in enumerate(g):
            p["duplicate_of"] = None if i == 0 else g[0]["program_id"]
    key_lines, selected = [], []
    counts = {"programs": len(progs), "unique": 0, "compiled": 0, "yes": 0, "if_callee": 0, "no": 0,
              "programs_with_yes": 0, "programs_with_if_callee_only": 0}
    for p in progs:
        exp = []
        for r in by_pid.get(p["program_id"], []):
            if not kernel_is_usable(r, min_valid):
                continue
            exp.append({"kernel_id": r["id"], "expectation": r["original_expectation"],
                        "reason": r["original_expectation_reason"], "input": r["input_site"],
                        "output_var": r["output_var"], "values": sorted(r["run"]["values"])})
        p["expected"] = exp
        compiled = bool(p["build"] and p["build"].get("compiled"))
        cats = {e["expectation"] for e in exp}
        if not p["duplicate_of"]:
            counts["unique"] += 1
            counts["compiled"] += compiled
            for e in exp:
                counts[e["expectation"]] += 1
            counts["programs_with_yes"] += "yes" in cats
            counts["programs_with_if_callee_only"] += cats == {"if_callee"}
        p["selected"] = bool(not p["duplicate_of"] and compiled and cats & {"yes", "if_callee"}
                             and p["source"] not in exclude_source)
        if p["selected"]:
            selected.append(p["program_id"])
        key_lines.append(json.dumps({k: p.get(k) for k in (
            "program_id", "source", "path", "modifications", "duplicate_of", "selected", "build", "expected")}))
    write(os.path.join(out, "answer_key.jsonl"), "\n".join(key_lines) + "\n")
    write(os.path.join(out, "selected_original.txt"), "".join(x + "\n" for x in sorted(selected)))
    return ["", "original mode:",
            "  programs %(programs)d, unique %(unique)d, compiled %(compiled)d" % counts,
            "  expected kernels in unique programs: yes %(yes)d, if_callee %(if_callee)d, no %(no)d" % counts,
            "  programs with >=1 'yes' kernel: %(programs_with_yes)d; with only 'if_callee': "
            "%(programs_with_if_callee_only)d" % counts,
            "  selected programs (selected_original.txt): %d" % len(selected)]

# ---------------------------------------------------------------------------
# Stage 5: score GAUSS results
# ---------------------------------------------------------------------------
# Results file: JSON Lines, one record per region GAUSS reports:
#   {"bench": "<kernel id or program id>",
#    "region": "<anything that identifies the region, e.g. function:block range>",
#    "samples": [[n, value], ...],          # GAUSS's own sampled outputs (required for original mode)
#    "match": {"oeis": "A005902", "offset": 0, "num": 1, "den": 1, "b": 0} or null,
#    "replacement_values": [[n, value], ...]  # optional: the replacement evaluated on the same inputs
#   }

def _agree(samples, truth, min_overlap):
    """samples, truth: {n: v}. True if they agree on >= min_overlap shared inputs and nowhere differ."""
    shared = [n for n in samples if n in truth]
    return len(shared) >= min_overlap and all(samples[n] == truth[n] for n in shared)


def _as_map(pairs):
    return {int(n): int(v) for n, v in (pairs or [])}


def score(args):
    out = args.out
    results = {}
    with open(args.results) as f:
        for line in f:
            line = line.strip()
            if line:
                r = json.loads(line)
                results.setdefault(r["bench"], []).append(r)
    rows_out, summary = [], {}

    if args.mode == "kernel":
        manifest = [json.loads(l) for l in open(os.path.join(out, "manifest.jsonl"))]
        items = [m for m in manifest if m["selected"]]
        c = {"kernels": len(items), "region_reported": 0, "samples_correct": 0, "matched": 0,
             "replacement_checked": 0, "replacement_correct": 0}
        for m in items:
            truth = _as_map(m["run"]["values"])
            rs = results.get(m["id"], [])
            reported = bool(rs)
            samples_ok = any(_agree(_as_map(r.get("samples")), truth, min(args.min_overlap, len(truth)))
                             for r in rs if r.get("samples"))
            matched = [r for r in rs if r.get("match")]
            repl = [r for r in matched if r.get("replacement_values")]
            repl_ok = None
            if repl:
                # correct = agrees with ground truth on every input where both are defined
                repl_ok = any(_agree(_as_map(r["replacement_values"]), truth, len(truth)) for r in repl)
            c["region_reported"] += reported
            c["samples_correct"] += samples_ok
            c["matched"] += bool(matched)
            c["replacement_checked"] += repl_ok is not None
            c["replacement_correct"] += bool(repl_ok)
            rows_out.append({"kernel_id": m["id"], "source": m["source"], "reported": reported,
                             "samples_correct": samples_ok, "matched": bool(matched),
                             "oeis": matched[0]["match"].get("oeis") if matched else "",
                             "replacement_correct": "" if repl_ok is None else repl_ok})
        c["match_rate"] = c["matched"] / c["kernels"] if c["kernels"] else 0.0
        c["replacement_accuracy"] = (c["replacement_correct"] / c["replacement_checked"]
                                     if c["replacement_checked"] else None)
        summary = c
    else:
        key = [json.loads(l) for l in open(os.path.join(out, "answer_key.jsonl")) if l.strip()]
        progs = [p for p in key if p["selected"]]
        c = {"programs": len(progs), "programs_with_report": 0}
        for cat in ("yes", "if_callee"):
            c[cat] = {"expected": 0, "found": 0, "matched": 0}
        unexplained = 0
        for p in progs:
            rs = results.get(p["program_id"], [])
            c["programs_with_report"] += bool(rs)
            used = set()
            for e in p["expected"]:
                if e["expectation"] not in ("yes", "if_callee"):
                    continue
                truth = _as_map(e["values"])
                hit = [i for i, r in enumerate(rs) if r.get("samples") and
                       _agree(_as_map(r["samples"]), truth, min(args.min_overlap, len(truth)))]
                found = bool(hit)
                matched = any(rs[i].get("match") for i in hit)
                used.update(hit)
                cc = c[e["expectation"]]
                cc["expected"] += 1; cc["found"] += found; cc["matched"] += matched
                rows_out.append({"program_id": p["program_id"], "kernel_id": e["kernel_id"],
                                 "expectation": e["expectation"], "found": found, "matched": matched,
                                 "oeis": next((rs[i]["match"].get("oeis") for i in hit if rs[i].get("match")), "")})
            extra = [r for i, r in enumerate(rs) if i not in used and r.get("match")]
            unexplained += len(extra)
            for r in extra:
                rows_out.append({"program_id": p["program_id"], "kernel_id": "", "expectation": "unexplained",
                                 "found": "", "matched": True, "oeis": r["match"].get("oeis", ""),
                                 "region": r.get("region", "")})
        for cat in ("yes", "if_callee"):
            cc = c[cat]
            cc["extraction_recall"] = cc["found"] / cc["expected"] if cc["expected"] else None
            cc["match_recall"] = cc["matched"] / cc["expected"] if cc["expected"] else None
        c["matches_not_in_answer_key"] = unexplained
        summary = c
    write(os.path.join(out, "score_%s.json" % args.mode), json.dumps(summary, indent=2))
    import csv
    if rows_out:
        cols = []
        for r in rows_out:
            cols += [k for k in r if k not in cols]
        with open(os.path.join(out, "score_%s.csv" % args.mode), "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows(rows_out)
    print(json.dumps(summary, indent=2))

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="gauss-bench-out", help="output directory (default: %(default)s)")
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 4, help="parallel workers")
    ap.add_argument("--only", nargs="*", help="restrict to these suite names: %s" % ", ".join(s["name"] for s in SOURCES))
    sub = ap.add_subparsers(dest="cmd")
    sub.required = True

    def add_lock(p):
        p.add_argument("--lock", default=LOCK_DEFAULT,
                       help="pinned commits of the source repositories (default: %(default)s)")

    def add_fetch(p):
        p.add_argument("--unpinned", action="store_true",
                       help="fetch the latest commits instead of the pinned ones, and rewrite --lock")
        p.add_argument("--refetch", action="store_true", help="re-clone even if present")

    def add_convert(p):
        p.add_argument("--fixed", type=int, default=FIXED_DEFAULT, help="value for non-free nondet inputs and fixed loop bounds")
        p.add_argument("--all-value-sites", action="store_true", help="one variant per nondet value site, not just the first")
        p.add_argument("--clean", action="store_true", help="delete existing bench/ and orig/ first")
        p.add_argument("--modes", nargs="+", choices=["kernel", "original"], default=["kernel", "original"],
                       help="kernel: extracted integer->integer functions; original: programs as-is "
                            "(kernels are always built, as the answer key). Default: both")
        p.add_argument("--no-orig-rewrites", action="store_true",
                       help="original mode: do not make nondeterministic loop counts and uninitialized "
                            "inputs explicit (those programs then have no integer input)")

    def add_run(p):
        p.add_argument("--lo", type=int, default=LO_DEFAULT)
        p.add_argument("--hi", type=int, default=HI_DEFAULT)
        p.add_argument("--timeout", type=int, default=TIMEOUT_DEFAULT, help="seconds per input")
        p.add_argument("--cc", help="C compiler for ground truth (default: clang, else gcc)")
        p.add_argument("--clang", help="clang used for --emit-bc (default: clang on PATH)")
        p.add_argument("--emit-bc", action="store_true", help="also write kernel.O0.bc (optnone removed) per kernel")
        p.add_argument("--shard", help="K/N: process every N-th kernel starting at K (for array jobs)")
        p.add_argument("--force", action="store_true", help="re-run kernels that already have run.json")

    def add_sum(p):
        p.add_argument("--min-valid", type=int, default=MIN_VALID_DEFAULT, help="minimum valid inputs to select a kernel")
        p.add_argument("--exclude-source", nargs="*", default=[],
                       help="suites left out of selected.txt and selected_original.txt (default: none)")

    pf = sub.add_parser("fetch", help="clone source repositories"); add_lock(pf); add_fetch(pf)
    pc = sub.add_parser("convert", help="build kernels and original-mode programs"); add_lock(pc); add_convert(pc)
    add_run(sub.add_parser("run", help="compute kernel ground truth; compile original programs"))
    add_sum(sub.add_parser("summarize", help="dedup, classify, write manifest, answer key and report"))
    pa = sub.add_parser("all", help="fetch, convert, run, summarize")
    add_lock(pa); add_fetch(pa); add_convert(pa); add_run(pa); add_sum(pa)
    ps = sub.add_parser("score", help="score a GAUSS results file (JSON Lines) against the ground truth")
    ps.add_argument("--mode", choices=["kernel", "original"], required=True)
    ps.add_argument("--results", required=True, help="GAUSS results, one JSON object per reported region")
    ps.add_argument("--min-overlap", type=int, default=MIN_VALID_DEFAULT,
                    help="inputs on which GAUSS's samples must agree with the ground truth")
    sub.add_parser("slurm-template", help="print an example SLURM array script for `run`")

    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    if args.cmd == "fetch":
        fetch(args)
    elif args.cmd == "convert":
        convert(args)
    elif args.cmd == "run":
        run(args)
    elif args.cmd == "summarize":
        summarize(args)
    elif args.cmd == "score":
        score(args)
    elif args.cmd == "slurm-template":
        print(SLURM_SH)
    else:
        fetch(args); convert(args); run(args); summarize(args)


if __name__ == "__main__":
    main()
