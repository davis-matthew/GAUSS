#!/usr/bin/env bash

# parallel -j 64 ./runner.sh {} < list.txt

GIT_REPO=$1

IMAGE="mikekben/oeis"
CONTAINER_NAME="oeis-mini-run-$$"
OUT_DIR="irs"

mkdir -p "${OUT_DIR}"

# Start a container in the background, keep it running with sleep
docker run -d --name "${CONTAINER_NAME}" "${IMAGE}" sleep infinity

# Ensure the container gets cleaned up on exit
cleanup() {
  docker rm -f "${CONTAINER_NAME}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

# 3. Run mini inside the container
docker exec "${CONTAINER_NAME}" /root/.local/bin/mini -t "${GIT_REPO}" --yolo --exit-immediately

# 3.5 Filter for only executables
docker exec "${CONTAINER_NAME}" bash -c '
  set -euo pipefail
  GEN_DIR="/root/generated_bins"
  if [ -d "$GEN_DIR" ]; then
    cd "$GEN_DIR"

    # Move all executable files from subdirectories into GEN_DIR
    find . -type f -perm -111 -mindepth 2 -exec mv -t "$GEN_DIR" {} +

    # Now delete everything that is not an executable file in GEN_DIR
    # 1) Delete non-executable files (including in subdirs, if any remain)
    find . -type f ! -perm -111 -delete

    # 2) Delete any directories (and their contents) other than GEN_DIR itself
    find . -mindepth 1 -type d -exec rm -rf {} +
  fi
'



# 4. For each file in /root/generated_bins, run get-bc
docker exec "${CONTAINER_NAME}" bash -c '
  GEN_DIR="/root/generated_bins"
  if [ -d "$GEN_DIR" ]; then
    for f in "$GEN_DIR"/*; do
      [ -f "$f" ] || continue
      /root/go/bin/get-bc "$f"
    done
  fi
'

# 5. For each .bc file, run llvm-dis
docker exec "${CONTAINER_NAME}" bash -c '
  GEN_DIR="/root/generated_bins"
  shopt -s nullglob
  for bc in "$GEN_DIR"/*.bc; do
    /root/llvm-project/build/bin/llvm-dis "$bc"
  done
'

# 6. Copy all .ll files out to ./irs/<repo-name>

repo_fullname="${GIT_REPO##*/}"
repo_name="${repo_fullname%.git}"

DEST_DIR="${OUT_DIR}/${repo_name}"

mkdir -p "${DEST_DIR}"

# Copy only .ll files from /root/generated_bins into the repo-specific dir
docker cp "${CONTAINER_NAME}":/root/generated_bins/. "${DEST_DIR}"

# Remove anything in DEST_DIR that is not a .ll file
find "${DEST_DIR}" -type f ! -name '*.ll' -delete
find "${DEST_DIR}" -type d -empty -delete

echo "Done with ${GIT_REPO}"
