CXX= /data/qirun/trunk/root-clang/bin/clang++
CPPFLAGS= -I/data/qirun/trunk/root-clang/include -std=c++20 -fno-rtti -D_GNU_SOURCE -D_DEBUG -D_GLIBCXX_ASSERTIONS -D_LIBCPP_ENABLE_ASSERTIONS -D__STDC_CONSTANT_MACROS -D__STDC_FORMAT_MACROS -D__STDC_LIMIT_MACROS -g -O3 -fexceptions
#LDLIBS= -L/data2/ben/cvc5/lib -lcvc5  -L/data2/ben/ctr/z3/usr/lib -lz3 -L/data/qirun/trunk/root-clang/lib -lLLVMPasses -lLLVMIRPrinter -lLLVMCoroutines -lLLVMipo -lLLVMInstrumentation -lLLVMVectorize -lLLVMLinker -lLLVMFrontendOpenMP -lLLVMCodeGen -lLLVMTarget -lLLVMScalarOpts -lLLVMInstCombine -lLLVMObjCARCOpts -lLLVMBitWriter -lLLVMAggressiveInstCombine -lLLVMTransformUtils -lLLVMAnalysis -lLLVMProfileData -lLLVMSymbolize -lLLVMDebugInfoPDB -lLLVMDebugInfoMSF -lLLVMDebugInfoDWARF -lLLVMObject -lLLVMTextAPI -lLLVMMCParser -lLLVMIRReader -lLLVMAsmParser -lLLVMMC -lLLVMDebugInfoCodeView -lLLVMBitReader -lLLVMCore -lLLVMRemarks -lLLVMBitstreamReader -lLLVMBinaryFormat -lLLVMTargetParser -lLLVMSupport -lLLVMDemangle -lLLVMOrcJIT -lLLVMExecutionEngine -lrt -ldl -lpthread -lm -lz -ltinfo -lxml2

#LDLIBS= -L/data/qirun/trunk/root-clang/lib -lLLVMPasses -lLLVMIRPrinter -lLLVMCoroutines -lLLVMipo -lLLVMInstrumentation -lLLVMVectorize -lLLVMLinker -lLLVMFrontendOpenMP -lLLVMCodeGen -lLLVMTarget -lLLVMScalarOpts -lLLVMInstCombine -lLLVMObjCARCOpts -lLLVMBitWriter -lLLVMAggressiveInstCombine -lLLVMTransformUtils -lLLVMAnalysis -lLLVMProfileData -lLLVMSymbolize -lLLVMDebugInfoPDB -lLLVMDebugInfoMSF -lLLVMDebugInfoDWARF -lLLVMObject -lLLVMTextAPI -lLLVMMCParser -lLLVMIRReader -lLLVMAsmParser -lLLVMMC -lLLVMDebugInfoCodeView -lLLVMBitReader -lLLVMCore -lLLVMRemarks -lLLVMBitstreamReader -lLLVMBinaryFormat -lLLVMTargetParser -lLLVMSupport -lLLVMDemangle -lLLVMOrcJIT -lLLVMExecutionEngine -lrt -ldl -lpthread -lm -lz -ltinfo -lxml2

LDLIBS=`/data/qirun/trunk/root-clang/bin/llvm-config --ldflags --system-libs --libs orcjit executionengine core support x86`
 
main: main.o
	$(CXX) $(CPPFLAGS) -o main main.o $(LDLIBS)
 
#main.o: main.cpp PAA.h
#	$(CC) $(CPPFLAGS) -c main.cpp

#PAA.o: PAA.h 
#	$(CC) $(CPPFLAGS) -c PAA.cpp

clean:
	rm *.o