FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive

RUN apt update -y
RUN apt install -y file git cmake ninja-build python3 python-is-python3 python3-pip zlib1g-dev libtinfo-dev libxml2-dev vim clang golang-go

RUN apt install -y python3-requests python3-bs4 python3-tqdm pipx
RUN pip install --break-system-packages tree-sitter tree-sitter-cpp

WORKDIR /root
RUN git clone https://github.com/llvm/llvm-project
WORKDIR /root/llvm-project
RUN git checkout llvmorg-21.1.0
RUN cmake -S llvm -B build -G Ninja -DLLVM_ENABLE_PROJECTS=clang -DCMAKE_BUILD_TYPE=Debug
RUN ninja -j 16 -C build
#Because of docker limitations, Ninja build of LLVM may be memory constrained
#Number of threads can be increased if there is excess memory

#Must build LLVM from source to get debug build


#RUN alias clang='/root/go/bin/gclang'
#RUN alias clang++='/root/go/bin/gclang++'
#RUN alias gcc='/root/go/bin/gclang'
#RUN alias g++='/root/go/bin/gclang++'

#Setup sequence search script

WORKDIR /root
COPY main.cpp ./main.cpp
COPY config.h ./config.h
COPY Makefile ./Makefile
COPY search_repos.py ./search_repos.py
COPY raw_sequences.csv ./raw_sequences.csv
COPY sample.c ./sample.c

RUN make

#Set up swe-agent

RUN pipx install --pip-args='--pre' mini-swe-agent

#Set up gllvm

RUN go install github.com/SRI-CSL/gllvm/cmd/...@latest
ENV LLVM_COMPILER_PATH=/root/llvm-project/build/bin

WORKDIR /usr/bin
RUN mv clang b_clang ; ln -s /root/go/bin/gclang clang
RUN mv clang++ b_clang++ ; ln -s /root/go/bin/gclang++ clang++
RUN mv gcc b_gcc ; ln -s /root/go/bin/gclang gcc
RUN mv g++ b_g++ ; ln -s /root/go/bin/gclang++ g++

WORKDIR /root

COPY ./.env /root/.config/mini-swe-agent/.env
COPY mini.yaml /root/.local/share/pipx/venvs/mini-swe-agent/lib/python3.12/site-packages/minisweagent/config/mini.yaml
COPY default.yaml /root/.local/share/pipx/venvs/mini-swe-agent/lib/python3.12/site-packages/minisweagent/config/default.yaml



#/root/.local/bin/mini -t "https://github.com/OpenMD/OpenMD" --yolo --exit-immediately

# /root/go/bin/get-bc icosahedralBuilder
# /root/llvm-project/build/bin/llvm-dis
