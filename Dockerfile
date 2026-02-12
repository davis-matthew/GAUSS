FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive

RUN apt update -y
RUN apt install -y file git cmake ninja-build python3 python-is-python3 python3-pip zlib1g-dev libtinfo-dev libxml2-dev vim clang golang-go

RUN apt install -y python3-requests python3-bs4 python3-tqdm
RUN pip install --break-system-packages tree-sitter tree-sitter-cpp

WORKDIR /root
RUN git clone https://github.com/llvm/llvm-project
WORKDIR /root/llvm-project
RUN git checkout llvmorg-21.1.0
RUN cmake -S llvm -B build -G Ninja -DLLVM_ENABLE_PROJECTS=clang -DCMAKE_BUILD_TYPE=Debug
RUN ninja -j 8 -C build
#Because of docker limitations, Ninja build of LLVM may be memory constrained
#Number of threads can be increased if there is excess memory

#Must build LLVM from source to get debug build

RUN go install github.com/SRI-CSL/gllvm/cmd/...@latest

ENV LLVM_COMPILER_PATH=/root/llvm-project/build/bin

RUN alias clang='/root/go/bin/gclang'
RUN alias clang++='/root/go/bin/gclang++'
RUN alias gcc='/root/go/bin/gclang'
RUN alias g++='/root/go/bin/gclang++'



WORKDIR /root
COPY main.cpp ./main.cpp
COPY Makefile ./Makefile
COPY search_repos.py ./search_repos.py
COPY raw_sequences.csv ./raw_sequences.csv
COPY sample.c ./sample.c


RUN make


