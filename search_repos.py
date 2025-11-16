import requests
from bs4 import BeautifulSoup
import os
import subprocess
from tqdm import tqdm
from concurrent.futures import ProcessPoolExecutor
import re
import tempfile
import csv
from tree_sitter import Language, Parser
import tree_sitter_cpp as tscpp

REPO_FOLDER = 'repos'

N_PROCESSES = 4

DEBUG = False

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

def get_repo_urls():
    #FIXME: read in list... search up tags... etc.
    return ['https://github.com/OpenMD/OpenMD']

def clone_repo(repo_url):
    if DEBUG:
        print(f"Cloning Repo: {repo_url}")

    repo_name = repo_url.rstrip('/').split('/')[-1]
    clone_path = os.path.join(REPO_FOLDER, repo_name)

    if not os.path.exists(clone_path):
        try:
            subprocess.run(["git", "clone", repo_url, clone_path], check=True, 
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
            if DEBUG:
                print("Successfully cloned")
        except subprocess.CalledProcessError as e:
            if DEBUG:
                print("Repo clone failed")
    elif DEBUG:
        print("Repo already present")
    return clone_path

def extract_int_to_int_functions(path):
    try:
        with open(path, 'r', encoding='utf-8', errors='ignore') as f:
            code = f.read()
    except Exception as e:
        print(f"Error reading {path}: {e}")
        return []

    tree = parser.parse(bytes(code, "utf8"))
    root_node = tree.root_node

    results = []

    # Acceptable scalar integer types
    integer_types = {
        "int", "short", "long", "long long",
        "unsigned", "unsigned int", "unsigned short", "unsigned long", "unsigned long long",
        "signed", "signed int", "signed short", "signed long", "signed long long",
        "int8_t", "int16_t", "int32_t", "int64_t",
        "uint8_t", "uint16_t", "uint32_t", "uint64_t"
    }

    def is_strict_integer_type(type_str):
        # Reject if it contains *, &, ::, or angle brackets (templates)
        if any(x in type_str for x in ['*', '&', '::', '<', '>']):
            return False
        # Normalize and check against known integer types
        return any(type_str.strip().startswith(t) for t in integer_types)

    def walk(node):
        if node.type == "function_definition":
            decl = node.child_by_field_name("declarator")
            type_node = node.child_by_field_name("type")
            params_node = decl.child_by_field_name("parameters") if decl else None

            if not (decl and type_node and params_node):
                return

            return_type = code[type_node.start_byte:type_node.end_byte].strip()
            func_name_node = decl.child_by_field_name("declarator")
            func_name = code[func_name_node.start_byte:func_name_node.end_byte].strip() if func_name_node else "unknown"
            params = [code[p.start_byte:p.end_byte].strip() for p in params_node.children if p.type == "parameter_declaration"]

            if len(params) == 1:
                param_type = params[0].split()[0]
                if is_strict_integer_type(return_type) and is_strict_integer_type(param_type):
                    full_header = f"{return_type} {func_name}({params[0]})"
                    
                    full_func_raw = code[node.start_byte:node.end_byte]
                    func_name_node = decl.child_by_field_name("declarator")
                    raw_name = code[func_name_node.start_byte:func_name_node.end_byte].strip() if func_name_node else "unknown"
                    clean_name = raw_name.split("::")[-1]
                    full_func = full_func_raw.replace(raw_name, clean_name, 1)

                    results.append((func_name, full_header, full_func))

        for child in node.children:
            walk(child)

    walk(root_node)
    return results
# def extract_int_to_int_functions(path):
#     try:
#         with open(path, 'r', encoding='utf-8', errors='ignore') as f:
#             code = f.read()
#     except Exception as e:
#         print(f"Error reading {path}: {e}")

#     int_types = r"(?:unsigned\s+)?(?:short|int|long|long\s+long)"
#     return_type_pattern = rf"\b{int_types}\b"
#     param_type_pattern = rf"\b{int_types}\b(?:\s+\w+)?"

#     func_header_pattern = rf"({return_type_pattern})\s+(\w+)\s*\(([^)]*)\)"
#     func_pattern = rf"{func_header_pattern}\s*\{{(?:[^{{}}]*|{{[^{{}}]*}})*\}}"

#     matches = re.finditer(func_pattern, code, re.DOTALL)
#     results = []
#     for match in matches:
#         return_type = match.group(1)
#         func_name = match.group(2)
#         param_list = match.group(3).strip()
#         full_func = match.group(0)
#         full_header = f"{return_type} {func_name}({param_list})"

#         if param_list:
#             params = [p.strip() for p in param_list.split(',')]
#             if len(params) == 1 and re.fullmatch(param_type_pattern, params[0]):
#                 results.append((func_name, full_header, full_func))

#     return results

def get_candidate_funcs(repo_path):
    if DEBUG:
        print("Searching for integer functions")
    files = []
    def scan_dir(directory):
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_file() and entry.name.endswith(('.c', '.cpp', '.h', '.hpp')):
                        files.append(entry.path)
                    elif entry.is_dir():
                        scan_dir(entry.path)
        except Exception as e:
            print(f"Error scanning {directory}: {e}")

    scan_dir(repo_path)

    funcs = []
    for file in tqdm(files, desc='Extracting int->int funcs', disable=not DEBUG):
        for func_name, func_header, func_body in extract_int_to_int_functions(file):
            funcs.append((file, func_name, func_header, func_body))
            if DEBUG:
                print(f"Found int->int func: {file} : {func_header}")
    
    return funcs

def generate_bitcode(tmpdir, name, func):
    basename = name
    counter = 1
    while os.path.exists(os.path.join(tmpdir,f"{name}.cpp")):
        name = f"{basename}_{counter}"
        counter+=1
    
    src_path = os.path.join(tmpdir, f"{name}.cpp")
    bc_path = os.path.join(tmpdir, f"{name}.bc")

    includes = '''#include <stdint.h>'''
    with open(src_path, 'w') as f:
        f.write(f'{includes}\n{func}')
    try:
        subprocess.run(["clang++", "-emit-llvm", "-c", src_path, "-o", bc_path],
                    check=True, capture_output=True, text=True)
        if DEBUG:
            print(f"Compiled {basename} to bitcode")
        
        return bc_path
    except subprocess.CalledProcessError as e:
        if DEBUG:
            print(f"Failed to compile function {basename} to bitcode: {e.stderr}")
        
        return None

def find_match_candidates(bitcode_path):
    if not bitcode_path:
        return []
    try:
        result = subprocess.run(["./main", "-s", "raw_sequences.csv", "-f", bitcode_path],
                                capture_output=True, text=True, check=True)
        
        #sample.ll,np,A005901 (0,1/1,0)
        #sample.ll,getNpoints,A005902 (0,1/1,0)

        
        toReturn = list(map(lambda x: x.strip().split(',')[2:], result.stdout.splitlines()))
        
        toReturn = [item for sublist in toReturn for item in sublist]
        print("----".join(toReturn))

        if DEBUG:
            print(f"OEIS Matches: {'None' if toReturn == [] else toReturn}")
        return toReturn
    except subprocess.CalledProcessError:
        print(f"OEIS Matcher Crashed")
        return []

def get_oeis_match_candidates(funcs):
    candidates = []
    with tempfile.TemporaryDirectory() as tmpdir:
        for path, name, header, content in funcs:
            bitcode_path = generate_bitcode(tmpdir, name, content)
            matches = find_match_candidates(bitcode_path)
            if matches:
                candidates.append((path, header, matches))
    return candidates

def process_repo(repo_url):
    matches = []
    clone_path = clone_repo(repo_url)
    funcs = get_candidate_funcs(clone_path)
    for file_path, func_header, seq_names in get_oeis_match_candidates(funcs):
        matches.append((repo_url, file_path, func_header, seq_names))
    return matches

########################################################################

#FIXME: add some way to detect repos we've already handled and not rerun search
repo_urls = get_repo_urls()


#from tree_sitter import Language
#Language.build_library('build/my-languages.so', ['tree-sitter-cpp'])
#CPP_LANGUAGE = Language('build/my-languages.so', 'cpp')

#CPP_LANGUAGE = Language(tscpp.language(), 'cpp')

CPP_LANGUAGE = Language(tscpp.language())
parser = Parser(CPP_LANGUAGE)

if not DEBUG:
    with ProcessPoolExecutor(max_workers=N_PROCESSES) as executor:
        matches = []
        for repo_matches in list(tqdm(executor.map(process_repo, repo_urls), total=len(repo_urls))):
            matches.extend(repo_matches)
else:
    matches = []
    for url in repo_urls:
        for repo_matches in process_repo(url):
            matches.append(repo_matches)

with open('found-sequences.csv','w', encoding='utf-8') as output:
    out = csv.writer(output)
    out.writerow(['repo_url','file_path','function_header','matching_sequences'])

    for url, path, function_header, list_of_sequences in matches:
        out.writerow([url, path, function_header, ';'.join(list_of_sequences)])