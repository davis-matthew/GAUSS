import requests
from bs4 import BeautifulSoup
import os
import shutil
import subprocess
from tqdm import tqdm
import threading
import concurrent.futures
import re
import stat

REPO_FOLDER = 'repos'

matches = []

def get_github_repos_by_tag(tag, max_pages=5):
    base_url = "https://github.com"
    search_url = f"{base_url}/topics/{tag}"
    repo_links = []

    headers = {
        "User-Agent": "Mozilla/5.0"
    }

    if max_pages == -1:
        max_pages = float('inf')

    page = 1
    while True:
        url = f"{search_url}?page={page}"
        response = requests.get(url, headers=headers)
        if response.status_code != 200:
            #print(f"Failed to fetch page {page}")
            break

        soup = BeautifulSoup(response.text, "html.parser")
        repo_tags = soup.find_all("h3", class_="f3 color-fg-muted text-normal lh-condensed")

        if not repo_tags:
            break  # No more repos

        for tag in repo_tags:
            a_tags = tag.find_all("a")
            if len(a_tags) == 2:
                repo_path = a_tags[1]["href"]
                repo_links.append(base_url + repo_path)

        page += 1
        if page > max_pages:
            break

    return repo_links

def search(path, repo_url):
    regex = r'''(?:^|\s)(signed|unsigned|short|int|long|int_[0-9]*)\s+\w+\s*\(([^)]*?)\)'''
    pattern = re.compile(regex)
    found = []

    def scan_dir(directory):
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_file() and entry.name.endswith(('.c', '.cpp', '.h', '.hpp')):
                        try:
                            with open(entry.path, 'r', encoding='utf-8', errors='ignore') as f:
                                content = f.read()
                                for match in pattern.finditer(content):
                                    return_type = match.group(1)
                                    args = match.group(2)

                                    # Check if all args are integer types
                                    arg_types = [arg.strip().split()[0] for arg in args.split(',') if arg.strip()]
                                    if not len(arg_types) == 1:
                                        continue

                                    if all(re.match(r'^(signed|unsigned|short|int|long|int_[0-9]*)$', t) for t in arg_types):
                                        header = match.group(0).strip()
                                        found.append((repo_url, entry.path, header))
                        except Exception as e:
                            print(f"Error reading {entry.path}: {e}")
                    elif entry.is_dir():
                        scan_dir(entry.path)
        except Exception as e:
            print(f"Error scanning {directory}: {e}")

    scan_dir(path)
    return (bool(found), found)

def process_repo(repo_url):
    repo_name = repo_url.rstrip('/').split('/')[-1]
    clone_path = os.path.join(REPO_FOLDER, repo_name)

    if not os.path.exists(clone_path):
        try:
            subprocess.run(["git", "clone", repo_url, clone_path], check=True, 
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
        except subprocess.CalledProcessError as e:
            #print(f"Failed to clone {repo_url}: {e}")
            return
    
    result, found_items = search(clone_path, repo_url)

    if result:
        matches.extend(found_items)
    else:
        try:
            def force_remove_readonly(func, path, _):
                os.chmod(path, stat.S_IWRITE)
                func(path)

            shutil.rmtree(clone_path, onerror=force_remove_readonly)
        except:
            pass
            #print('failed to delete repo')

########################################################################

repo_urls = ['https://github.com/OpenMD/OpenMD']

tags = ['hpc']

for tag in tags:
    repo_urls.extend(get_github_repos_by_tag(tag, 2)) #FIXME: page limits?

with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        list(tqdm(executor.map(process_repo, repo_urls), total=len(repo_urls)))

with open('potential_functions.csv','w', encoding='utf-8') as output:
    for match in matches:
        output.write(f"{match[0]},{match[1]},{match[2]}\n")
