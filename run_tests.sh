#!/usr/bin/env bash
# Launch the test suite inside the mikekben/oeis container.
# Usage: bash run_tests.sh

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

docker run --rm \
    -v "$SCRIPT_DIR:/workspace" \
    mikekben/oeis:latest \
    bash -c "
        # Undo the clang replacements
        cd /usr/bin
        rm clang   && mv b_clang   clang
        rm clang++ && mv b_clang++ clang++
        rm gcc     && mv b_gcc     gcc
        rm g++     && mv b_g++     g++

        bash /workspace/testing.sh
    "
