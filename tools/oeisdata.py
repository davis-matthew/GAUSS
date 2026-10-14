"""
oeisdata.py -- reading the OEIS out of a bare clone of oeisdata.

Shared by oeis_db/generate_oeis_db.py and c_code_db/create_c_code_database.py.
Nothing is checked out: a full checkout is ~380k files, so the sequence
entries are streamed out of the repository (`git archive`) or read one at a
time (`git show`), and b-files are fetched from the repository's LFS store.

    git clone --bare --depth 1 https://github.com/oeis/oeisdata.git oeisdata.git
"""

import hashlib
import json
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

# oeis.org sits behind Cloudflare, which turns away urllib's default agent
USER_AGENT = "oeis-project-tools (oeisdata reader)"


def anum_dir(anum):
    """A000045 -> A000 -- the sharding oeisdata uses for both seq/ and files/."""
    return anum[:4]


def seq_path(anum):
    return f"seq/{anum_dir(anum)}/{anum}.seq"


def iter_seq(repo, subdir="seq"):
    """Yield (path, text) for every file under `subdir`, in one pass over a
    `git archive` tar stream."""
    proc = subprocess.Popen(["git", "--git-dir", str(repo), "archive", "HEAD", subdir],
                            stdout=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
            for member in tar:
                if not member.isfile():
                    continue
                f = tar.extractfile(member)
                if f is not None:
                    yield member.name, f.read().decode("utf-8", "replace")
    finally:
        if proc.stdout:
            proc.stdout.close()
        proc.wait()


def show(repo, path):
    """One file out of the repository's HEAD, or None if it is not there."""
    p = subprocess.run(["git", "--git-dir", str(repo), "show", f"HEAD:{path}"],
                       capture_output=True)
    return p.stdout.decode("utf-8", "replace") if p.returncode == 0 else None


# ── B-FILES ────────────────────────────────────────────────────────────────
#
# Every file under files/ is a git-LFS pointer -- oid and size -- and the
# repository's .lfsconfig sets `fetchexclude = *`, so a clone never holds the
# b-files themselves. They come from the LFS store that .lfsconfig names
# (oeis.org/lfs), through the standard batch API: ask for an object by oid,
# get a download URL back, check what arrives against the oid. `git lfs` would
# do the same, but it does not read .lfsconfig in a bare repository.

class BFileStore:
    """b-files by A-number, cached under `cache_dir`."""

    def __init__(self, repo, cache_dir, timeout=30, min_interval=0.2, db=None):
        """`db`: an SQLite file of b-files (c_code_db/prefetch_bfiles.py),
        consulted before the cache and the network. Opened read-only and
        immutable, so it must not change while it is in use."""
        self.repo = repo
        self._db = None
        self._db_lock = threading.Lock()
        if db:
            import sqlite3
            self._db = sqlite3.connect(f"file:{Path(db).resolve()}?mode=ro&immutable=1",
                                       uri=True, check_same_thread=False)
        self.cache_dir = Path(cache_dir)
        self.timeout = timeout
        self.min_interval = min_interval
        self._lock = threading.Lock()
        self._last = 0.0
        self._lfs_url = None

    def get(self, anum):
        """(text, source): the b-file, or (None, why) when there is none."""
        if self._db is not None:
            import zlib
            with self._db_lock:
                row = self._db.execute("SELECT data FROM bfiles WHERE anum = ?",
                                       (anum,)).fetchone()
            if row:
                return zlib.decompress(row[0]).decode("utf-8", "replace"), "db"
        fname = f"b{anum[1:]}.txt"
        cached = self.cache_dir / anum_dir(anum) / fname
        if cached.is_file():
            return cached.read_text(errors="replace"), "cache"
        pointer = show(self.repo, f"files/{anum_dir(anum)}/{fname}")
        if pointer is None:
            return None, "none in repo"
        fields = dict(line.split(" ", 1) for line in pointer.splitlines() if " " in line)
        oid = fields.get("oid", "").removeprefix("sha256:")
        if not oid:                                  # stored directly, not via LFS
            text = pointer
        else:
            data = self._download(oid, int(fields.get("size", 0)))
            if data is None:
                return None, "lfs fetch failed"
            text = data.decode("utf-8", "replace")
        cached.parent.mkdir(parents=True, exist_ok=True)
        tmp = cached.with_suffix(".tmp")
        tmp.write_text(text)
        tmp.replace(cached)
        return text, "lfs"

    def lfs_url(self):
        if self._lfs_url is None:
            url = None
            for line in (show(self.repo, ".lfsconfig") or "").splitlines():
                key, _, value = line.partition("=")
                if key.strip() == "url":
                    url = value.strip()
            if url is None:                          # git-lfs's default for a remote
                p = subprocess.run(["git", "--git-dir", str(self.repo), "config",
                                    "remote.origin.url"], capture_output=True, text=True)
                url = p.stdout.strip().removesuffix("/") + "/info/lfs"
            self._lfs_url = url.removesuffix("/")
        return self._lfs_url

    def _download(self, oid, size):
        body = json.dumps({"operation": "download", "transfers": ["basic"],
                           "objects": [{"oid": oid, "size": size}]}).encode()
        headers = {"Accept": "application/vnd.git-lfs+json",
                   "Content-Type": "application/vnd.git-lfs+json", "User-Agent": USER_AGENT}
        # The store is oeis.org, a volunteer-run server: one batch request in
        # flight at a time, with a floor on the interval between them.
        with self._lock:
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            try:
                req = urllib.request.Request(self.lfs_url() + "/objects/batch", body, headers)
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    answer = json.load(r)
            except (urllib.error.URLError, OSError, ValueError):
                return None
            finally:
                self._last = time.monotonic()
        try:
            href = answer["objects"][0]["actions"]["download"]["href"]
            req = urllib.request.Request(href, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                data = r.read()
        except (KeyError, IndexError, urllib.error.URLError, OSError, ValueError):
            return None
        return data if hashlib.sha256(data).hexdigest() == oid else None
