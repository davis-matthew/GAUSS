CXX= clang++
CPPFLAGS= -I/root/llvm-project/build/include -I/root/llvm-project/llvm/include -std=c++20 -fno-rtti -D_GNU_SOURCE -D_DEBUG -D_GLIBCXX_ASSERTIONS -D_LIBCPP_ENABLE_ASSERTIONS -D__STDC_CONSTANT_MACROS -D__STDC_FORMAT_MACROS -D__STDC_LIMIT_MACROS -g -O3 -fexceptions

LDLIBS=`/root/llvm-project/build/bin/llvm-config --ldflags --system-libs --libs orcjit executionengine core support x86`






#CXX= /data/qirun/trunk/root-clang/bin/clang++
#CPPFLAGS= -I/data/qirun/trunk/root-clang/include -std=c++20 -fno-rtti -D_GNU_SOURCE -D_DEBUG -D_GLIBCXX_ASSERTIONS -D_LIBCPP_ENABLE_ASSERTIONS -D__STDC_CONSTANT_MACROS -D__STDC_FORMAT_MACROS -D__STDC_LIMIT_MACROS -g -O3 -fexceptions


main: main.o
	$(CXX) $(CPPFLAGS) -o main main.o $(LDLIBS)
 
#main.o: main.cpp PAA.h
#	$(CC) $(CPPFLAGS) -c main.cpp

#PAA.o: PAA.h 
#	$(CC) $(CPPFLAGS) -c PAA.cpp

clean:
	rm *.o