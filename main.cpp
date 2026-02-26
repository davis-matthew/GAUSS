#include "llvm/ADT/APFloat.h"
#include "llvm/ADT/STLExtras.h"
#include "llvm/IR/BasicBlock.h"
#include "llvm/IR/Constants.h"
#include "llvm/IR/DerivedTypes.h"
#include "llvm/IR/Function.h"
#include "llvm/IR/IRBuilder.h"
#include "llvm/IR/LLVMContext.h"
#include "llvm/IR/Module.h"
#include "llvm/IR/Type.h"
#include "llvm/IR/Verifier.h"
#include "llvm/IR/InstrTypes.h"
#include "llvm/IR/PassManager.h"
#include "llvm/Analysis/LoopAnalysisManager.h"
#include "llvm/Analysis/CGSCCPassManager.h"
#include "llvm/Analysis/LazyValueInfo.h"
#include "llvm/Passes/PassBuilder.h"
#include "llvm/Pass.h"
#include "llvm/Support/raw_ostream.h"
#include "llvm/IRReader/IRReader.h"
#include "llvm/IR/CFG.h"
#include "llvm/Transforms/InstCombine/InstCombine.h"
#include "llvm/Transforms/AggressiveInstCombine/AggressiveInstCombine.h"
#include "llvm/Transforms/Scalar/Reassociate.h"
#include "llvm/Transforms/Scalar/SCCP.h"
#include "llvm/Transforms/Scalar/DCE.h"
#include "llvm/Transforms/Scalar/ADCE.h"
#include "llvm/Transforms/Scalar/InstSimplifyPass.h"
#include "llvm/Transforms/Scalar/GVN.h"
#include "llvm/Transforms/Scalar/EarlyCSE.h"
#include "llvm/ExecutionEngine/Orc/LLJIT.h"
#include "llvm/ExecutionEngine/Orc/ThreadSafeModule.h"
#include "llvm/IR/Module.h"
#include "llvm/Pass.h"
#include "llvm/Support/TargetSelect.h"
#include <llvm/Transforms/Utils/Cloning.h>


//#include <cvc5/cvc5.h>
//#include <cvc5/cvc5_parser.h>


#include <fstream>
#include <streambuf>
#include <sstream>
#include <chrono>
#include <iostream>
#include <queue>
#include <numeric>
#include <utility>
#include <climits>
#include <string>
#include <optional>
#include <unordered_set>
#include <unordered_map>
#include <ranges>
#include <vector>
#include <cstdint>
#include <unistd.h>
#include <sys/wait.h>
#include <sys/types.h>
#include <signal.h>
#include <fcntl.h>
#include <poll.h>
#include <cstring>
#include <cerrno>
#include <iostream>
#include <filesystem>
#include <fstream>

#include "config.h"

#define OLL std::optional<long long>
#define SEQ std::vector<OLL>
#define DEF_SEQ std::vector<long long>
#define SUBSEQUENCE_LEN 6
#define MIN_INTERESTING 2
#define TIMEOUT_MS 10000
#define USE_TIMEOUT false
#define HASHED_SEQUENCE_FILENAME "subsequence_map"

using namespace llvm;
using namespace llvm::orc;

/*class CandidateFunction {
  std::string func_name;
  bool isClassMemberFunction;
  long long (*FP)(long long) = nullptr;
  long long (*FP_memberfunc)(void*, long long) = nullptr;

  CandidateFunction(){

  }
  OLL call(long long i){
    if(isClassMemberFunction) {
      assert(FP_memberfunc);
      return FP_memberfunc(nullptr, i);
    }
    assert(FP);
    return FP(i);
  }

  // bool timeoutCall()

  //If start and length are 0, then all returned entries are valid
  SEQ execute(long long start = 0, long long length = 0) {
    // Create a ResourceTracker to track JIT'd memory allocated to our
    // anonymous expression -- that way we can free it after executing.

    auto LLJIT = ExitOnErr(LLJITBuilder().create());
    module->setDataLayout(LLJIT->getDataLayout());
    auto TSM = llvm::orc::ThreadSafeModule(std::move(module), std::make_unique<llvm::LLVMContext>());
    ExitOnErr(LLJIT->addIRModule(std::move(TSM)));
    auto IRFunc = ExitOnErr(LLJIT->lookup(func_name));



    // Have to do this each time because we need the JIT pointer
    if(isClassMemberFunction) {
      FP_memberfunc = IRFunc.toPtr<long long (*)(void*, long long)>();
    }
    else {
      FP = IRFunc.toPtr<long long (*)(long long)>();
    }

    SEQ outputs;
    // TODO: Should start at 0 or 1?
    // for (long long input = 0; input < SUBSEQUENCE_LEN; input++)
    // {
    //   outputs.push_back(FP(input));
    // }

    if (start == 0 && length == 0)
    {
      outputs = SEQ(SUBSEQUENCE_LEN);
      int starting_point = 0;
      int i = 0;
      while (i - starting_point < SUBSEQUENCE_LEN)
      {
        long long val;
        if (!USE_TIMEOUT)
        {
          outputs[i - starting_point] = call(i);
        }
        // else if (TimeoutCall(i, FP, val))
        // {
        //   outputs[i - starting_point] = val;
        // }
        else
        {
          std::cout << "timed out (hashing): " << fun_name << "(" << i << ")\n";
          starting_point = i + 1;
        }
        i++;
      }
    }
    else
    {
      for (long long i = start; i < length; i++)
      {
        long long val;
        if (!USE_TIMEOUT)
        {
          outputs.push_back(FP(i));
        }
        // else if (TimeoutCall(i, FP, val))
        // {
        //   outputs.push_back(val);
        // }
        else
        {
          std::cout << "timed out (regular): " << fun_name << "(" << i << ")\n";
          outputs.push_back(std::nullopt);
        }
      }
    }
    return outputs;
  }
};

std::unordered_map<std::string, CandidateFunction> funcs = std::unordered_map<std::string, CandidateFunction>();
*/


// OLL call(long long (*FP_memberfunc)(void*, long long), long long (*FP)(long long), bool hasThis){
//   if(hasThis) {
//     assert(FP_memberfunc);
//     return FP_memberfunc(nullptr, i);
//   }
//   assert(FP);
//   return FP(i);
// }



std::pair<std::string, SEQ> ParseLine(std::string line)
{
    std::pair<std::string, SEQ> result;
    size_t pos = line.find(',');
    if (pos == std::string::npos) {
        // No comma found; treat whole line as name
        result.first = line;
        return result;
    }
    result.first = line.substr(0, pos);
    SEQ numbers;
    size_t start = pos + 1;
    while (start < line.size()) {
        size_t next = line.find(',', start);
        std::string token;
        if (next == std::string::npos) {
            token = line.substr(start);
            start = line.size();
        } else {
            token = line.substr(start, next - start);
            start = next + 1;
        }
        if (!token.empty())
        {
          try
          {
            numbers.push_back(std::stoll(token));
          }
          catch (std::out_of_range const& ex)
          {
              numbers.push_back(std::nullopt);
          }

        }
    }
    result.second = numbers;
    return result;
}

long long hash_sequence(DEF_SEQ seq, long long seed = 0x9e3779b97f4a7c15) {
    long long hash = seed;
    for (long long x : seq) 
    {
        hash ^= x + seed + (hash << 12) + (hash >> 4);
    }
    return hash;
}

/*
long long hash_sequence(DEF_SEQ seq)
{
  return std::accumulate(seq.begin(), seq.end(), 0, std::bit_xor<long long>());
}
*/


DEF_SEQ normalize(DEF_SEQ seq)
{
  long long min = std::accumulate(seq.begin(), seq.end(), 0, [](long long x, long long y) { return std::min(x, y); });
  std::transform(seq.begin(), seq.end(), seq.begin(), [min](long long x) { return x - min; });
  long long gcd = std::accumulate(seq.begin(), seq.end(), 0, [](long long x, long long y) { return std::gcd(x, y); });
  if (gcd != 0)
  {
    std::transform(seq.begin(), seq.end(), seq.begin(), [gcd](long long x) { return x/gcd; });
  }
  return seq;
}


//Returns index of match if found, otherwise -1
//TODO: why aren't we checking against the normalized sequence?
int CheckMatch(SEQ target, DEF_SEQ subsequence)
{
  for (int i = 0; i < target.size(); i++)
  {
    bool found = true;
    for (int j = 0; j < subsequence.size(); j++)
    {
      if (i+j >= target.size() || !target[i+j].has_value() || target[i+j].value() != subsequence[j])
      {
        found = false;
        break;
      }
    }
    if (found)
    {
      return i;
    }
  }
  return -1;
}

std::unordered_set<std::string> FilterMatches(std::unordered_map<std::string, SEQ>& dataset, std::unordered_set<std::string> possibilities, DEF_SEQ seq)
{
  std::unordered_set<std::string> matches;
  for (std::string name : possibilities)
  {
    if (CheckMatch(dataset[name], seq) != -1)
    {
      matches.insert(name);
    }
  }
  return matches;
}

static ExitOnError ExitOnErr;

bool TimeoutCall(long long input, long long (*FP)(long long), long long& output, bool hasThis = false) {
    // int fd[2];
    // if (pipe(fd) != 0) {
    //     std::cerr << "pipe() failed\n";
    //     return false;
    // }
    // pid_t pid = fork();
    // if (pid < 0) {
    //     std::cerr << "fork() failed\n";
    //     return false;
    // }

    // if (pid == 0) {
    //     // Child
    //     close(fd[0]);
    //     if (hasThis)
    //     {
    //       //TODO
    //       // long long val = FP_memberfunc(NULL, input);
    //     }
    //     else
    //     {
    //       long long val = FP(input);
    //     }

    //     write(fd[1], &val, sizeof(val));
    //     close(fd[1]);
    //     _exit(0);
    // } else {
    //     // Parent
    //     close(fd[1]);
    //     struct pollfd pfd;
    //     pfd.fd = fd[0];
    //     pfd.events = POLLIN;
    //     int ret = poll(&pfd, 1, TIMEOUT_MS);
    //     if (ret == 1 && (pfd.revents & POLLIN)) {
    //         // Value ready
    //         ssize_t n = read(fd[0], &output, sizeof(output));
    //         close(fd[0]);
    //         int status;
    //         waitpid(pid, &status, 0); // Clean up child
    //         return n == sizeof(output);
    //     } else {
    //         // Timeout or error
    //         kill(pid, SIGKILL);
    //         waitpid(pid, nullptr, 0); // Cleanup zombie
    //         close(fd[0]);
    //         return false;
    //     }
    // }
    return false;
}

//If start and length are 0, then all returned entries are valid
static SEQ RunFunction(std::unique_ptr<Module> module, std::string fun_name, long long start = 0, long long length = 0, bool hasThis = false)
{
  // Create a ResourceTracker to track JIT'd memory allocated to our
  // anonymous expression -- that way we can free it after executing.

  auto LLJIT = ExitOnErr(LLJITBuilder().create());
  //auto RT = LLJIT->getMainJITDylib().createResourceTracker();

  //std::string targetTriple = LLJIT->getDataLayout().getStringRepresentation();
  //module->setTargetTriple(targetTriple);
  module->setDataLayout(LLJIT->getDataLayout());

  //LLVMContext lcx;

  //auto TSM = ThreadSafeModule(std::make_unique<Module>("sample.ll", lcx), std::make_unique<LLVMContext>());
  //ExitOnErr(LLJIT->addIRModule(RT, std::move(TSM)));

  auto TSM = llvm::orc::ThreadSafeModule(std::move(module), std::make_unique<llvm::LLVMContext>());
  ExitOnErr(LLJIT->addIRModule(std::move(TSM)));

  //InitializeModuleAndPassManager();


  // Search the JIT for the __anon_expr symbol.
  auto IRFunc = ExitOnErr(LLJIT->lookup(fun_name));
  //assert(ExprSymbol && "Function not found");

  // Get the symbol's address and cast it to the right type (takes no
  // arguments, returns a double) so we can call it as a native function.
  long long (*FP_memberfunc)(void*, long long) = nullptr;
  long long (*FP)(long long) = nullptr;
  if (hasThis)
  {
    FP_memberfunc = IRFunc.toPtr<long long (*)(void*, long long)>();
  }
  else
  {
    FP = IRFunc.toPtr<long long (*)(long long)>();
  }
  //fprintf(stderr, "Evaluated to %f\n", FP());

  SEQ outputs;
  // TODO: Should start at 0 or 1?
  /*for (long long input = 0; input < SUBSEQUENCE_LEN; input++)
  {
    outputs.push_back(FP(input));
  }*/


  if (start == 0 && length == 0)
  {
    outputs = SEQ(SUBSEQUENCE_LEN);
    int starting_point = 0;
    int i = 0;
    while (i - starting_point < SUBSEQUENCE_LEN)
    {
      long long val;
      if (!USE_TIMEOUT)
      {
        if (hasThis)
        {
          outputs[i - starting_point] = FP_memberfunc(nullptr, i);
        }
        else
        {
          outputs[i - starting_point] = FP(i);
        }
      }
      else if (TimeoutCall(i, FP, val, hasThis))
      {
        outputs[i - starting_point] = val;
      }
      else
      {
        std::cout << "timed out (hashing): " << fun_name << "(" << i << ")\n";
        starting_point = i + 1;
      }
      i++;
    }
  }
  else
  {
    for (long long i = start; i < length; i++)
    {
      long long val;
      if (!USE_TIMEOUT)
      {
        if(hasThis){
          outputs.push_back(FP_memberfunc(nullptr, i));
        }
        else{
          outputs.push_back(FP(i));
        }
      }
      else if (TimeoutCall(i, FP, val))
      {
        outputs.push_back(val);
      }
      else
      {
        std::cout << "timed out (regular): " << fun_name << "(" << i << ")\n";
        outputs.push_back(std::nullopt);
      }
    }
  }
  return outputs;
}

class SequenceTransform
  {
    public:
      int offset;
      long long num;
      long long den;
      long long b;

      SequenceTransform() {}

      SequenceTransform(int t_offset, long long t_num, long long t_den, long long t_b)  : offset(t_offset), num(t_num), den(t_den), b(t_b) {}

      SequenceTransform(int t_offset, long long resultA, long long resultB, long long targetA, long long targetB) : offset(t_offset)
      {
        //std::cout << "constructor: " << resultA << " " << resultB << " " << targetA << " " << targetB << " " << offset << "\n";
        num = (resultB - resultA);
        den = (targetB - targetA);

        long long gcd = std::gcd(num, den);

        num /= gcd;
        den /= gcd;

        assert(num != 0);
        assert(den != 0);
        b = resultA - ((targetA * num) / den);
      }

      //Special case for constant transform
      SequenceTransform(int t_offset, long long resultA, long long targetA) : offset(t_offset)
      {
        num = 1;
        den = 1;
        b = resultA - targetA;
      }


      //Calculates the transform from the first two elements
      static std::optional<SequenceTransform> GetTransform(int offset, SEQ results, SEQ target)
      {
        if (offset >= 0)
        {
          int firstIndex = 0;
          while (firstIndex < results.size() && firstIndex + offset < target.size() && (!results[firstIndex].has_value() || !target[offset + firstIndex].has_value())) { firstIndex++; }
          int secondIndex = firstIndex + 1;
          while (secondIndex < results.size() && secondIndex + offset < target.size() && (!results[secondIndex].has_value() || !target[offset + secondIndex].has_value())) { secondIndex++; }
          if (secondIndex >= results.size() || secondIndex + offset >= target.size())
          {
            return std::nullopt;
          }

          while(secondIndex < results.size() && secondIndex + offset < target.size() && (!results[secondIndex].has_value() || !target[offset + secondIndex].has_value()) && results[secondIndex].value() == results[firstIndex].value() && target[secondIndex + offset].value() == target[firstIndex + offset].value() ) { secondIndex++; }
          if (secondIndex >= results.size() || secondIndex + offset >= target.size()) // both 0
          {
            return SequenceTransform(offset, results[firstIndex].value(), target[firstIndex + offset].value());
          }
          //No hope of the sequences matching
          else if (results[secondIndex] == results[firstIndex] || target[secondIndex + offset] == target[firstIndex + offset])
          {
            return std::nullopt;
          }


          //std::cout << "positive offset: firstIndex = " << firstIndex << "    secondIndex = " << secondIndex << "\n";

          return SequenceTransform(offset, results[firstIndex].value(), results[secondIndex].value(), target[offset+firstIndex].value(), target[offset + secondIndex].value());
        }
        else
        {
          int abo = -offset;
          int firstIndex = 0;
          while (firstIndex + abo < results.size() && firstIndex < target.size() && (!results[firstIndex + abo].has_value() || !target[firstIndex].has_value())) { firstIndex++; }
          int secondIndex = firstIndex + 1;
          while (secondIndex + abo < results.size() && secondIndex < target.size() && (!results[secondIndex + abo].has_value() || !target[secondIndex].has_value())) { secondIndex++; }

          if (secondIndex + abo >= results.size() || secondIndex >= target.size())
          {
            return std::nullopt;
          }

          while(secondIndex + abo < results.size() && secondIndex < target.size() && (!results[secondIndex+abo].has_value() || !target[secondIndex].has_value()) && results[secondIndex+abo].value() == results[firstIndex+abo].value() && target[secondIndex].value() == target[firstIndex].value() ) { secondIndex++; }
          if (secondIndex + abo >= results.size() || secondIndex >= target.size()) // both 0
          {
            return SequenceTransform(offset, results[firstIndex + abo].value(), target[firstIndex].value());
          }
          //No hope of the sequences matching
          else if (results[secondIndex + abo] == results[firstIndex + abo] || target[secondIndex] == target[firstIndex])
          {
            return std::nullopt;
          }

          //std::cout << "negative offset: firstIndex = " << firstIndex << "    secondIndex = " << secondIndex << "\n";
          return SequenceTransform(offset, results[firstIndex+ abo].value(), results[secondIndex+abo].value(), target[firstIndex].value(), target[secondIndex].value());
        }
      }

      bool Check(SEQ results, SEQ target, int threshold)
      {
        int bad_count = 0;
        int count = 0;
        int abo = -offset;

        for (int i = 0; i < std::min(results.size(), target.size()); i++)
        {
          if (offset >= 0)
          {
            if (i >= results.size() || (offset+i) >= target.size())
            {
              //std::cout << "bad case 1\n";
              return false;
            }
            else if (!results[i].has_value() || !target[offset+i].has_value())
            {
              //std::cout << "bad case 2\n";
              bad_count++;
            }
            else if (results[i].value() != b + ((target[offset + i].value() * num) / den))
            {
              //std::cout << "bad case 3: " << results[i].value() << " " << target[offset + i].value() << " " << *this << "\n";
              return false;
            }
          }
          else
          {
            if ((abo + i) >= results.size() || i >= target.size())
            {
              return false;
            }
            else if (!results[abo+i].has_value() || !target[i].has_value())
            {
              bad_count++;
            }
            else if(results[abo+i].value() != b + ((target[i].value() * num) / den))
            {
              return false;
            }
          }
          count++;
        }
        return count - bad_count >= threshold;
      }
      friend std::ostream &operator<<(std::ostream &Str, SequenceTransform const &v);
  };

  std::ostream & operator<<(std::ostream & Str, SequenceTransform const & st) { 
  // print something from v to str, e.g: Str << v.getX();
  Str << "(" << st.offset << " " << st.num << "/" << st.den << " " << st.b << ")";
  return Str;
}


std::optional<SequenceTransform> FindMatch(SEQ left, SEQ right, int max_offset = -1)
{
  if (max_offset == -1)
  {
    max_offset = std::min(left.size(), right.size());
  }

  int threshold = std::min(2 * SUBSEQUENCE_LEN, std::min((int)left.size(), (int)right.size()));
  bool broke = false;
  for (int offset = 0; offset < max_offset; offset++)
  {
    //Do twice, one for -, one for +

    std::optional<SequenceTransform> pst = SequenceTransform::GetTransform(offset, left, right);
    if (pst.has_value() && pst.value().Check(left, right, threshold))
    {
      return pst;
    }
    std::optional<SequenceTransform> nst = SequenceTransform::GetTransform(-offset, left, right);
    if (nst.has_value() && nst.value().Check(left, right, threshold))
    {
      return nst;
    }
  }
  return std::nullopt;
}


std::optional<SequenceTransform> FullMatch(SEQ target, std::unique_ptr<Module> module, std::string fun_name, bool hasThis)
{
  if (target.size() <= MIN_INTERESTING)
  {
    return std::nullopt;
  }
  int len = std::min(4 * SUBSEQUENCE_LEN, (int)target.size());
  SEQ results = RunFunction(std::move(module), fun_name, 0, len, hasThis);

  //results = from the function
  //target = from the OEIS

  return FindMatch(results, target, std::max(len - std::min(2 * SUBSEQUENCE_LEN, (int)target.size()),MIN_INTERESTING));
}


std::unordered_map<std::string,SequenceTransform> FilterMatches(std::unordered_map<std::string, SEQ>& dataset, std::unordered_set<std::string> possibilities, std::unique_ptr<Module> module, std::string fun_name, bool hasThis)
{
  std::unordered_map<std::string,SequenceTransform> matches;
  for (std::string name : possibilities)
  {
    //std::cout << "Checking " << name << " (" << fun_name << ")\n";
    // TODO: Calling CloneModule seems very inefficient
    std::optional<SequenceTransform> st = FullMatch(dataset[name], llvm::CloneModule(*module), fun_name, hasThis);
    if (st.has_value())
    {
      //std::cout << "Found match!\n";
      matches[name] = st.value();
    }
  }
  return matches;
}

bool isValidCandidateFunction(const llvm::Function* F) {
    using namespace llvm;

    if (!F)
        return false;

    FunctionType* FT = F->getFunctionType();

    // ---- Check return type ----
    Type* retTy = FT->getReturnType();
    if (!retTy->isIntegerTy())
        return false;

    // Exclude boolean return (i1)
    if (retTy->isIntegerTy(1))
        return false;

    unsigned numParams = FT->getNumParams();

    // ---- Case 1: free function with one integer parameter ----
    if (numParams == 1) {
        Type* p0 = FT->getParamType(0);
        if (p0->isIntegerTy() && !p0->isIntegerTy(1))
            return true;
        return false;
    }

    // ---- Case 2: member function with (ptr, int) ----
    if (numParams == 2) {
        Type* p0 = FT->getParamType(0);
        Type* p1 = FT->getParamType(1);

        bool firstIsPtr = p0->isPointerTy();
        bool secondIsInt = p1->isIntegerTy() && !p1->isIntegerTy(1);

        if (!firstIsPtr || !secondIsInt){
          return false;
        }

        // Now confirm it's REALLY a member function by checking mangling
        StringRef name = F->getName();

        // Itanium ABI nested-name pattern: _ZN <stuff> E <args>
        // Starts with _ZN and contains an E before the parameter types.
        if (name.starts_with("_ZN")) {
            // Find the 'E' that ends the nested name
            size_t epos = name.find('E', 3);
            if (epos != StringRef::npos) {
                // If we found it, this is a class member function
                return true;
            }
        }
 
        return false;
    }

    // Anything else is invalid
    return false;
}

void ProcessFile(std::unordered_map<std::string, SEQ>& raw_sequences, std::unordered_map<long long, std::unordered_set<std::string>>& subsequences, std::string filename)
{
  LLVMContext lcx;

  SMDiagnostic err;
  std::unique_ptr<Module> module = parseIRFile(filename, err, lcx);

  for (llvm::Function &fun : *module)
  {
    if (isValidCandidateFunction(&fun))
    {
      DEF_SEQ inputs(SUBSEQUENCE_LEN);
      std::iota(inputs.begin(), inputs.end(), 0);

      bool hasThis = fun.getFunctionType()->getNumParams() > 1;

      SEQ values = RunFunction(llvm::CloneModule(*module), fun.getName().str(),0,0, hasThis);
      //All the entries must have a value by assumption on RunFunction :)
      DEF_SEQ defined_values;
      for (OLL v : values)
      {

        assert(v.has_value());
        defined_values.push_back(v.value());
      }

      //values = RunFunction(llvm::CloneModule(*module), fun.getName().str(), inputs);

      std::unordered_set<std::string> matches = subsequences[hash_sequence(normalize(defined_values))];
      std::unordered_set<std::string> filtered_matches = FilterMatches(raw_sequences, matches, defined_values);
      std::unordered_map<std::string, SequenceTransform> full_matches = FilterMatches(raw_sequences, filtered_matches, llvm::CloneModule(*module), fun.getName().str(), hasThis);


      if (full_matches.size() >= 1)
      {
        std::cout << filename << "," << fun.getName().str();
        for (auto& [name, transform] : full_matches)
        {
          std::cout << "," << name << " " << transform;
        }
        std::cout << "\n";
      }
    }
  }
}

void serialize_subsequence_map(std::unordered_map<long long, std::unordered_set<std::string>> &subsequences, const std::string &filename)
{
  std::ofstream out(filename);
  for (const auto& [key, set] : subsequences) {
      out << key;
      for (const auto& str : set) {
          out << " " << str;
      }
      out << "\n";
  }
  out.close();
}

std::unordered_map<long long, std::unordered_set<std::string>> deserialize_subsequence_map(const std::string& filename) {
    std::unordered_map<long long, std::unordered_set<std::string>> result;
    std::ifstream in(filename);
    std::string line;

    while (std::getline(in, line)) {
        std::istringstream iss(line);
        long long key;
        iss >> key;
        std::string value;
        while (iss >> value) {
            result[key].insert(value);
        }
    }

    in.close();
    return result;
}

std::unordered_map<long long, std::unordered_set<std::string>> generate_subsequence_map(const std::string& filename, std::unordered_map<std::string, SEQ> &raw_sequences){
  std::unordered_map<long long, std::unordered_set<std::string>> subsequences;
  for (auto& [name, sequence] : raw_sequences)
  {
    //std::cout << name << "\n";
    for (int i = 0; i < sequence.size() - (SUBSEQUENCE_LEN - 1); i++)
    {
      SEQ subvector(sequence.begin() + i, sequence.begin() + i + SUBSEQUENCE_LEN);
      DEF_SEQ def_subvector;
      int last_undef = -1;
      for (int j = 0; j < SUBSEQUENCE_LEN; j++)
      {
        //std::cout << " --> j = " << j << "\n";
        if (!subvector[j].has_value())
        {
          last_undef = j;
        }
        else
        {
          def_subvector.push_back(subvector[j].value());
        }
      }
      if (last_undef != -1)
      {
        i += last_undef;
        continue;
      }
      // + "." + std::to_string(i)
      subsequences[hash_sequence(normalize(def_subvector))].insert(name);
    }
  }

  serialize_subsequence_map(subsequences,filename);

  return subsequences;
}

// other includes...
void initializeLLVM() {
  llvm::InitializeNativeTarget();
  llvm::InitializeNativeTargetAsmPrinter();
  llvm::InitializeNativeTargetAsmParser();
}

void DumpClasses(const std::string &filename, std::unordered_map<std::string, std::unordered_set<std::string>> eq_classes) 
{
    std::ofstream out(filename);
    if (!out) {
        throw std::runtime_error("Failed to open output file");
    }

    for (const auto& [representative, eq_class] : eq_classes) 
    {
        out << representative;
        for (const auto& seq : eq_class) 
        {
            out << "," << seq;
        }
        out << "\n";
    }
}

std::unordered_map<long long, std::unordered_set<std::string>> importOrCreateSubsequenceMap(std::unordered_map<std::string, SEQ> &raw_sequences){
  if (std::filesystem::exists(HASHED_SEQUENCE_FILENAME)) {
    return deserialize_subsequence_map(HASHED_SEQUENCE_FILENAME);
  } 
  return generate_subsequence_map(HASHED_SEQUENCE_FILENAME, raw_sequences);
}

std::unordered_map<std::string, SEQ> importRawSequences(std::string seq_filename) {
  std::ifstream infile(seq_filename);
  std::string line;
  std::unordered_map<std::string, SEQ> raw_sequences;
  while (std::getline(infile, line)) {
      raw_sequences.insert(ParseLine(line));
  }
  return raw_sequences;
}

void generateEquivalenceClasses(std::unordered_map<std::string, SEQ>& raw_sequences, std::unordered_map<long long, std::unordered_set<std::string>>& subsequences, std::string output_file){
    std::unordered_map<std::string, std::unordered_set<std::string>> eq_classes;
    eq_classes.insert({"BAD", {}});

    std::cout << "Size of subsequences map: " << subsequences.size() << "\n";
    int nn = 0;

    for (const auto& [name, sequence] : raw_sequences) 
    {
      if (nn > 0 && nn % 1000 == 0)
      {
        std::cout << "Processed " << nn << " hashes\n";
        //break;
      }
      //SEQ subvector(sequence.begin(), sequence.begin() + SUBSEQUENCE_LEN);
      DEF_SEQ def_subseq;
      int i = 0;
      while (def_subseq.size() < SUBSEQUENCE_LEN && i < sequence.size())
      {
        if (sequence[i].has_value())
        {
          def_subseq.push_back(sequence[i].value());
        }
        else
        {
          def_subseq.clear();
        }
        i++;
      }

      if (def_subseq.size() < SUBSEQUENCE_LEN)
      {
        eq_classes["BAD"].insert(name);
      }
      else
      {
        std::unordered_set<std::string> matches = subsequences[hash_sequence(normalize(def_subseq))];
        bool found = false;
        for (std::string m : matches)
        {
          if (eq_classes.count(m) && FindMatch(raw_sequences[name], raw_sequences[m]))
          {
              found = true;
              eq_classes[m].insert(name);
              break;
          }
        }
        if (!found)
        {
          eq_classes[name].insert(name);
        }
      }
      nn++;
    }
    std::cout << "Writing classes\n";
    DumpClasses(output_file, eq_classes);
}

int main(int argc, char* argv[])
{
  initializeLLVM();

  std::optional<std::string> seq_filename_opt = getFlagValue(argc, argv, "-s");
  if (!seq_filename_opt)
  {
    std::cout << "Must provide sequences with -s";
    return 1;
  }
  std::unordered_map<std::string, SEQ> raw_sequences = importRawSequences(seq_filename_opt.value());

  std::unordered_map<long long, std::unordered_set<std::string>> subsequences = importOrCreateSubsequenceMap(raw_sequences);

  std::optional<std::string> ir_filepath = getFlagValue(argc, argv, "-f");
  std::optional<std::string> eq_class_filepath = getFlagValue(argc, argv, "-e");
  if (ir_filepath)
  {
    ProcessFile(raw_sequences, subsequences, ir_filepath.value());
  }
  else if (eq_class_filepath)
  {
    generateEquivalenceClasses(raw_sequences, subsequences, eq_class_filepath.value());
  }
  else
  {
    std::cout << "No valid flags provided.\n";
    return 1;
  }  
}