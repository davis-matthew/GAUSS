#!/usr/bin/env python3
"""
find_repos.py -- C/C++ repositories on GitHub worth matching, by topic.

Searches each topic for C and C++ repositories with at least --min-stars stars
and appends them to repos.csv as `full_name,topic,url,stars` rows. Resumable:
topics already in the file are skipped, and a repository found under several
topics is recorded once. --urls also writes the plain list of URLs that
build_ir.py takes:

    tools/find_repos/find_repos.py --urls repos.txt
    parallel -j 8 tools/build_ir/build_ir.py {} < repos.txt

A token ($GITHUB_TOKEN) is optional but raises the search rate limit from 10
to 30 requests a minute. GitHub's search returns at most 1000 results per
query, so a topic yields at most 1000 repositories per language query.
"""

import argparse
import csv
import os
import sys
import time
from pathlib import Path

import requests

SEARCH_URL = "https://api.github.com/search/repositories"

TOPICS = [
    "algebra", "astronomy", "bioinformatics", "chemistry", "climate-modeling",
    "cluster-computing", "computational-biology", "computational-chemistry",
    "computational-fluid-dynamics", "computational-physics", "cuda-programming",
    "data-assimilation", "differential-equations", "distributed-computing",
    "finite-element-method", "genomics", "geometry", "geophysics", "gpu-programming",
    "heterogenous-computing", "high-performance-computing", "hpc", "linear-algebra",
    "mathematics", "molecular-dynamics", "monte-carlo", "mpi", "multithreading",
    "numerical-analysis", "openmp", "parallel-computing", "physics-simulation",
    "scientific-computing", "simulation", "statistics",
]


def search(topic, languages, min_stars, token, max_pages=10):
    """(full_name, topic, url, stars) for every match, most stars first."""
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    q = " ".join([f"topic:{topic}"] + [f"language:{l}" for l in languages]
                 + ([f"stars:>={min_stars}"] if min_stars > 0 else []))
    found = []
    for page in range(1, max_pages + 1):
        while True:
            resp = requests.get(SEARCH_URL, headers=headers, timeout=30, params={
                "q": q, "sort": "stars", "order": "desc", "per_page": 100, "page": page})
            if resp.status_code in (403, 429) and resp.headers.get("X-RateLimit-Remaining") == "0":
                wait = max(1, int(resp.headers.get("X-RateLimit-Reset", time.time() + 60)) - int(time.time()))
                print(f"  rate limited; waiting {wait}s", file=sys.stderr)
                time.sleep(wait + 1)
                continue
            resp.raise_for_status()
            break
        items = resp.json().get("items", [])
        found += [(it["full_name"], topic, it["html_url"], it["stargazers_count"]) for it in items]
        if len(items) < 100:
            break
    return found


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[1],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    here = Path(__file__).resolve().parent
    ap.add_argument("-o", "--out", type=Path, default=here / "repos.csv",
                    help="CSV to append to (default: repos.csv next to this script)")
    ap.add_argument("--topic", action="append", dest="topics", metavar="TOPIC",
                    help="search this topic (repeatable; default: the built-in list)")
    ap.add_argument("--language", action="append", dest="languages", metavar="LANG",
                    help="repository language (repeatable; default: C and C++)")
    ap.add_argument("--min-stars", type=int, default=50)
    ap.add_argument("--urls", type=Path, metavar="FILE",
                    help="also write every URL in the CSV, one per line, for build_ir.py")
    args = ap.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        print("no $GITHUB_TOKEN: searching unauthenticated, at the lower rate limit",
              file=sys.stderr)

    rows = []
    if args.out.exists():
        with args.out.open(newline="", encoding="utf-8") as f:
            rows = [r for r in csv.reader(f) if r]
    seen = {r[2] for r in rows}
    done = {r[1] for r in rows}

    for topic in args.topics or TOPICS:
        if topic in done:
            print(f"{topic}: already in {args.out.name}")
            continue
        new = [r for r in search(topic, args.languages or ["C", "C++"], args.min_stars, token)
               if r[2] not in seen]
        seen |= {r[2] for r in new}
        done.add(topic)
        rows += new
        with args.out.open("a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(new)
        print(f"{topic}: {len(new)} new")

    if args.urls:
        args.urls.write_text("".join(r[2] + "\n" for r in rows))
    print(f"{len(rows)} repositories in {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
