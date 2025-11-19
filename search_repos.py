import os
import subprocess
from tqdm import tqdm
from concurrent.futures import ProcessPoolExecutor
import re
import tempfile
import csv
from tree_sitter import Language, Parser
import tree_sitter_cpp as tscpp
from multiprocessing import Manager

REPO_FOLDER = 'repos'
OUTPUT_FILE = 'found-sequences.csv'
COMPLETED_REPO_LOG = 'completed-repos.txt'

N_PROCESSES = 16

DEBUG = False

MANAGER = Manager()
MP_LOCK = MANAGER.Lock()

def get_repo_urls():
    with open('filtered_hpc_repos.txt','r') as file:
        lines = [line.strip() for line in file]

    if not os.path.exists(COMPLETED_REPO_LOG):
        return lines
    
    with open(COMPLETED_REPO_LOG, 'r') as present_results:
        completed = [line.strip() for line in present_results]
    return [url for url in lines if url not in completed]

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

def extract_int_to_int_functions(path, parser):
    try:
        with open(path, 'r', encoding='utf-8', errors='ignore') as f:
            code = f.read()
    except Exception as e:
        if DEBUG:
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

    #FIXME: submodules?
    def scan_dir(directory):
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        continue

                    if entry.is_file() and entry.name.endswith(('.c', '.cpp', '.h', '.hpp')):
                        files.append(entry.path)
                    elif entry.is_dir():
                        scan_dir(entry.path)
        except Exception as e:
            if DEBUG:
                print(f"Error scanning {directory}: {e}")

    scan_dir(repo_path)

    #FIXME: Add handling for other languages here?
    CPP_LANGUAGE = Language(tscpp.language())
    parser = Parser(CPP_LANGUAGE)

    funcs = []
    for file in tqdm(files, desc='Extracting int->int funcs', disable=not DEBUG):
        for func_name, func_header, func_body in extract_int_to_int_functions(file, parser):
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
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        toReturn = [item for line in lines for item in line.strip().split(',')[2:]]

        if DEBUG:
            print(f"OEIS Matches: {'None' if toReturn == [] else toReturn}")
        return toReturn
    except subprocess.CalledProcessError:
        if DEBUG:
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
        matches.append([repo_url, file_path, func_header, ';'.join(seq_names)])

    with MP_LOCK:
        with open(OUTPUT_FILE, 'a', encoding='utf-8', newline='') as output:
            out = csv.writer(output)
            for match in matches:
                out.writerow(match)
        with open(COMPLETED_REPO_LOG, 'a', encoding='utf-8') as output:
            output.write(repo_url +"\n")

########################################################################

os.makedirs(REPO_FOLDER, exist_ok=True)
repo_urls = get_repo_urls()

if not os.path.exists(OUTPUT_FILE):
    with open(OUTPUT_FILE,'w', encoding='utf-8') as output:
        out = csv.writer(output)
        out.writerow(['repo_url','file_path','function_header','matching_sequences'])

if not DEBUG:
    with ProcessPoolExecutor(max_workers=N_PROCESSES) as executor:
        list(tqdm(executor.map(process_repo, repo_urls), total=len(repo_urls)))
else:
    for url in repo_urls:
        process_repo(url)