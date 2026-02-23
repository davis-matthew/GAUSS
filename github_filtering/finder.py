import requests
import re
import json
import csv

import requests

my_token = None

def search_repos(
    topic,
    languages=None,
    min_stars=0,
    per_page=100,
    max_pages=10,
    token=None,
):
    """
    Return a list of (repo_name, topic, repo_url, stars) tuples for repositories
    that match the given topic, languages, and minimum star count.

    Args:
        topic (str): GitHub topic to search for (e.g. "machine-learning").
        languages (str | list[str] | None): Language or list of languages.
        min_stars (int): Minimum number of stars required.
        per_page (int): Results per page (max 100).
        max_pages (int): Max number of pages to fetch (search API caps at 1000 results).
        token (str or None): Optional GitHub personal access token.

    Returns:
        list[tuple[str, str, str, int]]: (full_name, topic, html_url, stargazers_count).
    """
    url = "https://api.github.com/search/repositories"

    headers = {
        "Accept": "application/vnd.github+json",
    }

    # If a personal access token is provided, send it in the Authorization header.
    # GitHub docs show both `Bearer` and `token` styles; either works for PATs. [web:117][web:119][web:127]
    if token:
        headers["Authorization"] = f"Bearer {token}"

    query_parts = [f"topic:{topic}"]

    # Language filters
    if languages:
        if isinstance(languages, str):
            languages = [languages]
        for lang in languages:
            query_parts.append(f"language:{lang}")

    # Minimum stars filter
    if min_stars and min_stars > 0:
        query_parts.append(f"stars:{min_stars}..*")

    q = " ".join(query_parts)

    results = []
    for page in range(1, max_pages + 1):
        params = {
            "q": q,
            "per_page": per_page,
            "page": page,
        }
        resp = requests.get(url, headers=headers, params=params, timeout=10)
        resp.raise_for_status()
        data = resp.json()

        items = data.get("items", [])
        if not items:
            break

        for item in items:
            name = item["full_name"]              # repo full name, e.g. "owner/repo" [web:18][web:14]
            repo_url = item["html_url"]           # repo web URL
            stars = item["stargazers_count"]      # star count field [web:66][web:14]
            results.append((name, topic, repo_url, stars))

        if len(results) >= data.get("total_count", 0) or len(items) < per_page:
            break

    return results


# Example usage
if __name__ == "__main__":
    
    topics =[   "astronomy",
                "computational-physics",
                "geometry",
                "linear-algebra",
                "molecular-dynamics",
                "geophysics",
                "physics-simulation",
                "hpc",
                "computational-chemistry",
                "monte-carlo",
                "distributed-computing",
                "numerical-analysis",
                "algebra",
                "multithreading",
                "computational-biology",
                "chemistry",
                "finite-element-method",
                "simulation",
                "high-performance-computing",
                "astronomy",
                "parallel-computing",
                "cuda-programming",
                "cluster-computing",
                "computational-fluid-dynamics",
                "statistics",
                "mpi",
                "genomics",
                "gpu-programming",
                "differential-equations",
                "bioinformatics",
                "climate-modeling",
                "data-assimilation",
                "scientific-computing",
                "mathematics",
                "heterogenous-computing",
                "openmp"
    ]
    

    filename = "repos.csv"
    repos = []
    address_set = set()
    done_topics = set()

    #Initialize the set of things already found
    with open(filename, mode="r", newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        for row in reader:
            # Assuming rows are (name, address, stars)
            if not row:
                continue
            name, topic, address, stars = row[0], row[1], row[2], int(row[3])
            repos.append((name, topic, address, stars))
            address_set.add(address)
            done_topics.add(topic)
            

    print(f"Done topics: {[t for t in done_topics]}")


    for topic in topics:
        print(f"Running {topic} ...")
        if topic in done_topics:
            print("Already done")
            continue
        found = search_repos(topic, ["C", "C++"], 50, token=my_token)
        #print(found)

        #Make sure we aren't writing duplicates
        found_filtered = [v for v in found if v[2] not in address_set]
        address_set |= {v[2] for v in found}

        repos += found_filtered

        with open(filename, mode="a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerows(found_filtered)
        
        print(f"--> Found {len(found)} repos, {len(found) - len(found_filtered)} were duplicates")