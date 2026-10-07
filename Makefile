# SLOANE, the OEIS matcher.
#
#   src/    the matcher: an LLVM-based tool, built to build/main
#   tests/  tests of the matcher (make test)
#   tools/  repo discovery, repo -> LLVM IR, the OEIS database generator,
#           the C-code database of OEIS closed forms (see tools/README.md)
#   data/   the OEIS database the matcher reads (generated: make db)
#
#   make            the database (only if missing) and the matcher
#   make matcher    just the matcher
#   make db         just the database
#   make test       the matcher's tests
#   make clean      remove build/;  make distclean  also the generated database

# LLVM comes from llvm-config. The Dockerfile's own build is found via
# /root/llvm-project; outside the container (e.g. on the cluster, where clang
# 18.1.8 is a module) any llvm-config on PATH works. Override with
#   make LLVM_CONFIG=/path/to/llvm-config
LLVM_CONFIG ?= $(shell test -x /root/llvm-project/build/bin/llvm-config \
                 && echo /root/llvm-project/build/bin/llvm-config \
                 || command -v llvm-config)

CXX = clang++
PYTHON ?= python3

BUILD := build
DATA := data

# The oeisdata repository the database is generated from. By default a bare,
# shallow clone is made under data/ (a full checkout is ~380k files; the
# generator streams a bare repo instead). To use an existing clone:
#   make OEISDATA=/path/to/oeisdata.git
OEISDATA ?= $(DATA)/oeisdata.git
OEISDATA_URL := https://github.com/oeis/oeisdata.git

CPPFLAGS = -I$(shell $(LLVM_CONFIG) --includedir) -std=c++20 -fno-rtti \
           -D_GNU_SOURCE -D__STDC_CONSTANT_MACROS -D__STDC_FORMAT_MACROS \
           -D__STDC_LIMIT_MACROS -g -O2 -fexceptions

# orcjit/executionengine/x86 for the JIT; analysis, transformutils and irreader
# for region extraction (LoopInfo, CloneFunction, parseIRFile).
LDLIBS = $(shell $(LLVM_CONFIG) --ldflags --system-libs --libs \
           orcjit executionengine core support x86 analysis transformutils irreader)

.PHONY: all matcher db deps test clean distclean

all: db matcher

# ── the matcher ──────────────────────────────────────────────────────────────

matcher: $(BUILD)/main

$(BUILD)/main: $(BUILD)/main.o
	$(CXX) $(CPPFLAGS) $(LDFLAGS) -o $@ $< $(LDLIBS)

$(BUILD)/main.o: src/main.cpp | $(BUILD)
	@test -n "$(LLVM_CONFIG)" || { echo "llvm-config not found: put LLVM on PATH or pass LLVM_CONFIG=..."; exit 1; }
	$(CXX) $(CPPFLAGS) -c $< -o $@

# ── the OEIS database ────────────────────────────────────────────────────────

db: $(DATA)/raw_sequences.bin $(DATA)/sequence_meta.tsv

# One generator run writes both files; the .bin stands for the pair.
$(DATA)/sequence_meta.tsv: $(DATA)/raw_sequences.bin ;

# Regenerated only when missing or when the generator changes; oeisdata is
# cloned only then (as a prerequisite it would be fetched even when the
# database is up to date). Streamed out of the bare repo, with no checkout of
# its ~380k files.
$(DATA)/raw_sequences.bin: tools/oeis_db/generate_oeis_db.py tools/oeisdata.py | $(DATA) deps
	repo="$(abspath $(OEISDATA))"; \
	if [ ! -e "$$repo" ]; then git clone --bare --depth 1 $(OEISDATA_URL) "$$repo" || exit 1; fi; \
	if [ -d "$$repo/.git" ]; then repo="$$repo/.git"; fi; \
	cd $(DATA) && $(PYTHON) $(abspath tools/oeis_db/generate_oeis_db.py) "$$repo"

# Python packages the generator needs (the other tools' are listed in
# tools/requirements.txt).
deps:
	@$(PYTHON) -c 'import tqdm' 2>/dev/null || $(PYTHON) -m pip install --user tqdm

# ── tests ────────────────────────────────────────────────────────────────────

test: matcher db
	MAIN=$(abspath $(BUILD)/main) SEQS=$(abspath $(DATA)/raw_sequences.bin) \
	  META=$(abspath $(DATA)/sequence_meta.tsv) bash tests/run_tests.sh

$(BUILD) $(DATA):
	mkdir -p $@

clean:
	rm -rf $(BUILD)

distclean: clean
	rm -f $(DATA)/raw_sequences.bin $(DATA)/sequence_meta.tsv
