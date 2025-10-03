import os
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from tqdm import tqdm
import sys
import traceback
 
seq_entries = []

 
def process_file(file_task):
    global seq_entries
    try:
        src = file_task
        with open(src, 'r', encoding='utf-8', errors='replace') as file:
            lines = file.readlines()
 
        seq_values = []
        seq_name = ""
        seq_keywords = []
       
        for line in lines:
            if line.startswith(('%S', '%T', '%U')):
                seq_values.extend([int(x) for x in line.split()[2].rstrip(',').split(',')])
            
            elif line.startswith('%K'):
                seq_keywords.extend([x for x in line.split()[2].rstrip(',').split(',')])
 
            elif line.strip():  # Capture sequence name from first non-empty line
                seq_name = line.split(" ")[1]
        
        seq_keywords = set(seq_keywords)
        
        if not len({'bref', 'dead', 'dumb', 'word', 'hard', 'unkn', 'obsc'}.intersection(seq_keywords)) == 0 or len(seq_values) < 6:
            return None   
        else:
            return (seq_name, seq_values)
 
    except Exception as e:
        print(f'error in: {file_task}')
        traceback.print_exc()
 
def collect_files(root):
    result = []
 
    def scan_dir(current_path):
        with os.scandir(current_path) as entries:
            for entry in entries:
                if entry.is_file():
                    full_path = entry.path
                    result.append(full_path)
                elif entry.is_dir(follow_symlinks=False):
                    scan_dir(entry.path)
 
    scan_dir(root)
    return result
 
 
if len(sys.argv) < 2:
    print("Usage: python strip_database.py <path/to/oeisdata/repo>")
    exit(0)
   
root = sys.argv[1]
 
# Delete all spurious files
for item_name in ["files", ".gitattributes", ".lfsconfig", "LICENSE", "README.md", "time.txt"]:
    item_path = os.path.join(root, item_name)
    if os.path.exists(item_path):
        if os.path.isfile(item_path):
            os.remove(item_path)
            print(f"Removed file {item_name}")
        elif os.path.isdir(item_path):
            shutil.rmtree(item_path)
            print(f"Removed directory {item_name}")
 
# Move all files from the subdirectory to the parent directory
file_paths = collect_files(root)
 
with ThreadPoolExecutor() as executor:
    futures = {executor.submit(process_file, task): task for task in file_paths}
    
    for future in tqdm(as_completed(futures), total=len(futures), desc="Pruning & Preprocessing Sequences"):
        result = future.result()
        if result:
            seq_entries.append(result)
 
for v in range(3, 11):
    print(f"total {v}: {sum(map(lambda x: len(x[1])-(v-1), seq_entries))}")
 
with open("raw_sequences.csv",'w') as out:
    for name, values in seq_entries:
        values_str = ','.join(str(v) for v in values)
        out.write(f"{name},{values_str}\n")
 
print("saved to raw_sequences.csv")