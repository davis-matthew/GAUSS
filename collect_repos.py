import requests
import time
import os

GITHUB_API_URL = "https://api.github.com/search/repositories"
LANGUAGE_API_URL = "https://api.github.com/repos/{owner}/{repo}/languages"
OUTPUT_FILE = "filtered_hpc_repos.txt"


###
GITHUB_TOKEN = 'Your Github API Token'
###





headers = {
    "Accept": "application/vnd.github.v3+json",
    "Authorization": f"token {GITHUB_TOKEN}"
}

topics = [
    'numerical-analysis', 'gpu-programming', 'monte-carlo', 'heterogenous-computing',
    'scientific-computing', 'finite-element-method', 'cluster-computing', 'climate-modeling',
    'openmp', 'geophysics', 'bioinformatics', 'astronomy', 'hpc', 'simulation',
    'computational-fluid-dynamics', 'parallel-computing', 'high-performance-computing',
    'computational-physics', 'differential-equations', 'molecular-dynamics', 'multithreading',
    'cuda-programming', 'mpi', 'data-assimilation', 'computational-chemistry', 'distributed-computing'
]

def has_c_or_cpp(owner, repo):
    url = LANGUAGE_API_URL.format(owner=owner, repo=repo)
    response = requests.get(url, headers=headers)
    if response.status_code != 200:
        return False
    langs = response.json()
    return "C" in langs or "C++" in langs

def load_existing_links():
    if not os.path.exists(OUTPUT_FILE):
        return set()
    with open(OUTPUT_FILE, "r") as f:
        return set(line.strip() for line in f)

def append_link(link):
    with open(OUTPUT_FILE, "a") as f:
        f.write(link + "\n")

def fetch_repos_for_topic(topic, existing_links):
    print(f"\n🔍 Searching topic: {topic}")
    for page in range(1, 11):
        print(f'page: {page}')
        params = {
            "q": f"topic:{topic}",
            "sort": "stars",
            "order": "desc",
            "per_page": 100,
            "page": page
        }
        response = requests.get(GITHUB_API_URL, headers=headers, params=params)
        if response.status_code != 200:
            print(f"Error fetching page {page} for topic '{topic}': {response.status_code}")
            break
        items = response.json().get("items", [])
        if not items:
            break
        for repo in items:
            url = repo["html_url"]
            if url in existing_links:
                continue
            owner = repo["owner"]["login"]
            name = repo["name"]
            if has_c_or_cpp(owner, name):
                append_link(url)
                existing_links.add(url)
                print(f"✅ Saved: {url}")
            time.sleep(0.5)

def main():
    existing_links = load_existing_links()
    for topic in topics:
        fetch_repos_for_topic(topic, existing_links)

if __name__ == "__main__":
    main()