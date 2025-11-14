FROM ubuntu:24.04
ENV DEBIAN_FRONTEND noninteractive

RUN apt update
RUN apt install -y git gcc g++ cmake ninja-build python3 zlib1g-dev libtinfo-dev libxml2-dev vim 

WORKDIR /root
RUN git clone https://github.com/llvm/llvm-project
WORKDIR /root/llvm-project
RUN git checkout llvmorg-21.1.0
RUN cmake -S llvm -B build -G Ninja -DCMAKE_BUILD_TYPE=Debug
RUN ninja -j 4 -C build
#Because of docker limitations, Ninja build of LLVM may be memory constrained
#Number of threads can be increased if there is excess memory

WORKDIR /root
COPY main.cpp ./main.cpp
COPY Makefile ./Makefile
RUN make
RUN cp main ../main
WORKDIR /root

COPY sample.c ./sample.c
