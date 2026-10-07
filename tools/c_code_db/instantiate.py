#!/usr/bin/env python3
"""
instantiate.py -- make a one-width version of a generic database function.

Database functions are written once, against `seq_t` (values) and `idx_t`
(index); see variants.py. This makes a standalone source file for one choice
of those types: the helpers it includes from c/utils are inlined (dependencies
first), seq_t and idx_t are defined at the top, and `a` is renamed after the
sequence and width, e.g. A000045_u32. The fixed widths give C; `big` gives C++
over runtime/oeis_big.hpp (copied to c/runtime/ in every database).

Each output is its own translation unit -- its helpers are static and its
seq_t is local -- so any number of them link into one program.

Examples
--------
    instantiate.py c_database/c/A000/A000045.c --width u32 -o A000045_u32.c
    instantiate.py c_database/c/A000/A000045.c --width u64 --index u32
    instantiate.py c_database/c/A000/A000045.c --width big -o A000045_big.cpp --check
        # then: g++ -std=gnu++17 -I c_database/c/runtime ... -lgmpxx -lgmp
"""

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import variants as V
from c_helpers import mask

INDEX_TYPES = {f"{s}{b}": f"{'u' if s == 'u' else ''}int{b}_t"
               for s in "ui" for b in (8, 16, 32, 64)}
_UTILS_INCLUDE = re.compile(r'^\s*#\s*include\s*"\.\./utils/(\w+)\.h"\s*$', re.M)
_DEP_INCLUDE = re.compile(r'^\s*#\s*include\s*"(\w+)\.h"\s*$', re.M)


def helper_chain(names, utils_dir):
    """The helper headers to inline, each once, dependencies before dependents."""
    order, seen = [], set()

    def visit(name):
        if name in seen:
            return
        seen.add(name)
        path = utils_dir / f"{name}.h"
        if not path.is_file():
            sys.exit(f"instantiate: helper {name}.h not found in {utils_dir}")
        text = path.read_text()
        for dep in _DEP_INCLUDE.findall(text):
            visit(dep)
        order.append((name, _DEP_INCLUDE.sub("", text).strip()))

    for n in names:
        visit(n)
    return order


def rename_a(code, new_name):
    """Every call or definition of `a` outside comments and strings."""
    m = mask(code)
    out, last = [], 0
    for hit in re.finditer(r"(?<![\w.>])a(?=\s*\()", m):
        out.append(code[last:hit.start()])
        out.append(new_name)
        last = hit.end()
    out.append(code[last:])
    return "".join(out)


def header_value(code, key):
    """A `Key: value` field of the file header, joined across wrapped lines."""
    m = re.search(rf"^\s*\*\s*{key}:\s*(.*(?:\n\s*\*\s{{4,}}\S.*)*)", code, re.M)
    return " ".join(l.strip(" *") for l in m.group(1).splitlines()) if m else None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("Examples")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="Examples" + __doc__.split("Examples")[1])
    ap.add_argument("file", type=Path, help="a database function, c/Annn/Annnnnn.c")
    ap.add_argument("--width", required=True,
                    help="u8 u16 u32 u64 u128, i8 ... i128, or big")
    ap.add_argument("--index", choices=sorted(INDEX_TYPES),
                    help="index type (default: u64, or i64 when the offset is negative); "
                         "narrower than 64 bits is not what the database validated")
    ap.add_argument("-o", "--out", type=Path, help="output file (default: stdout)")
    ap.add_argument("--name", help="function name (default: <A-number>_<width>)")
    ap.add_argument("--check", action="store_true", help="compile the result to make sure")
    args = ap.parse_args(argv)

    try:
        variant = V.parse_variant(args.width)
    except ValueError as exc:
        ap.error(str(exc))
    code = args.file.read_text()
    anum = args.file.stem
    offset = header_value(code, "Offset")
    offset = int(offset.split()[0]) if offset else 0
    keywords = header_value(code, "Keywords") or ""
    idx = INDEX_TYPES[args.index] if args.index else V.index_type(offset)
    if args.index and args.index.startswith("u") and offset < 0:
        print(f"instantiate: warning: {anum} has offset {offset}; an unsigned index "
              "cannot reach it", file=sys.stderr)
    if not variant.big and variant.signed == ("nonn" in re.split(r"[,\s]+", keywords)):
        print(f"instantiate: warning: {anum} is {'' if variant.signed else 'not '}"
              f"nonn; the database validated {'unsigned' if variant.signed else 'signed'} "
              f"widths for it", file=sys.stderr)
    name = args.name or f"{anum}_{variant.name}"

    # the header comment stays (it carries the OEIS attribution); the rest is
    # the generic code, with its utils includes replaced by the helpers inline
    head_end = code.index("*/") + 2 if code.lstrip().startswith("/*") else 0
    header, body = code[:head_end], code[head_end:]
    helpers = helper_chain(_UTILS_INCLUDE.findall(body), args.file.resolve().parent.parent / "utils")
    body = _UTILS_INCLUDE.sub("", body).strip()

    seq_decl = "typedef oeis_big seq_t;" if variant.big else f"typedef {variant.ctype} seq_t;"
    parts = [header.rstrip() + "\n" if header else "",
             f"/* {name}: {anum} instantiated with seq_t = "
             f"{'an arbitrary-precision integer (oeis_big)' if variant.big else variant.ctype}"
             f", idx_t = {idx}, by tools/c_code_db/instantiate.py. */\n",
             "#include <stdint.h>",
             '#include "oeis_big.hpp"' if variant.big else "",
             seq_decl, f"typedef {idx} idx_t;", ""]
    for hname, htext in helpers:
        parts += [f"/* -- helper {hname} (c/utils/{hname}.h) -- */", htext, ""]
    parts.append(rename_a(body, name))
    result = re.sub(r"\n{3,}", "\n\n", "\n".join(p for p in parts if p is not None)).strip() + "\n"

    if args.check:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / ("x.cpp" if variant.big else "x.c")
            src.write_text(result)
            cmd = (["g++", "-std=gnu++17", "-I", str(V.RUNTIME_DIR)] if variant.big
                   else ["gcc", "-std=c11"]) + ["-fsyntax-only", "-Wall", str(src)]
            p = subprocess.run(cmd, capture_output=True, text=True)
            if p.returncode:
                sys.exit(f"instantiate: the result does not compile:\n{p.stderr}")
            print(f"instantiate: {name} compiles", file=sys.stderr)
    if args.out:
        args.out.write_text(result)
    else:
        sys.stdout.write(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
