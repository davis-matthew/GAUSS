import os
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from tqdm import tqdm
import sys
import traceback
 
seq_entries = []

# Terms kept per sequence. The C++ matcher only ever compares a short prefix
# (SUBSEQUENCE_LEN samples in function mode), so terms beyond this are loaded
# and never read. Set to 0 to keep every term.
MAX_TERMS = 32

 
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
        # Only the leading terms are ever compared (the matcher samples at most
        # a few dozen), and the tail is a large share of the memory a loaded
        # database occupies.
        if MAX_TERMS:
            seq_values = seq_values[:MAX_TERMS]
        return (seq_name, seq_values)
 
    except Exception as e:
        print(f'error in: {file_task}')
        traceback.print_exc()
 
# ── BINARY DATABASE ────────────────────────────────────────────────────────
#
# Written alongside raw_sequences.csv, not instead of it: the CSV stays the
# human-readable, diffable artefact, and the blob is what the tool actually
# loads (0.23s against 0.73s on the live 381k database).
#
# Layout (little-endian, x86-64; the magic guards against a stale or foreign
# file, and the version against a format change):
#
#   magic[8]   "OEISSEQ\x01"
#   u32 version, u32 count
#   u64 names_bytes, u64 values_count
#   Record[count]     { u64 name_off, u32 name_len, u32 n_terms, u64 val_off }
#   char[names_bytes]         all A-numbers concatenated
#   i64 [values_count]        all terms concatenated
#
# A term beyond int64 -- OEIS has 205,332 of them, in the factorial/Catalan/
# partition families -- is written as INT64_MIN, the same sentinel OptI64 uses
# in main.cpp for "no value". That makes each sequence a contiguous int64 run
# the loader reads in one go, with no per-term branch and no side bitmap.
BIN_MAGIC = b"OEISSEQ\x01"
BIN_VERSION = 2
_I64_MIN, _I64_MAX = -(1 << 63), (1 << 63) - 1


def write_binary_database(entries, filename):
    """entries: iterable of (name, values). Returns (n_seqs, n_terms, n_gaps)."""
    import array, struct

    names = bytearray()
    values = array.array("q")
    records = bytearray()
    n_gaps = 0

    for name, vals in entries:
        nb = name.encode("ascii", "replace")
        name_off = len(names)
        names += nb
        val_off = len(values)
        for v in vals:
            # _I64_MIN itself is the sentinel, so a term equal to it is stored
            # as a gap rather than as a value that would read back as one.
            if _I64_MIN < v <= _I64_MAX:
                values.append(v)
            else:
                values.append(_I64_MIN)
                n_gaps += 1
        records += struct.pack("<QIIQ", name_off, len(nb), len(vals), val_off)

    with open(filename, "wb") as out:
        out.write(BIN_MAGIC)
        out.write(struct.pack("<II", BIN_VERSION, len(entries)))
        out.write(struct.pack("<QQ", len(names), len(values)))
        out.write(records)
        out.write(names)
        values.tofile(out)   # native int64, little-endian on x86-64
    return len(entries), len(values), n_gaps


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

n_seq, n_terms, n_gaps = write_binary_database(seq_entries, "raw_sequences.bin")
print(f"saved to raw_sequences.bin ({n_seq} sequences, {n_terms} terms, "
      f"{n_gaps} beyond int64 stored as gaps)")