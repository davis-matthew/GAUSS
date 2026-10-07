FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive

RUN apt update -y && apt install -y \
    file git cmake ninja-build python3 python-is-python3 python3-pip python3-requests \
    python3-tqdm zlib1g-dev libtinfo-dev libxml2-dev libgmp-dev vim clang golang-go curl

#LLVM is built from source, as a Debug build. Ninja may run out of memory under
#Docker's limits; lower -j if it does, or raise it if there is memory to spare.
WORKDIR /root
RUN git clone --branch llvmorg-21.1.0 --depth 1 https://github.com/llvm/llvm-project
WORKDIR /root/llvm-project
RUN cmake -S llvm -B build -G Ninja -DLLVM_ENABLE_PROJECTS=clang -DCMAKE_BUILD_TYPE=Debug
RUN ninja -j 16 -C build

#Set up the matcher (src/), its tests and tools, and the OEIS database (data/).
#`make` builds the matcher against the LLVM above and generates the database
#from a shallow bare clone of oeisdata -- unless data/ in the build context
#already holds it (see .dockerignore), in which case it is used as is.

WORKDIR /root/oeis-project
COPY . .
RUN make

#Set up gllvm (tools/build_ir/build_ir.py points each build at gclang/gclang++
#itself, through a private PATH directory; the system compilers stay as they are)

RUN go install github.com/SRI-CSL/gllvm/cmd/...@latest
ENV PATH=/root/go/bin:$PATH
ENV LLVM_COMPILER_PATH=/root/llvm-project/build/bin

#Set up Claude Code, the agent build_ir.py builds repositories with. Pass the
#credentials at run time, e.g. docker run -e ANTHROPIC_API_KEY=...

RUN curl -fsSL https://claude.ai/install.sh | bash
ENV PATH=/root/.local/bin:$PATH

#e.g. make test, or tools/build_ir/build_ir.py https://github.com/OpenMD/OpenMD
