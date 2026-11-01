#!/usr/bin/env python3
"""
build_ir.py -- clone a repository, build it with an agent, and extract LLVM IR.

For each repository URL:

  1. clone it (with submodules) into WORK/<name>/src;
  2. put gllvm's compiler wrappers in charge: a private toolchain directory,
     first on PATH, maps cc/gcc/clang and c++/g++/clang++ to gclang/gclang++,
     and -- when gflang and LLVM's flang are available -- gfortran/f77/f90/
     f95/flang to gflang; CC/CXX/FC and their flags are set to match. Every
     object file the build produces then carries a pointer to its own bitcode;
  3. run Claude Code headless (`claude -p`) in the clone, told to build the
     project with exactly those compilers and to list what it built in
     WORK/<name>/artifacts.txt. (--build-cmd runs a known build command
     instead, with no agent);
  4. run get-bc on every executable and library the build produced -- the
     listed ones, plus any other ELF executable or archive that appeared in
     the tree during the build -- and write one whole-program bitcode module
     per artifact to OUT/<name>/<artifact>.bc, with OUT/<name>/build.json
     recording what happened.

The .bc files are what the matcher reads (build/main -s ... -m ... file.bc).

The agent runs arbitrary build commands from an arbitrary repository with no
one approving them. Run this inside the project's Docker image or another
sandbox, not on a machine you care about.

Examples
--------
    # one repository, built by the agent
    tools/build_ir/build_ir.py https://github.com/OpenMD/OpenMD

    # a list of them, 8 at a time
    parallel -j 8 tools/build_ir/build_ir.py {} < repos.txt     # from find_repos.py --urls

    # no agent: the build command is known
    tools/build_ir/build_ir.py https://github.com/user/proj --build-cmd "make -j8"
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_CLAUDE = os.environ.get("CLAUDE_CODE_EXECPATH") or "claude"

# Optimisation off and debug info on: the matcher names everything it reports
# after source variables, and -O0 keeps loops as loops.
DEFAULT_CFLAGS = "-g -O0"

# Tools the agent may use. Bash is what does the building; the file tools let
# it read build docs and patch build files.
AGENT_TOOLS = "Bash Read Edit Write Glob Grep"

PROMPT = """\
Build the {langs} project in the current directory ({src}).

The point of the build is to capture LLVM bitcode for its programs and
libraries. The compilers are already set up for that, so:

1. Compile ONLY with the compilers already configured: CC={cc} and CXX={cxx}{fc_note}.
   `cc`, `gcc`, `clang`, `c++`, `g++` and `clang++`{fc_names} on PATH are the
   same wrappers. Never point the build at another compiler (no absolute paths
   to /usr/bin/gcc, no CMAKE_C_COMPILER=gcc, no compiler caches such as ccache)
   and never disable or work around these wrappers.
2. Keep these flags in effect: CFLAGS="{cflags}" CXXFLAGS="{cflags}"{fflags_note}.
   For CMake pass -DCMAKE_BUILD_TYPE= (empty) and
   -DCMAKE_C_FLAGS="{cflags}" -DCMAKE_CXX_FLAGS="{cflags}"{cmake_fflags}; for
   autotools pass them to ./configure. Do not enable link-time optimisation
   (-flto) or build only shared objects when static/executable targets exist.
3. Follow the project's own build instructions (README, INSTALL, CMakeLists.txt,
   Makefile, configure, meson.build, ...). Build in parallel with -j{jobs}.
   Build the main programs and libraries; tests and examples are optional,
   documentation is not needed.
4. If a dependency is missing, first try to disable the optional feature that
   needs it. If it is required, install it without root if you can (pip
   --user, or build it from source into {deps}). You may edit build files to
   get the build through, but do not change what the project's code computes.
5. Stay inside {work}. Do not push, publish, or contact anything except to
   download sources and dependencies.
6. When the build has finished (or you have gone as far as you can), write the
   absolute paths of every executable and library it produced, one per line,
   to {manifest}. Then stop and reply with a one-paragraph summary of what you
   built and anything that failed.
"""


def log(msg):
    print(f"[build_ir] {msg}", flush=True)


def repo_name(url):
    name = url.rstrip("/").split("/")[-1]
    return re.sub(r"\.git$", "", name) or "repo"


def which_or_die(prog, hint):
    path = shutil.which(prog) or (prog if Path(prog).is_file() else None)
    if not path:
        sys.exit(f"build_ir: {prog} not found ({hint})")
    return str(Path(path).resolve())


LLVM_TOOLS = ("clang", "clang++", "llvm-link", "llvm-ar")


def llvm_bindir(arg):
    """Directory holding the clang/llvm-link/llvm-ar gllvm should use: --llvm-bin,
    else the first of $LLVM_COMPILER_PATH, `llvm-config --bindir` and clang's
    directory that has all of them."""
    def complete(d):
        return d and all((Path(d) / t).is_file() for t in LLVM_TOOLS)
    if arg:
        if not complete(arg):
            sys.exit(f"build_ir: {arg} lacks one of {', '.join(LLVM_TOOLS)}")
        return str(Path(arg).resolve())
    candidates = [os.environ.get("LLVM_COMPILER_PATH")]
    if shutil.which("llvm-config"):
        candidates.append(subprocess.run([shutil.which("llvm-config"), "--bindir"],
                                         capture_output=True, text=True).stdout.strip())
    if shutil.which("clang"):
        candidates.append(str(Path(shutil.which("clang")).resolve().parent))
    for d in candidates:
        if complete(d):
            return str(Path(d).resolve())
    sys.exit(f"build_ir: no LLVM with {', '.join(LLVM_TOOLS)} found "
             "(pass --llvm-bin, or put llvm-config on PATH)")


FORTRAN_NAMES = ("gfortran", "f77", "f90", "f95", "flang", "flang-new")


def make_toolchain(dirpath, gclang, gclangxx, gflang=None):
    """cc/gcc/clang -> gclang, c++/g++/clang++ -> gclang++ and, given gflang,
    the Fortran compiler names -> gflang, first on PATH."""
    dirpath.mkdir(parents=True, exist_ok=True)
    pairs = [("cc", gclang), ("gcc", gclang), ("clang", gclang),
             ("c++", gclangxx), ("g++", gclangxx), ("clang++", gclangxx)]
    if gflang:
        pairs += [(name, gflang) for name in FORTRAN_NAMES]
    for name, target in pairs:
        link = dirpath / name
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(target)


def build_env(toolchain, llvm_bin, gclang, gclangxx, cflags, gflang=None):
    env = dict(os.environ)
    env["PATH"] = f"{toolchain}{os.pathsep}{env.get('PATH', '')}"
    env.update({
        "CC": gclang, "CXX": gclangxx,
        "CFLAGS": cflags, "CXXFLAGS": cflags,
        # gllvm finds the real compiler, linker and archiver here -- by
        # absolute path, so the PATH shims above never loop back to it.
        "LLVM_COMPILER_PATH": llvm_bin,
        "WLLVM_OUTPUT_LEVEL": "ERROR",
    })
    if gflang:
        env.update({"FC": gflang, "F77": gflang, "F90": gflang,
                    "FFLAGS": cflags, "FCFLAGS": cflags})
    return env


def clone(url, src, ref):
    if src.exists():
        log(f"reusing existing clone {src}")
        return
    cmd = ["git", "clone", "--recurse-submodules", "--shallow-submodules"]
    if not ref:
        cmd += ["--depth", "1"]
    subprocess.run(cmd + [url, str(src)], check=True)
    if ref:
        subprocess.run(["git", "-C", str(src), "checkout", ref], check=True)
        subprocess.run(["git", "-C", str(src), "submodule", "update", "--init",
                        "--recursive"], check=True)


def run_group(cmd, timeout, **kw):
    """Run in its own process group, and on timeout kill the whole group: a
    build left behind by a killed agent would keep compiling."""
    p = subprocess.Popen(cmd, start_new_session=True, **kw)
    try:
        p.wait(timeout=timeout)
        return p.returncode
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        return None


def run_agent(cfg, src, work, env, manifest, transcript):
    fc = env.get("FC")
    prompt = PROMPT.format(src=src, cc=env["CC"], cxx=env["CXX"], cflags=env["CFLAGS"],
                           langs="C/C++/Fortran" if fc else "C/C++",
                           fc_note=f" and FC={fc} (Fortran)" if fc else "",
                           fc_names=", " + ", ".join(f"`{n}`" for n in FORTRAN_NAMES) if fc else "",
                           fflags_note=f' FFLAGS="{env["CFLAGS"]}" FCFLAGS="{env["CFLAGS"]}"' if fc else "",
                           cmake_fflags=f' -DCMAKE_Fortran_FLAGS="{env["CFLAGS"]}"' if fc else "",
                           jobs=cfg.jobs, deps=work / "deps", work=work, manifest=manifest)
    cmd = [cfg.claude_path, "-p", "--output-format", "stream-json", "--verbose",
           "--allowedTools", AGENT_TOOLS]
    if cfg.model:
        cmd += ["--model", cfg.model]
    if cfg.budget:
        cmd += ["--max-budget-usd", str(cfg.budget)]
    cmd += cfg.claude_extra_args
    log(f"agent building {src} (transcript: {transcript})")
    result = {}
    prompt_file = work / "prompt.txt"
    prompt_file.write_text(prompt)
    with open(transcript, "w") as out, open(prompt_file) as stdin:
        result["exit"] = run_group(cmd, cfg.timeout, stdin=stdin, stdout=out,
                                   stderr=subprocess.STDOUT, cwd=src, env=env)
    if result["exit"] is None:
        result["note"] = f"agent timed out after {cfg.timeout:.0f}s"
    # the final stream-json event carries the summary and the cost
    for line in reversed(Path(transcript).read_text(errors="replace").splitlines()):
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "result":
            result.update({"summary": ev.get("result"), "cost_usd": ev.get("total_cost_usd"),
                           "turns": ev.get("num_turns"), "is_error": ev.get("is_error")})
            break
    return result


def run_build_cmd(cmd, src, env, transcript, timeout):
    log(f"running {cmd!r} in {src}")
    with open(transcript, "w") as out:
        code = run_group(["/bin/sh", "-c", cmd], timeout, stdout=out,
                         stderr=subprocess.STDOUT, cwd=src, env=env)
    return {"exit": code} if code is not None else \
           {"exit": None, "note": f"build timed out after {timeout:.0f}s"}


def kind_of(path):
    """'exe', 'shared', 'archive' or None, from the file's own header."""
    try:
        with open(path, "rb") as f:
            head = f.read(20)
    except OSError:
        return None
    if head.startswith(b"!<arch>\n"):
        return "archive"
    if head.startswith(b"\x7fELF") and len(head) >= 18:
        e_type = int.from_bytes(head[16:18], "little")
        # ET_EXEC, or ET_DYN that is a PIE executable rather than a library
        if e_type == 2 or (e_type == 3 and not re.search(r"\.so(\.\d+)*$", path.name)):
            return "exe"
        if e_type == 3:
            return "shared"
    return None


def find_artifacts(src, manifest, since):
    """The agent's list, plus anything executable or archived built since `since`."""
    found = {}
    if manifest.is_file():
        for line in manifest.read_text().splitlines():
            p = Path(line.strip())
            if line.strip() and p.is_file() and kind_of(p):
                found[p.resolve()] = kind_of(p)
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d != ".git"]
        for f in files:
            p = Path(root) / f
            try:
                if p.is_symlink() or p.stat().st_mtime < since:
                    continue
            except OSError:
                continue
            k = kind_of(p)
            if k in ("exe", "archive", "shared"):
                found.setdefault(p.resolve(), k)
    return found


def extract_bitcode(artifacts, src, outdir, env, get_bc):
    results = []
    for path, kind in sorted(artifacts.items()):
        try:
            rel = path.relative_to(src)
        except ValueError:
            rel = Path(path.name)
        stem = "__".join(rel.parts)
        bc = outdir / f"{stem}.bc"
        cmd = [get_bc, "-S", "-o", str(bc)]
        if kind == "archive":
            cmd.insert(1, "-b")            # one module, not an archive of them
        p = subprocess.run(cmd + [str(path)], capture_output=True, text=True, env=env)
        ok = p.returncode == 0 and bc.is_file() and bc.stat().st_size > 0
        results.append({"artifact": str(path), "kind": kind,
                        "bitcode": str(bc) if ok else None,
                        "error": None if ok else (p.stdout + p.stderr).strip()[-400:]})
        log(f"{'ok  ' if ok else 'FAIL'} {kind:<7} {rel}" + (f" -> {bc.name}" if ok else ""))
    return results


def process(url, cfg, tools):
    name = repo_name(url)
    work = (Path(cfg.work) / name).resolve()
    src = work / "src"
    outdir = (Path(cfg.out) / name).resolve()
    work.mkdir(parents=True, exist_ok=True)
    outdir.mkdir(parents=True, exist_ok=True)
    manifest = work / "artifacts.txt"
    transcript = work / ("agent.jsonl" if not cfg.build_cmd else "build.log")
    record = {"url": url, "name": name, "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
              "cflags": cfg.cflags, "work": str(work)}
    started = time.time()

    try:
        clone(url, src, cfg.ref)
    except subprocess.CalledProcessError as exc:
        record.update(status="clone_failed", note=str(exc))
        (outdir / "build.json").write_text(json.dumps(record, indent=1))
        log(f"{name}: clone failed")
        return record
    record["commit"] = subprocess.run(["git", "-C", str(src), "rev-parse", "HEAD"],
                                      capture_output=True, text=True).stdout.strip()

    toolchain = work / "toolchain"
    make_toolchain(toolchain, tools["gclang"], tools["gclang++"], tools.get("gflang"))
    env = build_env(toolchain, tools["llvm_bin"], tools["gclang"], tools["gclang++"], cfg.cflags,
                    tools.get("gflang"))
    if manifest.exists():
        manifest.unlink()

    since = time.time() - 1
    if cfg.build_cmd:
        record["build"] = run_build_cmd(cfg.build_cmd, src, env, transcript, cfg.timeout)
    else:
        record["agent"] = run_agent(cfg, src, work, env, manifest, transcript)

    artifacts = find_artifacts(src, manifest, since)
    record["bitcode"] = extract_bitcode(artifacts, src, outdir, env, tools["get-bc"])
    n_ok = sum(1 for r in record["bitcode"] if r["bitcode"])
    record["status"] = "ok" if n_ok else ("no_artifacts" if not artifacts else "no_bitcode")
    record["seconds"] = round(time.time() - started, 1)
    (outdir / "build.json").write_text(json.dumps(record, indent=1))
    log(f"{name}: {record['status']}, {n_ok}/{len(artifacts)} artifact(s) -> {outdir}")
    return record


def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__.split("Examples")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Examples" + __doc__.split("Examples")[1])
    ap.add_argument("urls", nargs="+", metavar="URL", help="repository to clone and build")
    ap.add_argument("-o", "--out", default="ir", help="bitcode output directory (default: ir)")
    ap.add_argument("--work", default="work",
                    help="clones, toolchains and transcripts (default: work)")
    ap.add_argument("--ref", help="branch, tag or commit to check out (default: HEAD)")
    ap.add_argument("--cflags", default=DEFAULT_CFLAGS,
                    help=f"C/C++ flags for the build (default: {DEFAULT_CFLAGS!r})")
    ap.add_argument("-j", "--jobs", type=int, default=8, help="parallelism of the build itself")
    ap.add_argument("--timeout", type=float, default=7200.0,
                    help="seconds allowed for the build (default: 2h)")
    ap.add_argument("--build-cmd", metavar="CMD",
                    help="build with this shell command instead of the agent")

    agent = ap.add_argument_group("agent")
    agent.add_argument("--claude-path", default=DEFAULT_CLAUDE)
    agent.add_argument("--model", help="model for the agent")
    agent.add_argument("--budget", type=float, metavar="USD",
                       help="stop the agent once it has spent this much")
    agent.add_argument("--claude-arg", action="append", default=[], dest="claude_extra_args",
                       metavar="ARG", help="extra argument for the claude CLI (repeatable)")

    tc = ap.add_argument_group("toolchain")
    tc.add_argument("--llvm-bin", help="LLVM bin directory (default: llvm-config --bindir)")
    tc.add_argument("--gllvm-bin", default=os.path.expanduser("~/go/bin"),
                    help="where gclang/gclang++/get-bc are, if not on PATH")
    cfg = ap.parse_args(argv)

    os.environ["PATH"] = f"{os.environ.get('PATH', '')}{os.pathsep}{cfg.gllvm_bin}"
    tools = {t: which_or_die(t, "go install github.com/SRI-CSL/gllvm/cmd/...@latest")
             for t in ("gclang", "gclang++", "get-bc")}
    tools["llvm_bin"] = llvm_bindir(cfg.llvm_bin)
    # Fortran is optional: wrapped only when gflang and LLVM's flang both exist
    if shutil.which("gflang") and (Path(tools["llvm_bin"]) / "flang").is_file():
        tools["gflang"] = str(Path(shutil.which("gflang")).resolve())
    log(f"Fortran: {'gflang -> ' + tools['llvm_bin'] + '/flang' if 'gflang' in tools else 'not wrapped'}")
    if not cfg.build_cmd:
        cfg.claude_path = which_or_die(cfg.claude_path,
                                       "install Claude Code, or pass --claude-path")

    records = [process(url, cfg, tools) for url in cfg.urls]
    return 0 if all(r.get("status") == "ok" for r in records) else 1


if __name__ == "__main__":
    sys.exit(main())
