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
#include "llvm/IR/DebugInfoMetadata.h"
#include "llvm/Support/raw_ostream.h"
#include "llvm/IRReader/IRReader.h"
#include "llvm/Support/SourceMgr.h"
#include "llvm/IR/CFG.h"
#include "llvm/ExecutionEngine/Orc/LLJIT.h"
#include "llvm/ExecutionEngine/Orc/ThreadSafeModule.h"
#include "llvm/ExecutionEngine/Orc/ExecutionUtils.h"
#include "llvm/Support/Error.h"
#include "llvm/Support/TargetSelect.h"
#include <llvm/Transforms/Utils/Cloning.h>
#include "llvm/Analysis/ValueTracking.h"
#include "llvm/Analysis/CallGraph.h"
#include "llvm/ADT/SCCIterator.h"
#include "llvm/Config/llvm-config.h"
#include "llvm/IR/DebugInfo.h"
#include "llvm/BinaryFormat/Dwarf.h"
#include "llvm/IR/InstIterator.h"
#include "llvm/IR/IntrinsicInst.h"
#include "llvm/IR/Operator.h"
#include "llvm/Transforms/Utils/Local.h"
#include "llvm/Demangle/Demangle.h"


//#include <cvc5/cvc5.h>
//#include <cvc5/cvc5_parser.h>


#include <algorithm>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <numeric>
#include <utility>
#include <climits>
#include <string>
#include <optional>
#include <unordered_set>
#include <unordered_map>
#include <vector>
#include <cstdint>
#include <unistd.h>
#include <sys/wait.h>
#include <sys/types.h>
#include <signal.h>
#include <poll.h>
#include <malloc.h>
#include <sys/mman.h>
#include <cstring>
#include <atomic>
#include <functional>
#include <map>
#include <thread>
#include <set>
#include <csetjmp>
#include <iomanip>
#include <chrono>
#include <sstream>

// An 8-byte stand-in for std::optional<long long>. A loaded OEIS database is ~12M terms, so
// the padding alone was 185MB of the 240MB resident set. A sentinel halves
// that and lets the on-disk format be a plain int64 array that loads by bulk
// memcpy, with no per-term branch.
//
// INT64_MIN is the sentinel. A genuine OEIS term of exactly -9223372036854775808
// would therefore read as a gap; that is the same outcome it had before (it is
// one below the range std::from_chars accepts for a positive-signed parse in
// practice, and such a term is vanishingly rare), and a wrong gap only ever
// costs a match, never creates a false one.
struct OptI64
{
  static constexpr long long NONE = INT64_MIN;
  long long v = NONE;

  constexpr OptI64() = default;
  constexpr OptI64(long long x) : v(x) {}
  constexpr OptI64(std::nullopt_t) : v(NONE) {}

  constexpr bool has_value() const { return v != NONE; }
  constexpr long long value() const { return v; }
  constexpr long long operator*() const { return v; }
  constexpr explicit operator bool() const { return has_value(); }

  constexpr bool operator==(const OptI64 &o) const { return v == o.v; }
  constexpr bool operator!=(const OptI64 &o) const { return v != o.v; }
  constexpr bool operator==(std::nullopt_t) const { return !has_value(); }
  constexpr bool operator!=(std::nullopt_t) const { return has_value(); }
};
static_assert(sizeof(OptI64) == 8, "OptI64 must stay 8 bytes to be worth it");

#define OLL OptI64
#define SEQ std::vector<OLL>
#define DEF_SEQ std::vector<long long>
#define SUBSEQUENCE_LEN 6   // a match must agree on 2x this many terms (fewer
                            // only when one of the sequences is shorter)
#define MIN_INTERESTING 2
#ifndef GAUSS_UNFILTERED
#define GAUSS_UNFILTERED 0   // see the region filters in ProcessFileForRegions
#endif

using namespace llvm;
using namespace llvm::orc;

static ExitOnError ExitOnErr;

// ── STATISTICS ─────────────────────────────────────────────────────────────
// OEIS_STATS=<prefix> writes <prefix>.phases.tsv (per module: phase times,
// memory, counts, environment; key/value lines) and <prefix>.regions.tsv
// (one row per candidate region, whatever became of it). See writeStats.

static double nowSeconds()
{
  return std::chrono::duration<double>(std::chrono::steady_clock::now().time_since_epoch()).count();
}

// a /proc/self/status figure (VmRSS: resident now; VmHWM: peak resident), MB
static double procStatusMB(const char *key)
{
  std::ifstream f("/proc/self/status");
  for (std::string l; std::getline(f, l);)
    if (!l.rfind(key, 0))
      return atof(l.c_str() + strlen(key) + 1) / 1024.0;
  return -1;
}

static double g_dbLoadSeconds = 0, g_metaLoadSeconds = 0;

class SequenceTransform
  {
    public:
      int offset;
      long long num;
      long long den;
      long long b;

      // The transform through two points, or nothing if num, den or b does not
      // fit in 64 bits. Computed in 128 bits: sampled values (hashes, PRNG
      // state) are often near the 64-bit limits, and the old 64-bit version
      // wrapped -- or trapped in idiv on LLONG_MIN / -1, killing the run.
      static std::optional<SequenceTransform> Through(int t_offset, long long resultA, long long resultB, long long targetA, long long targetB)
      {
        __int128 n = (__int128)resultB - resultA;
        __int128 d = (__int128)targetB - targetA;
        if (!fits(n) || !fits(d) || n == LLONG_MIN || d == LLONG_MIN)
          return std::nullopt;
        long long gcd = std::gcd((long long)n, (long long)d);
        n /= gcd;
        d /= gcd;
        assert(n != 0);
        assert(d != 0);
        __int128 b = resultA - ((__int128)targetA * n) / d;
        if (!fits(b))
          return std::nullopt;
        SequenceTransform t(t_offset, 0, 0);
        t.num = (long long)n;
        t.den = (long long)d;
        t.b = (long long)b;
        return t;
      }

      static bool fits(__int128 x) { return x >= LLONG_MIN && x <= LLONG_MAX; }

      // b + target*num/den without overflow (b, num, den fit in 64 bits, so
      // the product fits in 127 and the quotient cannot trap)
      __int128 apply(long long target) const
      {
        return b + ((__int128)target * num) / den;
      }

      //Special case for constant transform
      SequenceTransform(int t_offset, long long resultA, long long targetA) : offset(t_offset)
      {
        num = 1;
        den = 1;
        b = resultA - targetA;
      }


      //Calculates the transform from the first two elements
      static std::optional<SequenceTransform> GetTransform(int offset, const SEQ& left, const SEQ& right)
      {
        //Search for negative offsets in reverse
        if (offset < 0)
        {
          std::optional<SequenceTransform> res =  GetTransform(-offset, right, left);
          //Flip the offset back again before returning
          if (res.has_value())
          {
            res->offset = offset;
          }
          return res;
        }


        int firstIndex = 0;
        //Find first defined value in left and right with the appropriate offset
        while (firstIndex < left.size() && firstIndex + offset < right.size() && (!left[firstIndex].has_value() || !right[offset + firstIndex].has_value())) { firstIndex++; }
        int secondIndex = firstIndex + 1;
        //Find the next defined value
        while (secondIndex < left.size() && secondIndex + offset < right.size() && (!left[secondIndex].has_value() || !right[offset + secondIndex].has_value())) { secondIndex++; }
        //If firstIndex was out of bounds, secondIndex is too
        if (secondIndex >= left.size() || secondIndex + offset >= right.size())
        {
          return std::nullopt;
        }


        //Make sure that secondIndex points to a different value than firstIndex in both sequences
        while ( secondIndex < left.size() && 
                secondIndex + offset < right.size() && 
                ((!left[secondIndex].has_value() || !right[offset + secondIndex].has_value()) ||
                left[secondIndex].value() == left[firstIndex].value() ||
                right[secondIndex + offset].value() == right[firstIndex + offset].value())) 
        { secondIndex++; }
        

        if (secondIndex >= left.size() || secondIndex + offset >= right.size()) // both 0
        {
          if (!fits((__int128)left[firstIndex].value() - right[firstIndex + offset].value()))
            return std::nullopt;
          return SequenceTransform(offset, left[firstIndex].value(), right[firstIndex + offset].value());
        }
        //No hope of the sequences matching
        else if (left[secondIndex] == left[firstIndex] || right[secondIndex + offset] == right[firstIndex + offset])
        {
          return std::nullopt;
        }



        return Through(offset, left[firstIndex].value(), left[secondIndex].value(), right[offset+firstIndex].value(), right[offset + secondIndex].value());
      
      }

      bool Check(const SEQ& results, const SEQ& target, int threshold)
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
              break;
            }
            else if (!results[i].has_value() || !target[offset+i].has_value())
            {
              bad_count++;
            }
            else if (results[i].value() != apply(target[offset + i].value()))
            {
              return false;
            }
          }
          else
          {
            if ((abo + i) >= results.size() || i >= target.size())
            {
              break;
            }
            else if (!results[abo+i].has_value() || !target[i].has_value())
            {
              bad_count++;
            }
            else if (results[abo+i].value() != apply(target[i].value()))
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

// Extracts the numeric part of an OEIS ID like "A000027" -> 27, so IDs can
// be compared by sequence number rather than lexicographically.
long long OeisNumber(const std::string& id)
{
  size_t i = 0;
  while (i < id.size() && (id[i] < '0' || id[i] > '9')) { i++; }
  if (i == id.size()) { return LLONG_MAX; }
  try { return std::stoll(id.substr(i)); }
  catch (...) { return LLONG_MAX; }
}

// Ranks matches so the "simplest"/most plausible ones sort first: no
// offset beats any offset; among offsets, smaller magnitude is better; an
// exact 1:1 scale (num == den, i.e. no multiplier) beats any other ratio;
// among scaled ratios, a simpler (smaller) fraction is better; a smaller
// additive constant is better; and, as a last-resort tie-breaker, a lower
// OEIS sequence number is preferred (e.g. A000027 over A161680) since
// earlier-catalogued sequences tend to be the more fundamental/likely ones.
bool IsBetterMatch(const std::pair<std::string, SequenceTransform>& a,
                    const std::pair<std::string, SequenceTransform>& b)
{
  auto key = [](const SequenceTransform& t) {
    return std::make_tuple(
      t.offset != 0,
      std::abs(t.offset),
      t.num != t.den,
      std::abs(t.num) + std::abs(t.den),
      std::abs(t.b));
  };

  auto ka = key(a.second);
  auto kb = key(b.second);
  if (ka != kb) { return ka < kb; }
  return OeisNumber(a.first) < OeisNumber(b.first);
}


std::optional<SequenceTransform> FindMatch(const SEQ& left, const SEQ& right, int max_offset)
{
  int threshold = std::min(2 * SUBSEQUENCE_LEN, std::min((int)left.size(), (int)right.size()));

  std::optional<SequenceTransform> zst = SequenceTransform::GetTransform(0, left, right);

  if (zst.has_value() && zst.value().Check(left, right, threshold))
  {
    return zst;
  }

  for (int offset = 1; offset < max_offset; offset++)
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

// Minimum DEFINED terms a database entry must have before it can be matched.
// Below this the agreement is not evidence: with 300k+ candidates, something
// always fits a handful of points.
#define MIN_MATCH_TERMS 12

struct SeqMeta
{
  std::string desc;
};

// Metadata (descriptions and formulas) lives in its own TAB-separated file,
// sequence_meta.tsv, beside the binary sequence database; see
// tools/oeis_db/generate_oeis_db.py. Only the description is used.
std::unordered_map<std::string, SeqMeta> importSequenceMeta(const std::string &filename)
{
  std::unordered_map<std::string, SeqMeta> meta;
  std::ifstream in(filename);
  if (!in)
  {
    std::cout << filename << " does not exist.\n"
              << "Cannot load the sequence metadata; build it with `make db`.\n";
    exit(1);
  }
  std::string line;
  while (std::getline(in, line))
  {
    if (line.empty() || line[0] == '#')
      continue;
    size_t t1 = line.find('\t');
    if (t1 == std::string::npos)
      continue;
    size_t t2 = line.find('\t', t1 + 1);
    SeqMeta m;
    std::string id = line.substr(0, t1);
    m.desc = line.substr(t1 + 1, (t2 == std::string::npos ? line.size() : t2) - t1 - 1);
    meta[id] = m;
  }
  return meta;
}

// A constant or arithmetic sequence matches hundreds of OEIS entries; reporting
// it buries the interesting matches in noise for no gain.
bool isDegenerateSequence(const SEQ &s)
{
  DEF_SEQ v;
  for (const OLL &x : s)
    if (x.has_value())
      v.push_back(*x);
  if (v.size() < 3)
    return true;
  bool allSame = true;
  for (size_t i = 1; i < v.size(); i++)
    if (v[i] != v[0])
      allSame = false;
  if (allSame)
    return true;
  long long d = v[1] - v[0];
  bool arithmetic = true;
  for (size_t i = 2; i < v.size(); i++)
    if (v[i] - v[i - 1] != d)
      arithmetic = false;
  if (arithmetic)
    return true;

  // Everything below was added after a full sweep of the benchmark set showed
  // the OEIS half of the results was dominated by coincidence. Rejecting only
  // constant and arithmetic sequences was far too weak: a variable sampling as
  // 0,1,1,1,1,... matched A057427 ("1 if n>0") 24 times, 0,1,2,3,4,4,4,4...
  // matched A158411 ("maximum number of colors required to paint a map having n
  // regions") 9 times, and 0,0,1,2,3,4,5,6 matched A172275
  // ("floor(n*(sqrt(13)-sqrt(7)))") 7 times. A database of 381k sequences will
  // always contain SOMETHING that fits a short, flat or low-entropy sample, and
  // naming it in a prompt is worse than saying nothing -- it invites the model
  // to write an invariant justified by a coincidence.
  //
  // Three further shapes are therefore rejected. Each is a statement about
  // information content, not about the sequence being uninteresting: a sample
  // this flat cannot distinguish between the many database entries that fit it.

  // (1) Too few distinct values to identify anything.
  std::unordered_set<long long> distinct(v.begin(), v.end());
  if (distinct.size() < 4)
    return true;

  // (2) Eventually constant: the second half never changes. Saturating
  //     counters and flags land here.
  bool tail_constant = true;
  for (size_t i = v.size() / 2 + 1; i < v.size(); i++)
    if (v[i] != v[v.size() / 2])
      tail_constant = false;
  if (tail_constant)
    return true;

  // (3) Arithmetic once a short prefix is dropped. A172275
  //     ("floor(n*(sqrt(13)-sqrt(7)))") was matched 7 times against samples of
  //     the form 0,0,1,2,3,4,5,6 -- a counter with one repeated term at the
  //     front. It survives the plain arithmetic test above because of that one
  //     term, but it carries no more information than a counter does, and the
  //     database will always contain some exotic-looking entry that fits it.
  for (size_t skip = 1; skip <= 2 && v.size() > skip + 3; skip++)
  {
    long long d2 = v[skip + 1] - v[skip];
    bool arith_tail = true;
    for (size_t i = skip + 2; i < v.size(); i++)
      if (v[i] - v[i - 1] != d2)
        arith_tail = false;
    if (arith_tail)
      return true;
  }

  // (4) Periodic with a short period -- parity and small cycles.
  for (size_t period = 1; period <= 3 && period * 3 <= v.size(); period++)
  {
    bool periodic = true;
    for (size_t i = period; i < v.size(); i++)
      if (v[i] != v[i - period])
        periodic = false;
    if (periodic)
      return true;
  }
  return false;
}

// The closed forms a sample can be recognised as without the database:
// constant, arithmetic (a + d*n) and periodic. Each matches hundreds of OEIS
// entries up to the matcher's affine rescale, so naming one of them says
// nothing; the formula itself is the answer. Returns it ("f(n) = 3*n + 1"),
// or nothing. Undefined samples (inputs that crashed or hung) are skipped:
// the form must hold at every defined n.
std::optional<std::string> closedFormOf(const SEQ &s)
{
  std::vector<std::pair<long long, long long>> pts;   // (n, f(n))
  for (size_t i = 0; i < s.size(); i++)
    if (s[i].has_value())
      pts.emplace_back((long long)i, *s[i]);
  if (pts.size() < 3)
    return std::nullopt;

  auto num = [](__int128 x) {
    std::string out;
    bool neg = x < 0;
    unsigned __int128 u = neg ? -(unsigned __int128)x : (unsigned __int128)x;
    do { out.insert(out.begin(), char('0' + (int)(u % 10))); u /= 10; } while (u);
    return neg ? "-" + out : out;
  };

  // constant
  bool constant = true;
  for (auto &[n, v] : pts)
    constant &= v == pts[0].second;
  if (constant)
    return "f(n) = " + num(pts[0].second);

  // arithmetic: d from the first two defined points, then checked everywhere
  __int128 dv = (__int128)pts[1].second - pts[0].second, dn = pts[1].first - pts[0].first;
  if (dv % dn == 0)
  {
    __int128 d = dv / dn, a = (__int128)pts[0].second - d * pts[0].first;
    bool arithmetic = true;
    for (auto &[n, v] : pts)
      arithmetic &= a + d * n == v;
    if (arithmetic)
    {
      std::string f = "f(n) = " + (d == 1 ? std::string("n") : d == -1 ? std::string("-n")
                                                                       : num(d) + "*n");
      if (a != 0)
        f += (a > 0 ? " + " : " - ") + num(a < 0 ? -a : a);
      return f;
    }
  }

  // periodic: the shortest period that repeats at least three times in the
  // sample, with every residue class seen at least twice
  for (size_t p = 2; p * 3 <= s.size(); p++)
  {
    std::vector<OLL> cls(p);
    std::vector<int> seen(p, 0);
    bool periodic = true;
    for (auto &[n, v] : pts)
    {
      OLL &c = cls[n % p];
      if (c.has_value() && *c != v)
        periodic = false;
      c = v;
      seen[n % p]++;
    }
    for (size_t r = 0; r < p && periodic; r++)
      periodic = seen[r] >= 2;
    if (!periodic)
      continue;
    std::string f = "f(n) = (";
    for (size_t r = 0; r < p; r++)
      f += (r ? ", " : "") + num(*cls[r]);
    return f + ")[n mod " + std::to_string(p) + "]";
  }
  return std::nullopt;
}

// ═══════════════════════════════════════════════════════════════════════════
//  REGIONS — int->int pieces of the program, not just whole functions.
//
//  Looking only at functions whose SIGNATURE is int->int misses most of them:
//  integer sequences in real code are computed somewhere inside larger code --
//  a loop in main() whose bound came from scanf, a running total kept by a
//  recursive helper through a pointer, a method accumulating into a field --
//  and never get a signature of their own. They are found by dataflow over
//  SOURCE variables on an interprocedural control-flow graph:
//
//   * Variables. Every C/C++ local lives in an entry-block alloca, read by
//     `load`, written by `store`, and named by its debug declaration. A struct,
//     class or small array local is an object with one variable per scalar
//     field (`c.total`, `a[2]`). Liveness over these is liveness over the
//     source variables themselves, so every result is stated in terms of the
//     source. Blocks are split after each assignment and around each call, so
//     region boundaries fall between statements and every call is a node of
//     its own.
//
//   * Optimised code. A function clang optimised (anything without `optnone`)
//     is first brought back to that shape: each parameter is spilled to a
//     slot, and each SSA value used outside its block (phis included) is
//     demoted to a slot -- LLVM's own reg2mem -- named after the source
//     variable its debug records say it holds. A value with no source name is
//     still usable, reported by the line that computes it (`value@12`).
//
//   * Output calls. printf/puts/putchar/fprintf/... and C++ `std::ostream`
//     insertions (`std::cout << x << std::endl`) are ignored, together with
//     whatever only feeds them (the load of `stdout`, the argument
//     expressions): they neither block a region nor appear in its extracted
//     code. What they print still counts as a use, so a printed variable is
//     live, i.e. a possible output.
//
//   * The graph. Rooted at each function, callees are copied once per call
//     site, down to OEIS_REGION_DEPTH levels (default 2): a call node is
//     followed by its callee's copy, whose `ret`s lead back to the node after
//     the call. Every copy has exactly one caller, so there are no impossible
//     call/return paths, and a pointer parameter -- `this` included -- can be
//     followed to the caller object it points at on that call path
//     (`walk(n, &acc)` makes the callee's `*p` the caller's `acc`;
//     `c.sumTo(n)` makes the method's `this->total` the caller's `c.total`). A
//     function pointer passed or assigned once is followed the same way. When
//     a function is itself the root, what its pointer parameters point at gets
//     a stand-in object, so a method's fields can be its inputs and outputs
//     (`this->total = f(n)`, a getter's `s = f(this->n)`). A call below the
//     depth limit -- including the next level of a recursion -- stays one
//     opaque node, allowed only when a summary shows it touches nothing but its
//     own stack, read-only globals, and what its pointer parameters point at.
//
//   * Regions. A region is a set of nodes with one entry E and one exit X:
//     control enters only at E and leaves only to X. It may start in a callee
//     and end in its caller, start in a caller and end inside a callee, or pass
//     through several levels of a recursion. It may not cut an expression in
//     half (an SSA temporary crossing its boundary), touch memory it cannot
//     name as a variable, or have side effects other than output. And it must
//     do something worth recognising once its calls are inlined: contain a
//     loop, involve a recursive function, or call one that may iterate. Code
//     that is straight-line after inlining is skipped, whether it sits in one
//     function or is spread over several (OEIS_REGION_ALLOW_INTERPROC=1 admits
//     the second kind, OEIS_REGION_ALLOW_LINEAR=1 both). Each report says
//     which reason applied (see regionKind).
//
//   * Inputs and outputs. An output is an int variable the region assigns that
//     is live at X, in a frame still on the stack there. For each output, its
//     inputs are the variables live at E under STRONG liveness with respect to
//     that output alone: a use counts only if it feeds a store to a live
//     variable, a branch, or a value that does. Pointer variables whose target
//     is fixed by the call path are part of the frame structure, not inputs.
//     An output with exactly one int input is an int->int function embedded in
//     the program. (OEIS_REGION_STRICT=1 instead requires a single live-out
//     variable overall, with plain liveness for the inputs.)
//
//   * Extraction. Each (region, output) becomes `i64 @__oeis_region_N(i64)`
//     over private copies of every function whose frame the region touches.
//     The frames that must already be on the stack at E are rebuilt by
//     "resuming" each copy: it seeds its variables (the argument into the input
//     variable, pointer variables with the address they hold on this call path,
//     zero elsewhere) and jumps straight to E, or to the call leading to the
//     next frame down. On reaching X, the output variable goes to a host
//     callback that longjmps out of however many frames are live. The copies
//     are JIT'd, sampled at 0..23 in a forked child (a region runs on inputs
//     the program may never give it, so it can crash or diverge), and matched
//     against every database sequence with FindMatch.
//
//  Best with debug info (clang -g), at any optimisation level. Without -g,
//  variables are named from their IR names (when clang kept them) and no
//  source lines are reported.
// ═══════════════════════════════════════════════════════════════════════════

#define REGION_SAMPLE_LEN (4 * SUBSEQUENCE_LEN)   // f(0..23)
#define REGION_SAMPLE_TIMEOUT_MS 500   // per input value
#define REGION_MAX_FAILURES 4          // crashed/hung inputs before giving up
#define REGION_DEFAULT_DEPTH 2         // levels of callee copies below each root
#define REGION_MAX_FUNC_BLOCKS 600     // larger root functions are skipped
#define REGION_MAX_GRAPH_NODES 3000    // per root; further calls stay opaque
#define REGION_MAX_NODES 400           // per region
#define REGION_MAX_EXIT_WALK 64        // post-dominators tried as exits per entry
#define REGION_MAX_FIELDS 64           // scalar fields tracked per object
#define REGION_MAX_ARRAY 16            // arrays up to this many elements are split
#define REGION_SNIPPET_LINES 12

// One scalar the analysis tracks: a C variable, one field or element of a
// local object, or (in optimised code) an SSA value given a stack slot.
struct RegionVar
{
  unsigned obj = 0;         // the object it is part of (FnInfo::objs)
  uint64_t offset = 0;      // byte offset within that object
  Type *type = nullptr;
  std::string name;
  bool isSource = false;    // names something in the source
  bool isValue = false;     // an optimised-code value with no source name
  bool isRetval = false;    // the `return` slot
  bool isInt = false;       // integer, and not bool
  bool isUnsigned = false;
};

// Storage the analysis can name: a local (scalar, struct, class or small
// array), or a stand-in for what a pointer parameter (e.g. `this`) points at,
// used when the function is the root of the graph.
struct RegionObj
{
  AllocaInst *slot = nullptr;    // nullptr: a stand-in
  int param = -1;                // the pointer parameter, for a stand-in
  uint64_t size = 0;
  unsigned first = 0, count = 0; // its variables in FnInfo::vars
  bool escaped = false;          // address taken: may be read through a pointer
};

using GlobalSet = std::unordered_set<const GlobalVariable *>;

// ── MEMORY ─────────────────────────────────────────────────────────────────

// True when nothing ever writes V's memory: every use is a load, possibly
// through address arithmetic.
static bool onlyLoaded(const Value *V, unsigned depth = 0)
{
  if (depth > 8)
    return false;
  for (const User *U : V->users())
  {
    if (auto *L = dyn_cast<LoadInst>(U))
    {
      if (L->isVolatile())
        return false;
    }
    else if (isa<GEPOperator>(U) || isa<BitCastOperator>(U) ||
             isa<AddrSpaceCastOperator>(U))
    {
      if (!onlyLoaded(U, depth + 1))
        return false;
    }
    else
      return false;
  }
  return true;
}

// Globals a region may read without them counting as an input. -O0 marks only
// string literals and `const` tables constant; a `static int table[]` that is
// only ever read is just as fixed.
static GlobalSet readOnlyGlobals(Module &M)
{
  GlobalSet ro;
  for (GlobalVariable &G : M.globals())
    if (G.hasDefinitiveInitializer() && (G.isConstant() || onlyLoaded(&G)))
      ro.insert(&G);
  return ro;
}

static bool isReadOnlyMem(const Value *P, const GlobalSet &ro)
{
  auto *G = dyn_cast<GlobalVariable>(getUnderlyingObject(P, 12));
  return G && ro.count(G);
}

static bool isOwnAlloca(const Value *P, const Function &F)
{
  auto *A = dyn_cast<AllocaInst>(getUnderlyingObject(P, 12));
  return A && A->getFunction() == &F;
}

// P minus a constant byte offset: the base pointer, and the offset (false if
// it is negative).
static const Value *splitOffset(const Value *P, const DataLayout &DL, uint64_t &off)
{
  if (!P->getType()->isPointerTy())
    return nullptr;
  APInt o(DL.getIndexTypeSizeInBits(P->getType()), 0);
  const Value *base = P->stripAndAccumulateConstantOffsets(DL, o, /*AllowNonInbounds=*/true);
  if (o.isNegative())
    return nullptr;
  off = o.getZExtValue();
  return base;
}

// Library functions that only compute on their arguments.
static const std::unordered_set<std::string> PURE_LIBCALLS = {
    "abs", "labs", "llabs", "imaxabs", "sqrt", "sqrtf", "sqrtl", "cbrt",
    "pow", "powf", "powl", "exp", "exp2", "log", "logf", "log2", "log10",
    "floor", "floorf", "ceil", "ceilf", "round", "roundf", "trunc", "truncf",
    "rint", "nearbyint", "lround", "llround", "lrint", "llrint", "fabs",
    "fabsf", "fmod", "fmin", "fmax", "hypot", "sin", "cos", "tan", "atan",
    "atan2"};

static bool isPureDeclaration(const Function *F)
{
  return PURE_LIBCALLS.count(F->getName().str()) || F->doesNotAccessMemory();
}

// Library functions whose only effect is output.
static const std::unordered_set<std::string> OUTPUT_LIBCALLS = {
    "printf", "puts", "putchar", "fprintf", "fputs", "fputc", "putc", "fwrite",
    "fflush", "vprintf", "vfprintf", "dprintf", "perror", "putchar_unlocked",
    "putc_unlocked", "fputc_unlocked", "fputs_unlocked", "fwrite_unlocked",
    "__printf_chk", "__fprintf_chk", "__vprintf_chk", "__vfprintf_chk",
    "__dprintf_chk"};

static bool isOutputFunction(const Function *F)
{
  StringRef n = F->getName();
  if (OUTPUT_LIBCALLS.count(n.str()))
    return true;
  if (!n.starts_with("_Z"))
    return false;
  // std::ostream insertion: operator<<, std::endl, flush, put, write (the
  // demangler spells members of std::basic_ostream<char> as std::ostream::)
  std::string d = demangle(n.str());
  if (d.find("ostream") == std::string::npos)
    return false;
  for (const char *k : {"operator<<", "std::endl", "std::flush", "::put(", "::write(", "::flush()"})
    if (d.find(k) != std::string::npos)
      return true;
  return false;
}

// Intrinsics with no effect on what the program computes.
static bool isNoOpIntrinsic(const Function *F)
{
  switch (F->getIntrinsicID())
  {
  case Intrinsic::lifetime_start:
  case Intrinsic::lifetime_end:
  case Intrinsic::assume:
  case Intrinsic::experimental_noalias_scope_decl:
  case Intrinsic::sideeffect:
  case Intrinsic::pseudoprobe:
  case Intrinsic::donothing:
    return true;
  default:
    return false;
  }
}

// ── VARIABLES ──────────────────────────────────────────────────────────────

// The source variable an alloca is: its dbg.declare, or -- in optimised code
// with assignment tracking -- the variable its dbg.assign markers describe.
static DILocalVariable *declaredVariable(AllocaInst *AI)
{
  for (DbgDeclareInst *D : findDbgDeclares(AI))
    return D->getVariable();
  for (DbgAssignIntrinsic *D : at::getAssignmentMarkers(AI))
    return D->getVariable();
#if LLVM_VERSION_MAJOR >= 19
  for (DbgVariableRecord *D : findDVRDeclares(AI))
    return D->getVariable();
  for (DbgVariableRecord *D : at::getDVRAssignmentMarkers(AI))
    return D->getVariable();
#endif
  return nullptr;
}

// A source variable a value holds -- or, for a struct optimised into
// separate values, the byte offset of the field it holds (`frag`).
struct DbgVar
{
  DILocalVariable *var = nullptr;
  int64_t frag = -1;               // -1: the whole variable
};

// The source variable each value holds, per its dbg.value records.
static DenseMap<const Value *, DbgVar> dbgValueVars(Function &F)
{
  DenseMap<const Value *, DbgVar> vars;
  auto note = [&vars](auto ops, DILocalVariable *V, const DIExpression *E) {
    int64_t frag = -1;
    if (E)
      if (auto fi = E->getFragmentInfo())
        frag = fi->OffsetInBits / 8;
    for (Value *op : ops)
      if (op && !vars.count(op))
        vars[op] = {V, frag};
  };
  for (Instruction &I : instructions(F))
  {
    if (auto *DVI = dyn_cast<DbgValueInst>(&I))
      note(DVI->location_ops(), DVI->getVariable(), DVI->getExpression());
#if LLVM_VERSION_MAJOR >= 19
    for (DbgVariableRecord &R : filterDbgVars(I.getDbgRecordRange()))
      if (R.isDbgValue())
        note(R.location_ops(), R.getVariable(), R.getExpression());
#endif
  }
  return vars;
}

static DIType *stripTypedefs(DIType *T)
{
  while (auto *D = dyn_cast_or_null<DIDerivedType>(T))
  {
    unsigned tag = D->getTag();
    if (tag != dwarf::DW_TAG_typedef && tag != dwarf::DW_TAG_const_type &&
        tag != dwarf::DW_TAG_volatile_type && tag != dwarf::DW_TAG_member)
      break;
    T = D->getBaseType();
  }
  return T;
}

// The type a pointer or reference type points at.
static DIType *pointeeOf(DIType *T)
{
  auto *D = dyn_cast_or_null<DIDerivedType>(stripTypedefs(T));
  if (!D || (D->getTag() != dwarf::DW_TAG_pointer_type &&
             D->getTag() != dwarf::DW_TAG_reference_type &&
             D->getTag() != dwarf::DW_TAG_rvalue_reference_type))
    return nullptr;
  return stripTypedefs(D->getBaseType());
}

// The source path to byte `off` of an object of type T -- ".total", "[2]",
// ".pos.x" -- and the basic type found there.
static std::string fieldName(DIType *T, uint64_t off, DIBasicType *&leaf)
{
  T = stripTypedefs(T);
  if (auto *B = dyn_cast_or_null<DIBasicType>(T))
  {
    if (off == 0)
      leaf = B;
    return off ? "+" + std::to_string(off) : "";
  }
  auto *C = dyn_cast_or_null<DICompositeType>(T);
  if (!C)
    return off ? "+" + std::to_string(off) : "";
  if (C->getTag() == dwarf::DW_TAG_array_type)
  {
    DIType *E = stripTypedefs(C->getBaseType());
    uint64_t es = E ? E->getSizeInBits() / 8 : 0;
    if (!es)
      return "+" + std::to_string(off);
    return "[" + std::to_string(off / es) + "]" + fieldName(E, off % es, leaf);
  }
  for (DINode *N : C->getElements())
  {
    auto *M = dyn_cast_or_null<DIDerivedType>(N);
    if (!M || M->isStaticMember())
      continue;
    bool member = M->getTag() == dwarf::DW_TAG_member;
    if (!member && M->getTag() != dwarf::DW_TAG_inheritance)
      continue;
    DIType *MT = M->getBaseType();
    uint64_t mo = M->getOffsetInBits() / 8;
    uint64_t ms = (member && M->getSizeInBits()) ? M->getSizeInBits() / 8
                                                 : (MT ? MT->getSizeInBits() / 8 : 0);
    if (off < mo || off >= mo + ms)
      continue;
    std::string rest = fieldName(MT, off - mo, leaf);
    return member ? "." + M->getName().str() + rest : rest;
  }
  return "+" + std::to_string(off);
}

// Scalar fields of an IR type, as (byte offset, type). Large arrays, vectors
// of aggregates and the like are left as holes: an access into one simply
// does not resolve to a variable.
static void flattenType(Type *T, uint64_t base, const DataLayout &DL,
                        std::vector<std::pair<uint64_t, Type *>> &out)
{
  if (out.size() >= REGION_MAX_FIELDS)
    return;
  if (T->isIntegerTy() || T->isFloatingPointTy() || T->isPointerTy() || T->isVectorTy())
    out.push_back({base, T});
  else if (auto *ST = dyn_cast<StructType>(T))
  {
    if (ST->isOpaque())
      return;
    const StructLayout *SL = DL.getStructLayout(ST);
    for (unsigned i = 0; i < ST->getNumElements(); i++)
      flattenType(ST->getElementType(i), base + SL->getElementOffset(i), DL, out);
  }
  else if (auto *AT = dyn_cast<ArrayType>(T))
  {
    if (AT->getNumElements() > REGION_MAX_ARRAY)
      return;
    uint64_t es = DL.getTypeAllocSize(AT->getElementType());
    for (uint64_t i = 0; i < AT->getNumElements(); i++)
      flattenType(AT->getElementType(), base + i * es, DL, out);
  }
}

// The same, from a debug type: for a stand-in, whose IR type is unknown
// (optimised code addresses fields as raw byte offsets).
static void flattenDIType(DIType *T, uint64_t base, LLVMContext &C,
                          std::vector<std::pair<uint64_t, Type *>> &out)
{
  T = stripTypedefs(T);
  if (!T || out.size() >= REGION_MAX_FIELDS)
    return;
  if (auto *B = dyn_cast<DIBasicType>(T))
  {
    unsigned bits = B->getSizeInBits();
    Type *ty = nullptr;
    if (B->getEncoding() == dwarf::DW_ATE_float)
      ty = bits == 32 ? Type::getFloatTy(C) : bits == 64 ? Type::getDoubleTy(C)
         : bits == 80 ? Type::getX86_FP80Ty(C) : nullptr;
    else if (bits)
      ty = IntegerType::get(C, bits);
    if (ty)
      out.push_back({base, ty});
  }
  else if (pointeeOf(T) || (isa<DIDerivedType>(T) &&
                            T->getTag() == dwarf::DW_TAG_ptr_to_member_type))
    out.push_back({base, PointerType::getUnqual(C)});
  else if (auto *CT = dyn_cast<DICompositeType>(T))
  {
    switch (CT->getTag())
    {
    case dwarf::DW_TAG_enumeration_type:
      if (CT->getSizeInBits())
        out.push_back({base, IntegerType::get(C, CT->getSizeInBits())});
      break;
    case dwarf::DW_TAG_array_type:
    {
      DIType *E = stripTypedefs(CT->getBaseType());
      uint64_t es = E ? E->getSizeInBits() / 8 : 0;
      if (!es || CT->getSizeInBits() / 8 / es > REGION_MAX_ARRAY)
        break;
      for (uint64_t i = 0; i < CT->getSizeInBits() / 8 / es; i++)
        flattenDIType(E, base + i * es, C, out);
      break;
    }
    case dwarf::DW_TAG_structure_type:
    case dwarf::DW_TAG_class_type:
      for (DINode *N : CT->getElements())
        if (auto *M = dyn_cast_or_null<DIDerivedType>(N);
            M && !M->isStaticMember() && !M->isBitField() &&
            (M->getTag() == dwarf::DW_TAG_member || M->getTag() == dwarf::DW_TAG_inheritance))
          flattenDIType(M->getBaseType(), base + M->getOffsetInBits() / 8, C, out);
      break;
    default:
      break;                     // unions overlap: not split
    }
  }
}

// True when an object's address goes somewhere other than its own loads,
// stores and constant-offset field addressing.
static bool addressEscapes(const Value *P, unsigned depth = 0)
{
  if (depth > 8)
    return true;
  for (const User *U : P->users())
  {
    if (isa<LoadInst>(U))
      continue;
    if (auto *S = dyn_cast<StoreInst>(U); S && S->getValueOperand() != P)
      continue;
    if (auto *G = dyn_cast<GetElementPtrInst>(U);
        G && G->getPointerOperand() == P && G->hasAllConstantIndices())
    {
      if (addressEscapes(G, depth + 1))
        return true;
      continue;
    }
    if (isa<MemIntrinsic>(U))
      continue;
    if (auto *II = dyn_cast<IntrinsicInst>(U);
        II && (II->isLifetimeStartOrEnd() || isa<DbgInfoIntrinsic>(II)))
      continue;
    return true;
  }
  return false;
}

// The slot clang uses for `return x;` when a function has several returns:
// loaded once, straight into `ret`.
static bool isReturnSlot(const AllocaInst *AI)
{
  for (const User *U : AI->users())
    if (auto *L = dyn_cast<LoadInst>(U))
      for (const User *LU : L->users())
        if (isa<ReturnInst>(LU))
          return true;
  return false;
}

static Instruction *nextReal(Instruction *I)
{
  for (I = I->getNextNode(); I && I->isDebugOrPseudoInst(); I = I->getNextNode())
    ;
  return I;
}

static Instruction *prevReal(Instruction *I)
{
  for (I = I->getPrevNode(); I && I->isDebugOrPseudoInst(); I = I->getPrevNode())
    ;
  return I;
}

static bool isRealCall(const Instruction &I)
{
  auto *CI = dyn_cast<CallInst>(&I);
  return CI && !isa<IntrinsicInst>(CI) && !CI->isInlineAsm();
}

// ── NORMALISATION ──────────────────────────────────────────────────────────

// What an optimised-code slot stands for: the source variable, or the line of
// the value it was demoted from.
struct SlotOrigin
{
  DbgVar var;
  unsigned line = 0;
  std::string phiName;     // a phi's IR name, when it is a source variable's
};

// The variable an optimised-code value holds: its dbg.value, or -- for a load
// of a variable still in memory -- that variable.
static DbgVar valueVariable(const Value *V, const DenseMap<const Value *, DbgVar> &dv)
{
  if (DbgVar d = dv.lookup(V); d.var)
    return d;
  if (auto *L = dyn_cast<LoadInst>(V))
    if (auto *AI = dyn_cast<AllocaInst>(L->getPointerOperand()))
      return {declaredVariable(const_cast<AllocaInst *>(AI)), -1};
  return {};
}

static unsigned lineOf(const Instruction *I)
{
  for (; I; I = I->getNextNode())
    if (const DebugLoc &dl = I->getDebugLoc(); dl && dl.getLine())
      return dl.getLine();
  return 0;
}

// Bring an optimised function back to the -O0 shape the analysis reads:
// parameters spilled to slots, and every value used outside its block demoted
// to one (LLVM's reg2mem), each slot named after what it holds.
static void demoteToSlots(Function &F, DenseMap<const AllocaInst *, SlotOrigin> &origins)
{
  DenseMap<const Value *, DbgVar> dv = dbgValueVars(F);
  // mem2reg names a phi after its variable (`%a.0.lcssa`); trust that only
  // for names the debug info knows, not temporaries like `%mul`
  std::unordered_set<std::string> knownNames;
  for (auto &[v, d] : dv)
    knownNames.insert(d.var->getName().str());
  BasicBlock &entry = F.getEntryBlock();
  BasicBlock::iterator afterAllocas = entry.begin();
  while (isa<AllocaInst>(*afterAllocas))
    ++afterAllocas;
  // all spills first, together after the allocas, then the reloads: a reload
  // between two spills would keep the later spill in a block with real code
  std::vector<std::pair<Argument *, AllocaInst *>> spilled;
  IRBuilder<> SB(&entry, afterAllocas);
  for (Argument &A : F.args())
  {
    if (A.use_empty())
      continue;
    IRBuilder<> AB(&entry, entry.begin());
    AllocaInst *slot = AB.CreateAlloca(A.getType(), nullptr, A.getName() + ".addr");
    SB.CreateStore(&A, slot);
    spilled.push_back({&A, slot});
    origins[slot] = {dv.lookup(&A), 0, ""};
  }
  for (auto [A, slot] : spilled)
  {
    std::vector<Use *> uses;
    for (Use &U : A->uses())
      if (!(isa<StoreInst>(U.getUser()) && cast<StoreInst>(U.getUser())->getPointerOperand() == slot))
        uses.push_back(&U);        // every use but the spill itself
    for (Use *U : uses)
    {
      auto *user = cast<Instruction>(U->getUser());
      Instruction *at = user;
      if (auto *P = dyn_cast<PHINode>(user))
        at = P->getIncomingBlock(*U)->getTerminator();
      IRBuilder<> LB(at);
      U->set(LB.CreateLoad(A->getType(), slot));
    }
  }
  std::vector<Instruction *> values;
  std::vector<PHINode *> phis;
  for (BasicBlock &BB : F)
    for (Instruction &I : BB)
    {
      if (auto *P = dyn_cast<PHINode>(&I))
        phis.push_back(P);
      else if (!I.getType()->isVoidTy() && !isa<AllocaInst>(I) &&
               any_of(I.users(), [&BB](const User *U) {
                 auto *UI = cast<Instruction>(U);
                 return UI->getParent() != &BB || isa<PHINode>(UI);
               }))
        values.push_back(&I);
    }
  for (Instruction *I : values)
  {
    SlotOrigin o{valueVariable(I, dv), lineOf(I), ""};
    if (AllocaInst *S = DemoteRegToStack(*I))
      origins[S] = o;
  }
  for (PHINode *P : phis)
  {
    std::string irName = P->getName().split('.').first.str();
    SlotOrigin o{dv.lookup(P), lineOf(&*P->getParent()->getFirstInsertionPt()),
                 knownNames.count(irName) ? irName : ""};
    if (AllocaInst *S = DemotePHIToStack(P))
      origins[S] = o;
  }
}

// -O0 C++ loads `this` once and uses that value in every later block. A
// pointer assigned exactly once holds the same value wherever it is read, so
// re-read it in each block instead: a region can then start mid-method
// without an SSA value crossing its boundary.
static void rematerialisePointerLoads(Function &F)
{
  for (Instruction &I : F.getEntryBlock())
  {
    auto *AI = dyn_cast<AllocaInst>(&I);
    if (!AI || !AI->getAllocatedType()->isPointerTy())
      continue;
    unsigned stores = 0;
    bool plain = true;
    std::vector<LoadInst *> loads;
    for (User *U : AI->users())
    {
      if (auto *L = dyn_cast<LoadInst>(U))
        loads.push_back(L);
      else if (auto *S = dyn_cast<StoreInst>(U); S && S->getValueOperand() != AI)
        stores++;
      else if (auto *II = dyn_cast<IntrinsicInst>(U); !(II && II->isLifetimeStartOrEnd()))
        plain = false;
    }
    if (!plain || stores != 1)
      continue;
    for (LoadInst *L : loads)
    {
      std::vector<Use *> far;
      for (Use &U : L->uses())
      {
        auto *UI = cast<Instruction>(U.getUser());
        if (UI->getParent() != L->getParent() || isa<PHINode>(UI))
          far.push_back(&U);
      }
      for (Use *U : far)
      {
        auto *UI = cast<Instruction>(U->getUser());
        Instruction *at = UI;
        if (auto *P = dyn_cast<PHINode>(UI))
          at = P->getIncomingBlock(*U)->getTerminator();
        IRBuilder<> B(at);
        U->set(B.CreateLoad(L->getType(), AI));
      }
    }
  }
}

// True when a value computed at or before I is used after it in the block:
// cutting the block after I would leave that value crossing the cut.
static bool liveAcross(const Instruction &I)
{
  for (const Instruction &J : *I.getParent())
  {
    if (isa<AllocaInst>(J))
      continue;                    // a slot is a variable, not a value in flight
    for (const User *U : J.users())
      if (auto *UI = dyn_cast<Instruction>(U);
          UI->getParent() == I.getParent() && I.comesBefore(UI))
        return true;
    if (&J == &I)
      break;
  }
  return false;
}

// Split each block after every statement-ending instruction -- a store to
// memory, or a call -- so that a program point exists between every two
// statements; and before every call, so that each call is a block of its own
// (the node the interprocedural graph hangs the callee's copy from). A store
// in the middle of an expression (in optimised code, the stores standing in
// for phis sit between a branch condition and the branch) is not a statement
// boundary, so no cut is made after it.
static void splitAtStatements(Function &F)
{
  std::vector<std::pair<Instruction *, Instruction *>> cuts;   // (next, ender)
  for (BasicBlock &BB : F)
    for (Instruction &I : BB)
    {
      if (isRealCall(I))
        if (Instruction *prev = prevReal(&I))
          cuts.emplace_back(&I, prev);
      if (isRealCall(I) || (isa<StoreInst>(I) && !liveAcross(I)))
        if (Instruction *next = nextReal(&I);
            next && !isa<AllocaInst>(next) && (isRealCall(I) || !next->isTerminator()))
          cuts.emplace_back(next, &I);
    }
  for (auto [next, ender] : cuts)
  {
    if (!prevReal(next))
      continue;                    // already starts its block
    BasicBlock *before = next->getParent();
    before->splitBasicBlock(next->getIterator(), "stmt");
    // the new branch gets `next`'s location, which would put the following
    // statement's line inside this block
    before->getTerminator()->setDebugLoc(ender->getDebugLoc());
  }
}

// ── PER-FUNCTION FACTS ─────────────────────────────────────────────────────

// What a pointer variable holds for the whole life of its frame, when that is
// fixed by a single assignment: the parameter it was spilled from, an address
// inside a local object, a function, or (plus an offset) what another such
// pointer variable holds.
struct PtrSrc
{
  enum Kind { None, Param, Local, Func, Copy } kind = None;
  unsigned idx = 0;        // Param: argument; Local: object; Copy: variable
  uint64_t off = 0;
  Function *fn = nullptr;
};

struct FnInfo
{
  Function *F = nullptr;
  std::string name, file;
  bool optimised = false;
  std::vector<BasicBlock *> blocks;
  DenseMap<const BasicBlock *, unsigned> blockId;
  std::vector<RegionObj> objs;
  std::vector<RegionVar> vars;
  DenseMap<const Value *, unsigned> objOf;    // alloca -> object
  DenseMap<unsigned, unsigned> standIn;       // pointer parameter -> object
  std::vector<PtrSrc> ptrSrc;                 // per variable
  std::vector<CallInst *> callAt;    // per block: the call it consists of, if any
  std::vector<unsigned> rets;        // blocks ending in `ret`
  DenseSet<const Instruction *> dropped;      // output calls and what only feeds them
};

// The variable that is the whole of a scalar slot, or -1.
static int slotVar(const FnInfo &fi, const Value *slot)
{
  auto it = fi.objOf.find(slot);
  if (it == fi.objOf.end())
    return -1;
  const RegionObj &o = fi.objs[it->second];
  if (o.count != 1 || fi.vars[o.first].offset != 0 ||
      fi.vars[o.first].type != o.slot->getAllocatedType())
    return -1;
  return o.first;
}

static std::string qualifiedName(const DISubprogram *SP)
{
  std::string name = SP->getName().str();
  for (const DIScope *S = SP->getScope(); S && (isa<DICompositeType>(S) || isa<DINamespace>(S));
       S = S->getScope())
    if (!S->getName().empty())
      name = S->getName().str() + "::" + name;
  return name;
}

// Register an object with the given scalar fields.
static void addObject(FnInfo &fi, RegionObj o, const std::vector<std::pair<uint64_t, Type *>> &leaves,
                      const std::string &base, DIType *dt, bool viaPointer, bool isSource,
                      bool isValue, bool isRetval)
{
  if (leaves.empty())
    return;
  const unsigned idx = fi.objs.size();
  o.first = fi.vars.size();
  o.count = leaves.size();
  for (auto [off, ty] : leaves)
  {
    RegionVar v;
    v.obj = idx;
    v.offset = off;
    v.type = ty;
    DIBasicType *leaf = nullptr;
    std::string path = dt ? fieldName(dt, off, leaf) : (off ? "+" + std::to_string(off) : "");
    if (!viaPointer)
      v.name = base + path;
    else if (path.empty())
      v.name = "*" + base;
    else
      v.name = path[0] == '.' ? base + "->" + path.substr(1) : "(*" + base + ")" + path;
    v.isSource = isSource;
    v.isValue = isValue;
    v.isRetval = isRetval;
    bool isBool = leaf && leaf->getEncoding() == dwarf::DW_ATE_boolean;
    v.isUnsigned = leaf && (leaf->getEncoding() == dwarf::DW_ATE_unsigned ||
                            leaf->getEncoding() == dwarf::DW_ATE_unsigned_char);
    v.isInt = ty->isIntegerTy() && !ty->isIntegerTy(1) && !isBool;
    fi.vars.push_back(v);
  }
  if (o.slot)
    fi.objOf[o.slot] = idx;
  fi.objs.push_back(o);
}

static void collectObjects(Function &F, FnInfo &fi,
                           const DenseMap<const AllocaInst *, SlotOrigin> &origins)
{
  const DataLayout &DL = F.getParent()->getDataLayout();
  const bool hasDebugInfo = F.getSubprogram() != nullptr;
  for (Instruction &I : F.getEntryBlock())
  {
    auto *AI = dyn_cast<AllocaInst>(&I);
    if (!AI || AI->isArrayAllocation())
      continue;
    std::vector<std::pair<uint64_t, Type *>> leaves;
    flattenType(AI->getAllocatedType(), 0, DL, leaves);
    std::string name;
    DIType *dt = nullptr;
    bool isSource = false, isValue = false, isRetval = false;
    auto origin = origins.find(AI);
    if (DILocalVariable *DV = declaredVariable(AI))
    {
      name = DV->getName().str();
      dt = DV->getType();
      isSource = !name.empty();
    }
    else if (origin != origins.end() && origin->second.var.var)
    {
      // one field of a struct optimised into separate values: name the field
      const DbgVar &d = origin->second.var;
      name = d.var->getName().str();
      dt = d.var->getType();
      if (d.frag >= 0)
      {
        DIBasicType *leaf = nullptr;
        name += fieldName(dt, d.frag, leaf);
        dt = leaf;
      }
      isSource = !name.empty();
    }
    else if (isReturnSlot(AI))
    {
      name = "return value";
      isRetval = true;
    }
    else if (origin != origins.end() && !origin->second.phiName.empty())
    {
      name = origin->second.phiName;
      isSource = true;
    }
    else if (origin != origins.end())
    {
      name = "value@" + (origin->second.line ? std::to_string(origin->second.line) : "?");
      isValue = true;
    }
    else if (!hasDebugInfo)
    {
      // `%n.addr` is parameter n's slot; clang's own temporaries carry dots
      // (`cleanup.dest.slot`, `agg.tmp`) or are unnamed.
      name = AI->getName().str();
      if (name.size() > 5 && name.compare(name.size() - 5, 5, ".addr") == 0)
        name.resize(name.size() - 5);
      isSource = !name.empty() && name.find('.') == std::string::npos;
    }
    if (name.empty())
      name = "<tmp" + std::to_string(fi.objs.size()) + ">";
    RegionObj o;
    o.slot = AI;
    o.size = DL.getTypeAllocSize(AI->getAllocatedType());
    o.escaped = addressEscapes(AI);
    addObject(fi, o, leaves, name, dt, false, isSource, isValue, isRetval);
  }
}

static void buildFnInfo(FnInfo &fi, Function &F)
{
  fi.F = &F;
  fi.name = F.getName().str();
  if (DISubprogram *SP = F.getSubprogram())
  {
    if (!SP->getName().empty())
      fi.name = qualifiedName(SP);
    std::string fn = SP->getFilename().str(), dir = SP->getDirectory().str();
    fi.file = (fn.empty() || fn[0] == '/' || dir.empty()) ? fn : dir + "/" + fn;
  }
  const DataLayout &DL = F.getParent()->getDataLayout();
  DenseMap<const AllocaInst *, SlotOrigin> origins;
  fi.optimised = !F.hasOptNone() && !F.hasPersonalityFn();
  if (fi.optimised)
    demoteToSlots(F, origins);
  rematerialisePointerLoads(F);
  splitAtStatements(F);
  collectObjects(F, fi, origins);
  for (BasicBlock &BB : F)
  {
    fi.blockId[&BB] = fi.blocks.size();
    fi.blocks.push_back(&BB);
  }
  fi.callAt.assign(fi.blocks.size(), nullptr);
  for (unsigned b = 0; b < fi.blocks.size(); b++)
  {
    BasicBlock *BB = fi.blocks[b];
    Instruction *first = &*BB->begin();
    if (first->isDebugOrPseudoInst())
      first = nextReal(first);
    if (first && isRealCall(*first) && nextReal(first) == BB->getTerminator() &&
        BB->getSingleSuccessor() && isa<BranchInst>(BB->getTerminator()))
      fi.callAt[b] = cast<CallInst>(first);
    if (isa<ReturnInst>(BB->getTerminator()))
      fi.rets.push_back(b);
  }

  // pointer variables assigned exactly once
  fi.ptrSrc.assign(fi.vars.size(), PtrSrc{});
  for (unsigned j = 0; j < fi.vars.size(); j++)
  {
    const RegionObj &o = fi.objs[fi.vars[j].obj];
    if (!o.slot || o.escaped || slotVar(fi, o.slot) != (int)j || !fi.vars[j].type->isPointerTy())
      continue;
    const StoreInst *only = nullptr;
    unsigned stores = 0;
    for (const User *U : o.slot->users())
      if (auto *S = dyn_cast<StoreInst>(U); S && S->getPointerOperand() == o.slot)
      {
        only = S;
        stores++;
      }
    if (stores != 1)
      continue;
    const Value *val = only->getValueOperand();
    if (auto *A = dyn_cast<Argument>(val))
      fi.ptrSrc[j] = {PtrSrc::Param, A->getArgNo(), 0, nullptr};
    else if (auto *Fn = dyn_cast<Function>(val))
      fi.ptrSrc[j] = {PtrSrc::Func, 0, 0, const_cast<Function *>(Fn)};
    else
    {
      uint64_t off = 0;
      const Value *base = splitOffset(val, DL, off);
      if (!base)
        continue;
      if (auto it = fi.objOf.find(base); it != fi.objOf.end())
        fi.ptrSrc[j] = {PtrSrc::Local, it->second, off, nullptr};
      else if (auto *L = dyn_cast<LoadInst>(base))
        if (int k = slotVar(fi, L->getPointerOperand()); k >= 0 && k != (int)j)
          fi.ptrSrc[j] = {PtrSrc::Copy, (unsigned)k, off, nullptr};
    }
  }

  // stand-ins for what pointer parameters point at
  for (unsigned j = 0; j < fi.ptrSrc.size(); j++)
  {
    if (fi.ptrSrc[j].kind != PtrSrc::Param || fi.standIn.count(fi.ptrSrc[j].idx))
      continue;
    AllocaInst *slot = fi.objs[fi.vars[j].obj].slot;
    DILocalVariable *DV = declaredVariable(slot);
    if (!DV)
      if (auto it = origins.find(slot); it != origins.end())
        DV = it->second.var.var;
    DIType *pointee = DV ? pointeeOf(DV->getType()) : nullptr;
    std::vector<std::pair<uint64_t, Type *>> leaves;
    uint64_t size = 0;
    if (pointee)
    {
      flattenDIType(pointee, 0, F.getContext(), leaves);
      size = pointee->getSizeInBits() / 8;
    }
    else
    {
      // no debug type: the fields the function itself accesses
      std::set<std::pair<uint64_t, Type *>> seen;
      for (Instruction &I : instructions(F))
      {
        const Value *P = nullptr;
        Type *ty = nullptr;
        if (auto *L = dyn_cast<LoadInst>(&I))
          P = L->getPointerOperand(), ty = L->getType();
        else if (auto *S = dyn_cast<StoreInst>(&I))
          P = S->getPointerOperand(), ty = S->getValueOperand()->getType();
        uint64_t off = 0;
        const Value *base = P ? splitOffset(P, DL, off) : nullptr;
        if (auto *L = dyn_cast_or_null<LoadInst>(base);
            L && L->getPointerOperand() == slot && ty->isSingleValueType())
          seen.insert({off, ty});
      }
      leaves.assign(seen.begin(), seen.end());
      for (auto [off, ty] : leaves)
        size = std::max<uint64_t>(size, off + DL.getTypeStoreSize(ty));
    }
    if (leaves.empty() || !size)
      continue;
    RegionObj o;
    o.param = fi.ptrSrc[j].idx;
    o.size = size;
    o.escaped = true;              // the caller sees it after the call
    const RegionVar pv = fi.vars[j];   // a copy: addObject grows fi.vars
    fi.standIn[o.param] = fi.objs.size();
    addObject(fi, o, leaves, pv.name, pointee, true, pv.isSource, pv.isValue, false);
    fi.ptrSrc.resize(fi.vars.size(), PtrSrc{});
  }

  // output calls, no-op intrinsics, and what only feeds them
  for (bool changed = true; changed;)
  {
    changed = false;
    for (Instruction &I : instructions(F))
    {
      if (fi.dropped.count(&I) || I.isTerminator() || isa<AllocaInst>(I) || isa<PHINode>(I) ||
          I.isDebugOrPseudoInst())
        continue;
      bool seed = false;
      if (auto *CI = dyn_cast<CallInst>(&I))
        if (const Function *callee = CI->getCalledFunction())
          seed = isOutputFunction(callee) || isNoOpIntrinsic(callee);
      if (!seed && (I.mayHaveSideEffects() || I.use_empty()))
        continue;
      if (all_of(I.users(), [&fi](const User *U) {
            return fi.dropped.count(cast<Instruction>(U)) > 0;
          }))
      {
        fi.dropped.insert(&I);
        changed = true;
      }
    }
  }
}

// ── CALL SUMMARIES ─────────────────────────────────────────────────────────
//
// What a call does when it is NOT copied into the graph (below the depth
// limit, e.g. the next level of a recursion): `ok` if it touches only its own
// stack, read-only globals, and what its pointer parameters point at -- the
// latter recorded per parameter as may-write / may-read. Output is ignored.

struct MemSummary
{
  bool ok = true;
  std::vector<char> mod, ref;      // per parameter
};
using Summaries = std::unordered_map<const Function *, MemSummary>;

// The parameter a pointer is derived from: at -O0 a load of its spilled slot,
// possibly through copies and field offsets.
static int paramOf(const FnInfo &fi, const Value *P)
{
  uint64_t off = 0;
  P = splitOffset(P, fi.F->getParent()->getDataLayout(), off);
  if (!P)
    return -1;
  if (auto *A = dyn_cast<Argument>(P))
    return A->getArgNo();
  if (auto *L = dyn_cast<LoadInst>(P))
    for (int j = slotVar(fi, L->getPointerOperand()), hops = 0; j >= 0 && hops < 8; hops++)
    {
      if (fi.ptrSrc[j].kind == PtrSrc::Param)
        return fi.ptrSrc[j].idx;
      if (fi.ptrSrc[j].kind != PtrSrc::Copy)
        break;
      j = fi.ptrSrc[j].idx;
    }
  return -1;
}

static MemSummary summarise(const FnInfo &fi, const Summaries &sums, const GlobalSet &ro)
{
  const Function &F = *fi.F;
  MemSummary s;
  s.mod.assign(F.arg_size(), 0);
  s.ref.assign(F.arg_size(), 0);
  auto fail = [&s] { s.ok = false; return s; };
  auto touch = [&](const Value *P, bool write) {
    if (isOwnAlloca(P, F) || (!write && isReadOnlyMem(P, ro)))
      return true;
    int p = paramOf(fi, P);
    if (p < 0)
      return false;
    (write ? s.mod : s.ref)[p] = 1;
    return true;
  };
  for (const Instruction &I : instructions(F))
  {
    if (I.isDebugOrPseudoInst() || fi.dropped.count(&I))
      continue;
    if (auto *L = dyn_cast<LoadInst>(&I))
    {
      if (!L->isSimple() || !touch(L->getPointerOperand(), false))
        return fail();
    }
    else if (auto *S = dyn_cast<StoreInst>(&I))
    {
      if (!S->isSimple() || !touch(S->getPointerOperand(), true))
        return fail();
    }
    else if (auto *MI = dyn_cast<MemIntrinsic>(&I))
    {
      if (MI->isVolatile() || !touch(MI->getDest(), true))
        return fail();
      if (auto *MT = dyn_cast<MemTransferInst>(MI))
        if (!touch(MT->getSource(), false))
          return fail();
    }
    else if (auto *CB = dyn_cast<CallBase>(&I))
    {
      if (auto *II = dyn_cast<IntrinsicInst>(CB))
      {
        if (II->getCalledFunction()->doesNotAccessMemory())
          continue;
        return fail();
      }
      const Function *G = CB->getCalledFunction();
      if (!isa<CallInst>(CB) || !G)
        return fail();             // invoke, or an indirect call
      if (G->isDeclaration())
      {
        if (isPureDeclaration(G))
          continue;
        return fail();
      }
      auto it = sums.find(G);
      if (it == sums.end() || !it->second.ok)
        return fail();
      for (unsigned j = 0; j < CB->arg_size() && j < it->second.mod.size(); j++)
      {
        if (it->second.mod[j] && !touch(CB->getArgOperand(j), true))
          return fail();
        if (it->second.ref[j] && !touch(CB->getArgOperand(j), false))
          return fail();
      }
    }
    else if (I.mayReadOrWriteMemory() || I.mayHaveSideEffects())
      return fail();               // atomics, fences, va_arg
  }
  return s;
}

// Greatest fixpoint, so recursive functions can be summarised.
static Summaries summariseAll(const std::vector<FnInfo> &fns, const GlobalSet &ro)
{
  Summaries sums;
  for (const FnInfo &fi : fns)
  {
    MemSummary s;
    s.mod.assign(fi.F->arg_size(), 0);
    s.ref.assign(fi.F->arg_size(), 0);
    sums[fi.F] = s;
  }
  for (bool changed = true; changed;)
  {
    changed = false;
    for (const FnInfo &fi : fns)
    {
      MemSummary &cur = sums[fi.F];
      if (!cur.ok)
        continue;
      MemSummary next = summarise(fi, sums, ro);
      if (!next.ok || next.mod != cur.mod || next.ref != cur.ref)
      {
        cur = std::move(next);
        changed = true;
      }
    }
  }
  return sums;
}

// ── THE INTERPROCEDURAL GRAPH ──────────────────────────────────────────────

// Where a pointer points on this call path: byte `off` of object `obj` in
// copy `ctx`, or a function.
struct PtrTarget
{
  enum Kind { None, Var, Func } kind = None;
  unsigned ctx = 0, obj = 0;
  uint64_t off = 0;
  Function *fn = nullptr;
};

// One copy of a function: the root, or a callee copied for one call site.
struct Ctx
{
  unsigned fn = 0;                 // index into the FnInfo table
  int parent = -1;
  unsigned callBlock = 0;          // the call node in the parent's function
  unsigned depth = 0;
  unsigned varBase = 0, nodeBase = 0;
  DenseMap<unsigned, unsigned> childAt;   // call block -> callee copy
};

struct ICFG
{
  const std::vector<FnInfo> *fns = nullptr;
  const GlobalSet *ro = nullptr;
  const DataLayout *DL = nullptr;
  const struct CallShape *shape = nullptr;
  std::vector<Ctx> ctxs;
  unsigned N = 0, V = 0;           // nodes = (copy, block); variables = (copy, var)
  std::vector<unsigned> nodeCtx, nodeBlock, varCtx;
  std::vector<PtrTarget> target;   // per variable, for pointer variables
  std::vector<SmallVector<unsigned, 2>> succ, pred;
  // per node
  std::vector<char> safe, phi;
  std::vector<char> userCall;      // calls a program function it does not copy
  std::vector<const Function *> userCallee;   // ... and which one (null if unknown)
  std::vector<char> frameSetup;    // only allocas, parameter spills, a plain branch
  std::vector<BitVector> use, kill, assigned, liveIn;
  std::vector<SmallVector<unsigned, 4>> peers;
  BitVector escaped;

  const FnInfo &fnOf(unsigned c) const { return (*fns)[ctxs[c].fn]; }
  const RegionVar &var(unsigned g) const
  {
    return fnOf(varCtx[g]).vars[g - ctxs[varCtx[g]].varBase];
  }
  const RegionObj &object(unsigned c, unsigned o) const { return fnOf(c).objs[o]; }
  unsigned node(unsigned c, unsigned b) const { return ctxs[c].nodeBase + b; }
  bool ancestorOrSelf(unsigned a, unsigned c) const
  {
    for (int x = c; x >= 0; x = ctxs[x].parent)
      if ((unsigned)x == a)
        return true;
    return false;
  }
  unsigned lca(unsigned a, unsigned b) const
  {
    while (ctxs[a].depth > ctxs[b].depth) a = ctxs[a].parent;
    while (ctxs[b].depth > ctxs[a].depth) b = ctxs[b].parent;
    while (a != b) { a = ctxs[a].parent; b = ctxs[b].parent; }
    return a;
  }
};

// What a pointer-valued operand denotes in copy c: an address inside an
// object, a function, or (through a pointer variable) whatever that holds.
static PtrTarget resolvePointer(const ICFG &G, unsigned c, const Value *P)
{
  const FnInfo &fi = G.fnOf(c);
  if (auto *F = dyn_cast<Function>(P))
    return {PtrTarget::Func, 0, 0, 0, const_cast<Function *>(F)};
  uint64_t off = 0;
  const Value *base = splitOffset(P, *G.DL, off);
  if (!base)
    return {};
  if (auto it = fi.objOf.find(base); it != fi.objOf.end())
    return {PtrTarget::Var, c, it->second, off, nullptr};
  if (auto *L = dyn_cast<LoadInst>(base))
    if (int j = slotVar(fi, L->getPointerOperand()); j >= 0)
    {
      PtrTarget t = G.target[G.ctxs[c].varBase + j];
      if (t.kind == PtrTarget::Var)
        t.off += off;
      else if (off)
        return {};
      return t;
    }
  return {};
}

// The variable a load or store of type `ty` through P touches, or -1.
static int accessVar(const ICFG &G, unsigned c, const Value *P, Type *ty)
{
  PtrTarget t = resolvePointer(G, c, P);
  if (t.kind != PtrTarget::Var)
    return -1;
  const FnInfo &tf = G.fnOf(t.ctx);
  const RegionObj &o = tf.objs[t.obj];
  for (unsigned k = o.first; k < o.first + o.count; k++)
    if (tf.vars[k].offset == t.off && tf.vars[k].type == ty)
      return G.ctxs[t.ctx].varBase + k;
  return -1;
}

// All variables of the object a target points into.
static void objectVars(const ICFG &G, const PtrTarget &t, SmallVectorImpl<unsigned> &out)
{
  const RegionObj &o = G.object(t.ctx, t.obj);
  for (unsigned k = 0; k < o.count; k++)
    out.push_back(G.ctxs[t.ctx].varBase + o.first + k);
}

static Function *calleeOf(const ICFG &G, unsigned c, const CallBase &CB)
{
  if (Function *F = CB.getCalledFunction())
    return F;
  PtrTarget t = resolvePointer(G, c, CB.getCalledOperand());
  if (t.kind == PtrTarget::Func && t.fn->getFunctionType() == CB.getFunctionType())
    return t.fn;
  return nullptr;
}

// A memset/memcpy/memmove of one whole object: its destination, and its
// source object if it copies from one (src.kind None: a constant source).
static bool wholeObjectMem(const ICFG &G, unsigned c, const MemIntrinsic &MI,
                           PtrTarget &dst, PtrTarget &src)
{
  auto *len = dyn_cast<ConstantInt>(MI.getLength());
  if (!len || MI.isVolatile())
    return false;
  dst = resolvePointer(G, c, MI.getDest());
  if (dst.kind != PtrTarget::Var || dst.off != 0 ||
      G.object(dst.ctx, dst.obj).size != len->getZExtValue())
    return false;
  src = {};
  if (auto *MT = dyn_cast<MemTransferInst>(&MI))
  {
    src = resolvePointer(G, c, MT->getSource());
    if (src.kind == PtrTarget::Var)
      return src.off == 0 && G.object(src.ctx, src.obj).size == len->getZExtValue();
    src = {};
    return isReadOnlyMem(MT->getSource(), *G.ro);
  }
  return true;
}

static void buildGraph(ICFG &G, const std::vector<FnInfo> &fns,
                       const DenseMap<const Function *, unsigned> &fnIndex,
                       unsigned root, unsigned maxDepth)
{
  G.fns = &fns;
  G.ctxs.emplace_back();
  G.ctxs[0].fn = root;
  unsigned planned = fns[root].blocks.size();
  for (unsigned c = 0; c < G.ctxs.size(); c++)
  {
    const FnInfo &fi = G.fnOf(c);
    G.ctxs[c].varBase = G.V;
    G.ctxs[c].nodeBase = G.N;
    G.V += fi.vars.size();
    G.N += fi.blocks.size();
    for (unsigned b = 0; b < fi.blocks.size(); b++)
    {
      G.nodeCtx.push_back(c);
      G.nodeBlock.push_back(b);
    }
    const unsigned base = G.ctxs[c].varBase;
    for (unsigned j = 0; j < fi.vars.size(); j++)
    {
      G.varCtx.push_back(c);
      const PtrSrc &ps = fi.ptrSrc[j];
      PtrTarget t;
      if (ps.kind == PtrSrc::Local)
        t = {PtrTarget::Var, c, ps.idx, ps.off, nullptr};
      else if (ps.kind == PtrSrc::Func)
        t = {PtrTarget::Func, 0, 0, 0, ps.fn};
      else if (ps.kind == PtrSrc::Param && G.ctxs[c].parent >= 0)
      {
        unsigned p = G.ctxs[c].parent;
        const CallInst *CI = G.fnOf(p).callAt[G.ctxs[c].callBlock];
        if (ps.idx < CI->arg_size())
          t = resolvePointer(G, p, CI->getArgOperand(ps.idx));
      }
      else if (ps.kind == PtrSrc::Param)
        if (auto it = fi.standIn.find(ps.idx); it != fi.standIn.end())
          t = {PtrTarget::Var, c, it->second, 0, nullptr};
      G.target.push_back(t);
    }
    // copies of other pointer variables, in as many rounds as chains need
    for (unsigned round = 0; round < 4; round++)
      for (unsigned j = 0; j < fi.vars.size(); j++)
        if (fi.ptrSrc[j].kind == PtrSrc::Copy && G.target[base + j].kind == PtrTarget::None)
        {
          PtrTarget t = G.target[base + fi.ptrSrc[j].idx];
          if (t.kind == PtrTarget::Var)
            t.off += fi.ptrSrc[j].off;
          else if (fi.ptrSrc[j].off)
            continue;
          G.target[base + j] = t;
        }
    if (G.ctxs[c].depth >= maxDepth)
      continue;
    for (unsigned b = 0; b < fi.blocks.size(); b++)
    {
      const CallInst *CI = fi.callAt[b];
      if (!CI || fi.dropped.count(CI))
        continue;
      Function *callee = calleeOf(G, c, *CI);
      if (!callee || callee->isDeclaration())
        continue;
      auto it = fnIndex.find(callee);
      if (it == fnIndex.end() || planned + fns[it->second].blocks.size() > REGION_MAX_GRAPH_NODES)
        continue;
      planned += fns[it->second].blocks.size();
      Ctx d;
      d.fn = it->second;
      d.parent = c;
      d.callBlock = b;
      d.depth = G.ctxs[c].depth + 1;
      G.ctxs[c].childAt[b] = G.ctxs.size();
      G.ctxs.push_back(d);
    }
  }

  G.succ.assign(G.N, {});
  G.pred.assign(G.N, {});
  auto edge = [&G](unsigned a, unsigned b) {
    G.succ[a].push_back(b);
    G.pred[b].push_back(a);
  };
  for (unsigned c = 0; c < G.ctxs.size(); c++)
  {
    const FnInfo &fi = G.fnOf(c);
    for (unsigned b = 0; b < fi.blocks.size(); b++)
    {
      BasicBlock *BB = fi.blocks[b];
      if (auto ch = G.ctxs[c].childAt.find(b); ch != G.ctxs[c].childAt.end())
      {
        // call node -> callee copy -> (its returns) -> the node after the call
        unsigned d = ch->second;
        edge(G.node(c, b), G.node(d, 0));
        unsigned after = fi.blockId.lookup(BB->getSingleSuccessor());
        for (unsigned r : G.fnOf(d).rets)
          edge(G.node(d, r), G.node(c, after));
        continue;
      }
      if (isa<ReturnInst>(BB->getTerminator()))
        continue;                  // a root's exit, or wired up by the caller
      for (BasicBlock *S : successors(BB))
        edge(G.node(c, b), G.node(c, fi.blockId.lookup(S)));
    }
  }
}

// May this instruction of copy c sit inside a region? Everything a region
// touches must be a variable it can name: memory only through an object's
// slot or a pointer resolved to one, or a read-only global; calls only into a
// copied callee, a pure library function, or a callee whose summary's pointer
// effects all resolve to objects. Output is dropped, so always allowed.
static bool regionSafe(const ICFG &G, unsigned c, unsigned b, const Instruction &I,
                       const Summaries &sums)
{
  const Ctx &ctx = G.ctxs[c];
  const FnInfo &fi = G.fnOf(c);
  if (I.isDebugOrPseudoInst() || fi.dropped.count(&I))
    return true;
  if (isa<AllocaInst>(I))
    return b == 0;                 // the frame itself
  const auto *CI = dyn_cast<CallInst>(&I);
  for (unsigned k = 0; k < I.getNumOperands(); k++)
  {
    const Value *op = I.getOperand(k);
    if (isa<BlockAddress>(op))
      return false;
    if (isa<Argument>(op) && ctx.parent < 0)
      return false;                // a root's parameters come from nowhere
    if (isa<AllocaInst>(op))
    {
      // an object is only addressed: by its own loads and stores, a constant
      // field offset, a call argument (followed into a copied callee, or
      // checked against the summary), or the one store of a pointer variable
      bool addressOnly = (isa<LoadInst>(I) && k == 0) || (isa<StoreInst>(I) && k == 1) ||
                         (CI && k < CI->arg_size());
      if (auto *GEP = dyn_cast<GetElementPtrInst>(&I); GEP && k == 0 && GEP->hasAllConstantIndices())
        addressOnly = true;
      if (auto *S = dyn_cast<StoreInst>(&I); S && k == 0)
        if (int j = slotVar(fi, S->getPointerOperand()); j >= 0 && fi.ptrSrc[j].kind == PtrSrc::Local)
          addressOnly = true;
      if (!addressOnly || !fi.objOf.count(op))
        return false;
    }
    if (auto *GV = dyn_cast<GlobalVariable>(op); GV && !G.ro->count(GV))
      return false;
  }
  if (auto *L = dyn_cast<LoadInst>(&I))
    return L->isSimple() && (accessVar(G, c, L->getPointerOperand(), L->getType()) >= 0 ||
                             isReadOnlyMem(L->getPointerOperand(), *G.ro));
  if (auto *S = dyn_cast<StoreInst>(&I))
    return S->isSimple() &&
           accessVar(G, c, S->getPointerOperand(), S->getValueOperand()->getType()) >= 0;
  if (auto *MI = dyn_cast<MemIntrinsic>(&I))
  {
    PtrTarget dst, src;
    return wholeObjectMem(G, c, *MI, dst, src);
  }
  if (CI)
  {
    if (auto *II = dyn_cast<IntrinsicInst>(CI))
      return II->getCalledFunction()->doesNotAccessMemory();
    if (fi.callAt[b] == CI && ctx.childAt.count(b))
      return true;                 // copied into the graph
    if (CI->isInlineAsm())
      return false;
    Function *callee = calleeOf(G, c, *CI);
    if (!callee)
      return false;
    if (callee->isDeclaration())
      return isPureDeclaration(callee);
    auto it = sums.find(callee);
    if (it == sums.end() || !it->second.ok)
      return false;
    for (unsigned j = 0; j < CI->arg_size() && j < it->second.mod.size(); j++)
      if ((it->second.mod[j] || it->second.ref[j]) &&
          resolvePointer(G, c, CI->getArgOperand(j)).kind != PtrTarget::Var)
        return false;
    return true;
  }
  if (isa<CallBase>(I))
    return false;                  // invoke, callbr
  if (I.isTerminator())
    return isa<BranchInst>(I) || isa<SwitchInst>(I) ||
           (isa<ReturnInst>(I) && ctx.parent >= 0);
  return !I.mayReadOrWriteMemory() && !I.mayHaveSideEffects();
}

// The variables an opaque call may read and may write, through its pointer
// arguments, per its summary: every field of each object pointed at.
static void callEffects(const ICFG &G, unsigned c, const CallInst &CI, const Summaries &sums,
                        SmallVectorImpl<unsigned> &reads, SmallVectorImpl<unsigned> &writes)
{
  Function *callee = calleeOf(G, c, CI);
  if (!callee || callee->isDeclaration())
    return;
  auto it = sums.find(callee);
  if (it == sums.end() || !it->second.ok)
    return;
  for (unsigned j = 0; j < CI.arg_size() && j < it->second.mod.size(); j++)
  {
    PtrTarget t = resolvePointer(G, c, CI.getArgOperand(j));
    if (t.kind != PtrTarget::Var)
      continue;
    if (it->second.ref[j])
      objectVars(G, t, reads);
    if (it->second.mod[j])
      objectVars(G, t, writes);
  }
}

static void analyseGraph(ICFG &G, const Summaries &sums)
{
  const unsigned N = G.N, V = G.V;
  G.safe.assign(N, 1);
  G.phi.assign(N, 0);
  G.userCall.assign(N, 0);
  G.userCallee.assign(N, nullptr);
  G.frameSetup.assign(N, 1);
  G.use.assign(N, BitVector(V));
  G.kill.assign(N, BitVector(V));
  G.assigned.assign(N, BitVector(V));
  G.peers.assign(N, {});
  G.escaped = BitVector(V);
  for (unsigned g = 0; g < V; g++)
    if (G.object(G.varCtx[g], G.var(g).obj).escaped)
      G.escaped.set(g);

  for (unsigned n = 0; n < N; n++)
  {
    const unsigned c = G.nodeCtx[n], b = G.nodeBlock[n];
    const Ctx &ctx = G.ctxs[c];
    const FnInfo &fi = G.fnOf(c);
    const BasicBlock *BB = fi.blocks[b];
    const bool copiedCall = ctx.childAt.count(b);
    G.phi[n] = isa<PHINode>(BB->begin());
    for (const Instruction &I : *BB)
    {
      if (I.isDebugOrPseudoInst())
        continue;
      auto *L = dyn_cast<LoadInst>(&I);
      if (fi.dropped.count(&I))
      {
        // a printed variable is still observed
        if (L)
          if (int g = accessVar(G, c, L->getPointerOperand(), L->getType());
              g >= 0 && !G.kill[n].test(g))
            G.use[n].set(g);
        continue;
      }
      if (G.safe[n] && !regionSafe(G, c, b, I, sums))
        G.safe[n] = 0;
      auto *S = dyn_cast<StoreInst>(&I);
      auto *Br = dyn_cast<BranchInst>(&I);
      if (!isa<AllocaInst>(I) && !(S && isa<Argument>(S->getValueOperand())) &&
          !(Br && Br->isUnconditional()))
        G.frameSetup[n] = 0;

      // effects on variables
      if (L)
      {
        int g = accessVar(G, c, L->getPointerOperand(), L->getType());
        if (g >= 0 && !G.kill[n].test(g))
          G.use[n].set(g);
      }
      else if (S)
      {
        int g = accessVar(G, c, S->getPointerOperand(), S->getValueOperand()->getType());
        if (g >= 0)
        {
          G.kill[n].set(g);
          G.assigned[n].set(g);
        }
      }
      else if (auto *MI = dyn_cast<MemIntrinsic>(&I))
      {
        PtrTarget dst, src;
        if (wholeObjectMem(G, c, *MI, dst, src))
        {
          SmallVector<unsigned, 8> rd, wr;
          if (src.kind == PtrTarget::Var)
            objectVars(G, src, rd);
          objectVars(G, dst, wr);
          for (unsigned g : rd)
            if (!G.kill[n].test(g))
              G.use[n].set(g);
          for (unsigned g : wr)
          {
            G.kill[n].set(g);
            G.assigned[n].set(g);
          }
        }
      }
      else if (auto *CI = dyn_cast<CallInst>(&I);
               CI && isRealCall(*CI) && !(copiedCall && fi.callAt[b] == CI))
      {
        SmallVector<unsigned, 8> reads, writes;
        callEffects(G, c, *CI, sums, reads, writes);
        if (Function *callee = calleeOf(G, c, *CI); callee && !callee->isDeclaration())
        {
          G.userCall[n] = 1;
          G.userCallee[n] = callee;
        }
        for (unsigned g : reads)
          if (!G.kill[n].test(g))
            G.use[n].set(g);
        for (unsigned g : writes)
          G.assigned[n].set(g);    // may-write: assigned, but not a kill
      }

      // nodes this one exchanges SSA values with
      for (const Value *op : I.operands())
      {
        if (isa<Argument>(op))
        {
          if (ctx.parent >= 0)
            G.peers[n].push_back(G.node(ctx.parent, ctx.callBlock));
          continue;
        }
        auto *OI = dyn_cast<Instruction>(op);
        if (!OI || isa<AllocaInst>(OI) || OI->getParent() == BB)
          continue;
        unsigned ob = fi.blockId.lookup(OI->getParent());
        if (auto ch = ctx.childAt.find(ob); ch != ctx.childAt.end() && fi.callAt[ob] == OI)
        {
          // a copied call's result comes from the callee's returns
          for (unsigned r : G.fnOf(ch->second).rets)
            G.peers[n].push_back(G.node(ch->second, r));
          continue;
        }
        G.peers[n].push_back(G.node(c, ob));
      }
      if (copiedCall && fi.callAt[b] == &I)
        continue;                  // its result is tied to the returns instead
      if (isa<AllocaInst>(I))
        continue;                  // a slot is a variable, not a temporary
      for (const User *U : I.users())
        if (auto *UI = cast<Instruction>(U); UI->getParent() != BB && !fi.dropped.count(UI))
          G.peers[n].push_back(G.node(c, fi.blockId.lookup(UI->getParent())));
    }
  }

  // Ordinary liveness over the whole graph, to decide what is live at X. A
  // copy's own variables are dead on entry to it: each call is a fresh frame.
  G.liveIn.assign(N, BitVector(V));
  for (bool changed = true; changed;)
  {
    changed = false;
    for (unsigned n = N; n-- > 0;)
    {
      BitVector in(V);
      for (unsigned s : G.succ[n])
        in |= G.liveIn[s];
      in.reset(G.kill[n]);
      in |= G.use[n];
      if (G.nodeBlock[n] == 0)
      {
        const Ctx &ctx = G.ctxs[G.nodeCtx[n]];
        in.reset(ctx.varBase, ctx.varBase + G.fnOf(G.nodeCtx[n]).vars.size());
      }
      if (in != G.liveIn[n])
      {
        G.liveIn[n] = std::move(in);
        changed = true;
      }
    }
  }
}

// Immediate post-dominators over the graph (Cooper, Harvey & Kennedy), with a
// virtual exit N after every node that has no successor. -1: never reaches it.
static std::vector<int> postDominators(const ICFG &G)
{
  const unsigned N = G.N, EXIT = N;
  // walk the reversed graph from the exit
  std::vector<unsigned> sinks;
  for (unsigned n = 0; n < N; n++)
    if (G.succ[n].empty())
      sinks.push_back(n);
  std::vector<int> po(N + 1, -1);
  std::vector<unsigned> order;
  std::vector<char> seen(N + 1, 0);
  std::vector<std::pair<unsigned, unsigned>> stack{{EXIT, 0}};
  seen[EXIT] = 1;
  while (!stack.empty())
  {
    auto &[n, i] = stack.back();
    unsigned count = n == EXIT ? sinks.size() : G.pred[n].size();
    if (i < count)
    {
      unsigned m = n == EXIT ? sinks[i] : G.pred[n][i];
      i++;
      if (!seen[m])
      {
        seen[m] = 1;
        stack.push_back({m, 0});
      }
      continue;
    }
    po[n] = order.size();
    order.push_back(n);
    stack.pop_back();
  }
  std::vector<int> idom(N + 1, -1);
  idom[EXIT] = EXIT;
  auto intersect = [&](int a, int b) {
    while (a != b)
    {
      while (po[a] < po[b]) a = idom[a];
      while (po[b] < po[a]) b = idom[b];
    }
    return a;
  };
  for (bool changed = true; changed;)
  {
    changed = false;
    for (size_t k = order.size(); k-- > 0;)
    {
      unsigned n = order[k];
      if (n == EXIT)
        continue;
      int best = -1;
      auto consider = [&](unsigned p) {
        if (idom[p] >= 0)
          best = best < 0 ? (int)p : intersect(p, best);
      };
      if (G.succ[n].empty())
        consider(EXIT);
      for (unsigned s : G.succ[n])
        consider(s);
      if (best != idom[n])
      {
        idom[n] = best;
        changed = true;
      }
    }
  }
  return idom;
}

// Backward transfer over one node. With `strong`, a load counts as a use only
// when its value is needed: it feeds a store to a live variable, a branch the
// output is control-dependent on (`branchNeeded`; see regionInputs), or a
// value that does -- followed across nodes, into callees through their
// parameters, and out of them through their returns. Without it, this is
// ordinary liveness. `relevant` is set when the node does anything the output
// depends on, which makes the branches it is control-dependent on needed too.
using NeedSet = DenseSet<std::pair<unsigned, const Instruction *>>;
using ArgSet = DenseSet<std::pair<unsigned, unsigned>>;

static void transferNode(const ICFG &G, unsigned n, BitVector &live, NeedSet &needed,
                         ArgSet &argNeeded, bool strong, const Summaries &sums,
                         bool branchNeeded, bool &relevant)
{
  const unsigned c = G.nodeCtx[n], b = G.nodeBlock[n];
  const Ctx &ctx = G.ctxs[c];
  const FnInfo &fi = G.fnOf(c);
  auto need = [&](const Value *V) {
    if (auto *I = dyn_cast<Instruction>(V))
    {
      if (isa<AllocaInst>(I) || !needed.insert({c, I}).second)
        return;
      // the result of a copied call comes back from the callee's returns
      unsigned ib = fi.blockId.lookup(I->getParent());
      if (fi.callAt[ib] == I)
        if (auto ch = ctx.childAt.find(ib); ch != ctx.childAt.end())
        {
          const FnInfo &cf = G.fnOf(ch->second);
          for (unsigned r : cf.rets)
            needed.insert({ch->second, cf.blocks[r]->getTerminator()});
        }
    }
    else if (auto *A = dyn_cast<Argument>(V))
    {
      if (ctx.parent >= 0)
        argNeeded.insert({c, A->getArgNo()});
    }
  };

  for (const Instruction &I : reverse(*fi.blocks[b]))
  {
    if (I.isDebugOrPseudoInst() || fi.dropped.count(&I))
      continue;
    if (auto *S = dyn_cast<StoreInst>(&I))
    {
      int g = accessVar(G, c, S->getPointerOperand(), S->getValueOperand()->getType());
      if (g >= 0)
      {
        bool wasLive = live.test(g);
        live.reset(g);
        if (wasLive)
        {
          relevant = true;
          need(S->getValueOperand());
          need(S->getPointerOperand());
        }
        continue;
      }
    }
    if (auto *MI = dyn_cast<MemIntrinsic>(&I))
    {
      PtrTarget dst, src;
      if (wholeObjectMem(G, c, *MI, dst, src))
      {
        SmallVector<unsigned, 8> rd, wr;
        objectVars(G, dst, wr);
        if (src.kind == PtrTarget::Var)
          objectVars(G, src, rd);
        bool wasLive = !strong;
        for (unsigned g : wr)
        {
          wasLive |= live.test(g);
          live.reset(g);
        }
        if (wasLive)
        {
          relevant = true;
          for (unsigned g : rd)
            live.set(g);
          for (const Value *op : I.operands())
            need(op);
        }
        continue;
      }
    }
    if (auto ch = ctx.childAt.find(b); ch != ctx.childAt.end() && fi.callAt[b] == &I)
    {
      // a copied call: arguments flow to the callee's parameters
      const CallInst *CI = fi.callAt[b];
      for (unsigned j = 0; j < CI->arg_size(); j++)
        if (!strong || argNeeded.count({ch->second, j}))
        {
          relevant = true;
          need(CI->getArgOperand(j));
        }
      continue;
    }
    bool isNeeded = !strong || needed.count({c, &I}) ||
                    (I.isTerminator() && !isa<ReturnInst>(I) && branchNeeded);
    SmallVector<unsigned, 8> reads, writes;
    if (auto *CI = dyn_cast<CallInst>(&I); CI && isRealCall(*CI))
    {
      callEffects(G, c, *CI, sums, reads, writes);
      for (unsigned g : writes)
        if (live.test(g))
          isNeeded = true;         // may-write: matters, but does not kill
    }
    if (!isNeeded)
      continue;
    relevant = true;
    for (unsigned g : reads)
      live.set(g);
    if (auto *L = dyn_cast<LoadInst>(&I))
    {
      int g = accessVar(G, c, L->getPointerOperand(), L->getType());
      if (g >= 0)
      {
        live.set(g);
        need(L->getPointerOperand());
        continue;
      }
    }
    for (const Value *op : I.operands())
      need(op);
  }
  if (b == 0)
    live.reset(ctx.varBase, ctx.varBase + fi.vars.size());
}

// For each node of region R (exit x), the nodes of R whose branch it is
// control-dependent on: m depends on branch t when one successor of t leads
// to m on every path to x and another may avoid it (Ferrante, Ottenstein &
// Warren, over the region's own graph, with x as its exit). Returns nothing
// when that cannot be decided -- a node that cannot reach x (a dead end or a
// loop with no way out) leaves post-dominance undefined -- and the caller then
// treats every branch as needed, as before. Also nothing for a branch it does
// not understand (anything but br/switch): `opaque` marks those as needed.
static std::optional<std::vector<SmallVector<unsigned, 4>>>
regionControlDeps(const ICFG &G, const std::vector<unsigned> &R, const std::vector<int> &pos,
                  unsigned x, std::vector<char> &opaque)
{
  const unsigned K = R.size(), X = K;          // index K stands for x
  auto idx = [&](unsigned node) { return node == x ? X : (unsigned)pos[node]; };

  // every node must reach x
  std::vector<SmallVector<unsigned, 2>> rpred(K + 1);
  for (unsigned i = 0; i < K; i++)
    for (unsigned s : G.succ[R[i]])
      rpred[idx(s)].push_back(i);
  std::vector<char> reaches(K + 1, 0);
  std::vector<unsigned> work{X};
  reaches[X] = 1;
  while (!work.empty())
  {
    unsigned k = work.back();
    work.pop_back();
    for (unsigned p : rpred[k])
      if (!reaches[p])
      {
        reaches[p] = 1;
        work.push_back(p);
      }
  }
  for (unsigned i = 0; i < K; i++)
    if (!reaches[i])
      return std::nullopt;

  // post-dominator sets, as the greatest fixpoint of pdom(i) = {i} + meet of
  // its successors' (well defined now that everything reaches x)
  std::vector<BitVector> pdom(K + 1, BitVector(K + 1, true));
  pdom[X] = BitVector(K + 1);
  pdom[X].set(X);
  for (bool changed = true; changed;)
  {
    changed = false;
    for (unsigned i = K; i-- > 0;)
    {
      BitVector p(K + 1, true);
      for (unsigned s : G.succ[R[i]])
        p &= pdom[idx(s)];
      p.set(i);
      if (p != pdom[i])
      {
        pdom[i] = std::move(p);
        changed = true;
      }
    }
  }

  std::vector<SmallVector<unsigned, 4>> deps(K);
  opaque.assign(K, 0);
  for (unsigned t = 0; t < K; t++)
  {
    SmallVector<unsigned, 2> succs;
    for (unsigned s : G.succ[R[t]])
      if (std::find(succs.begin(), succs.end(), idx(s)) == succs.end())
        succs.push_back(idx(s));
    if (succs.size() < 2)
      continue;                                // no choice made here
    const Instruction *T = G.fnOf(G.nodeCtx[R[t]]).blocks[G.nodeBlock[R[t]]]->getTerminator();
    if (!isa<BranchInst>(T) && !isa<SwitchInst>(T))
    {
      opaque[t] = 1;                           // not understood: always needed
      continue;
    }
    BitVector strict = pdom[t];
    strict.reset(t);
    BitVector dep(K + 1);
    for (unsigned s : succs)
      dep |= pdom[s];
    dep.reset(strict);
    dep.reset(X);
    for (unsigned m : dep.set_bits())
      deps[m].push_back(t);
  }
  return deps;
}

// Variables whose value on entry to the region can reach output `v` at the
// exit. R[0] is the entry; pos maps a node to its index in R.
//
// With `strong`, a branch is needed only when the output is control-dependent
// on it: when some node doing something the output depends on (a store to a
// live variable, a needed value, a needed branch) is control-dependent on it.
// A loop's exit test that only decides how long the region runs, not what it
// leaves in v, then contributes no inputs -- `for (i < n) ...; v = 0;` is not
// v = f(n). Where control dependence cannot be decided, every branch counts.
static BitVector regionInputs(const ICFG &G, const std::vector<unsigned> &R,
                              const std::vector<int> &pos, unsigned x, unsigned v,
                              bool strong, const Summaries &sums,
                              std::vector<char> *relevantOut = nullptr)
{
  const unsigned K = R.size();
  std::vector<char> opaque;
  std::optional<std::vector<SmallVector<unsigned, 4>>> deps;
  if (strong)
    deps = regionControlDeps(G, R, pos, x, opaque);
  // without control dependence (not strong, or undecidable): every branch
  std::vector<char> branchNeeded(K, deps ? 0 : 1);
  if (deps)
    for (unsigned t = 0; t < K; t++)
      branchNeeded[t] = opaque[t];
  std::vector<char> relevant(K, 0);

  std::vector<BitVector> in(K, BitVector(G.V));
  NeedSet needed;
  ArgSet argNeeded;
  for (bool changed = true; changed;)
  {
    changed = false;
    size_t facts = needed.size() + argNeeded.size();
    for (size_t i = K; i-- > 0;)
    {
      BitVector live(G.V);
      for (unsigned s : G.succ[R[i]])
      {
        if (s == x)
          live.set(v);
        else
          live |= in[pos[s]];
      }
      bool rel = false;
      transferNode(G, R[i], live, needed, argNeeded, strong, sums, branchNeeded[i], rel);
      if (rel && !relevant[i])
      {
        relevant[i] = 1;
        changed = true;
      }
      if (live != in[i])
      {
        in[i] = std::move(live);
        changed = true;
      }
    }
    if (needed.size() + argNeeded.size() != facts)
      changed = true;
    if (deps)
      for (unsigned m = 0; m < K; m++)
        if (relevant[m])
          for (unsigned t : (*deps)[m])
            if (!branchNeeded[t])
            {
              branchNeeded[t] = 1;
              changed = true;
            }
  }
  if (relevantOut)
    *relevantOut = std::move(relevant);   // per position in R: see regionKind
  return in[0];
}

// ── CANDIDATES ─────────────────────────────────────────────────────────────

struct RegionSegment
{
  std::string func, file;
  unsigned lo = 0, hi = 0;
};

struct RegionCandidate
{
  unsigned graph = 0;                    // the ICFG it was found in
  std::vector<unsigned> nodes;           // R; nodes[0] is the entry
  unsigned entry = 0, exit = 0;          // nodes
  unsigned in = 0, out = 0;              // variables
  unsigned top = 0;                      // shallowest frame the extraction builds
  std::vector<std::string> nodeKeys;     // sorted, relative to `top`
  std::string topFunc, where, inName, outName;
  const char *kind = "";                 // why it qualified: see regionKind
  const char *outcome = "";              // what became of it: see writeStats
  unsigned frames = 0;                   // function copies the region runs in
  int sampleCrashes = 0, sampleTimeouts = 0;   // children lost: see sampleRegion
  std::vector<double> exec;              // s per input, in the child; -1: no value
  double sampleWall = 0;                 // s, sampling with forks and pipes
  double execTotal = 0, execMax = 0;     // s, the region itself, in the child
  double classifyTime = 0, matchTime = 0;   // s, closed form/degenerate; database
  std::vector<RegionSegment> segments;
  bool outUnsigned = false;
  std::string wrapper;
  SEQ values;
  std::string closedForm;                // set instead of matches: see closedFormOf
  std::vector<std::pair<std::string, SequenceTransform>> matches;
};

struct RegionStats
{
  unsigned functions = 0, optimised = 0, tooLarge = 0, copies = 0, examined = 0, regions = 0;
  unsigned candidates = 0, unbuilt = 0, failed = 0, degenerate = 0;
  unsigned redundant = 0, matched = 0, unmatched = 0, linear = 0, closed = 0;
  // the filter, by reason. Per region (the whole-region test, see regionKind):
  // what passed, by tag, and what was skipped as straight-line. Per output
  // (judged again on what that output depends on): outputs of a passing
  // region dropped because what qualified it does not feed them, by the
  // region's tag. (`linear` above is the sum of all the skips, mixing the two.)
  unsigned regionRecursion = 0, regionLoop = 0, regionIterating = 0;
  unsigned skipStraight = 0, skipStraightInterproc = 0;
  unsigned incidentalRecursion = 0, incidentalLoop = 0, incidentalIterating = 0;
};

// A copy's position below `top`, by the call blocks leading to it, so the same
// region found under different roots gets the same name.
static std::string relPath(const ICFG &G, unsigned top, unsigned c)
{
  std::string path;
  for (unsigned x = c; x != top; x = G.ctxs[x].parent)
    path = "/" + std::to_string(G.ctxs[x].callBlock) + path;
  return path;
}

static std::string displayName(const ICFG &G, unsigned top, unsigned g)
{
  unsigned c = G.varCtx[g];
  if (c == top)
    return G.var(g).name;
  return G.fnOf(c).name + "[" + std::to_string(G.ctxs[c].depth - G.ctxs[top].depth) +
         "]::" + G.var(g).name;
}

// Source lines of a block, attributing inlined code to the line of the call
// it was inlined at, so a range stays within the function's own text.
static void blockLines(const BasicBlock *BB, unsigned &lo, unsigned &hi)
{
  for (const Instruction &I : *BB)
  {
    if (I.isDebugOrPseudoInst())
      continue;
    const DILocation *loc = I.getDebugLoc().get();
    while (loc && loc->getInlinedAt())
      loc = loc->getInlinedAt();
    if (loc && loc->getLine())
    {
      lo = lo ? std::min(lo, loc->getLine()) : loc->getLine();
      hi = std::max(hi, loc->getLine());
    }
  }
}

static std::string segmentWhere(const RegionSegment &s, bool withFile)
{
  std::string w = (withFile ? (s.file.empty() ? "<no debug info>" : s.file) : "");
  if (s.lo)
    w += ":" + std::to_string(s.lo) + (s.hi != s.lo ? "-" + std::to_string(s.hi) : "");
  return w;
}

// What a call can hide, per function: whether it is recursive (on a cycle of
// the call graph) and whether it may iterate at all (a loop in its body,
// recursion, or a call to a function that may iterate). Library functions
// that are only declared (`abs`, `pow`) do neither.
struct CallShape
{
  DenseSet<const Function *> recursive, iterates;
};

static CallShape callShapeOf(Module &M)
{
  CallShape s;
  CallGraph CG(M);
  for (scc_iterator<CallGraph *> I = scc_begin(&CG); !I.isAtEnd(); ++I)   // callees first
  {
    const bool rec = I.hasCycle();
    bool it = rec;
    for (CallGraphNode *N : *I)
    {
      Function *F = N->getFunction();
      if (!F || F->isDeclaration())
        continue;
      for (scc_iterator<Function *> B = scc_begin(F); !it && !B.isAtEnd(); ++B)
        it = B.hasCycle();
      for (const auto &edge : *N)
        if (Function *callee = edge.second->getFunction(); callee && s.iterates.count(callee))
          it = true;
    }
    for (CallGraphNode *N : *I)
      if (Function *F = N->getFunction(); F && !F->isDeclaration())
      {
        if (rec)
          s.recursive.insert(F);
        if (it)
          s.iterates.insert(F);
      }
  }
  return s;
}

// Why a region is worth sampling, judged on the code as if every call in it
// were inlined: the graph already holds the callees it copies, so a loop
// inside one is a cycle of the region. In order of preference:
//   "recursion"          it calls a recursive function (a copy or not), and
//                        the call returns inside the region
//   "loop"               it contains a cycle
//   "iterating-callee"   it calls, without copying, a function that may iterate
// and otherwise it is straight-line once inlined, which only the env switches
// admit (see findRegions):
//   "straight-interproc" ... spread over more than one function
//   "straight"           ... inside one function
// Merely setting up a callee's frame (allocas and parameter spills) is not
// running its code.
//
// Without `rel` this judges the whole region: the cheap test every region
// must pass before its outputs are analysed. With `rel` (per position in R,
// from regionInputs) only what one output depends on counts, so a loop or call
// that merely sits between the input and the output does not qualify it:
// `if (val > 31) val = 31; for (...) factor2 *= 2;` is not a loop for `val`.
static const char *regionKind(const ICFG &G, const std::vector<unsigned> &R,
                              const std::vector<char> &inR, unsigned x,
                              const std::vector<char> *rel = nullptr)
{
  auto counts = [&](size_t i) { return !rel || (*rel)[i]; };
  const unsigned ce = G.nodeCtx[R[0]];
  bool rec = false, iter = false, inter = false;
  for (size_t i = 0; i < R.size(); i++)
  {
    const unsigned n = R[i];
    if (counts(i) && G.nodeCtx[n] != ce && !G.frameSetup[n])
      inter = true;
    // a call it makes to a copy: recursion only if the call is in the region
    // and returns inside it. Passing a value back out of a recursive frame,
    // running a few lines of a function on a call cycle, or passing an
    // argument into a recursive call and stopping at the callee's entry
    // (`from = f(other)`, `from` the callee's parameter) is not. With `rel`,
    // the call counts if it or anything in the callee's frames is relevant:
    // the call node itself is relevant only when an argument is needed.
    auto call = G.ctxs[G.nodeCtx[n]].childAt.find(G.nodeBlock[n]);
    if (call != G.ctxs[G.nodeCtx[n]].childAt.end() && !G.ancestorOrSelf(call->second, G.nodeCtx[x]) &&
        G.shape->recursive.count(G.fnOf(call->second).F))
    {
      bool used = counts(i);
      for (size_t k = 0; k < R.size() && !used; k++)
        used = (*rel)[k] && G.ancestorOrSelf(call->second, G.nodeCtx[R[k]]);
      rec |= used;
    }
    if (G.userCall[n] && counts(i))
    {
      inter = true;
      if (const Function *F = G.userCallee[n])
      {
        rec |= G.shape->recursive.count(F) > 0;
        iter |= G.shape->iterates.count(F) > 0;
      }
    }
  }
  if (rec)
    return "recursion";
  bool cycle = false;
  if (!rel)
  {
    // any cycle: Kahn's algorithm fails to order every node
    DenseMap<unsigned, unsigned> indeg;
    for (unsigned n : R)
      for (unsigned s : G.succ[n])
        if (inR[s])
          indeg[s]++;
    std::vector<unsigned> ready;
    for (unsigned n : R)
      if (!indeg.lookup(n))
        ready.push_back(n);
    size_t ordered = 0;
    while (!ready.empty())
    {
      unsigned n = ready.back();
      ready.pop_back();
      ordered++;
      for (unsigned s : G.succ[n])
        if (inR[s] && --indeg[s] == 0)
          ready.push_back(s);
    }
    cycle = ordered != R.size();
  }
  else
  {
    // a relevant node on a cycle of the region (the cycle itself may run
    // through irrelevant nodes, e.g. the loop test): it reaches itself
    std::vector<char> seen(G.N, 0);
    std::vector<unsigned> work;
    for (size_t i = 0; i < R.size() && !cycle; i++)
    {
      if (!(*rel)[i])
        continue;
      for (unsigned n : work)
        seen[n] = 0;
      work.clear();
      for (unsigned s : G.succ[R[i]])
        if (inR[s] && !seen[s])
        {
          seen[s] = 1;
          work.push_back(s);
        }
      for (size_t k = 0; k < work.size() && !cycle; k++)
      {
        cycle = work[k] == R[i];
        for (unsigned s : G.succ[work[k]])
          if (inR[s] && !seen[s])
          {
            seen[s] = 1;
            work.push_back(s);
          }
      }
      for (unsigned n : work)
        seen[n] = 0;
    }
  }
  if (cycle)
    return "loop";
  if (iter)
    return "iterating-callee";
  return inter ? "straight-interproc" : "straight";
}

static void findRegions(const ICFG &G, unsigned graphIdx, bool strict, bool allowLinear,
                        bool allowInterproc,
                        const Summaries &sums, RegionStats &st,
                        std::unordered_set<std::string> &seen,
                        std::vector<RegionCandidate> &out)
{
  const unsigned N = G.N;
  std::vector<int> ipdom = postDominators(G);
  std::vector<char> inR(N, 0);
  std::vector<int> pos(N, -1);
  std::vector<unsigned> R;
  for (unsigned e = 0; e < N; e++)
  {
    if (!G.safe[e] || G.phi[e] || G.nodeBlock[e] == 0)
      continue;
    unsigned walked = 0;
    for (int xi = ipdom[e]; xi >= 0 && xi != (int)N && walked < REGION_MAX_EXIT_WALK;
         xi = ipdom[xi], walked++)
    {
      const unsigned x = xi;
      st.examined++;
      if (G.phi[x] || G.nodeBlock[x] == 0)
        continue;                  // the exit edge would carry a temporary

      // R = everything reachable from E without passing through X
      for (unsigned n : R)
        inR[n] = 0;
      R.assign(1, e);
      inR[e] = 1;
      bool ok = true, reachesExit = false;
      for (size_t k = 0; k < R.size() && ok; k++)
        for (unsigned s : G.succ[R[k]])
        {
          if (s == x)
            reachesExit = true;
          else if (!inR[s])
          {
            if (!G.safe[s] || R.size() >= REGION_MAX_NODES)
            {
              ok = false;
              break;
            }
            inR[s] = 1;
            R.push_back(s);
          }
        }
      if (!ok || !reachesExit)
        continue;
      // single entry, and no temporary crossing the boundary
      for (unsigned n : R)
      {
        if (n != e)
          for (unsigned p : G.pred[n])
            ok &= (bool)inR[p];
        for (unsigned peer : G.peers[n])
          ok &= (bool)inR[peer];
      }
      if (!ok)
        continue;
      st.regions++;
      const char *kind = regionKind(G, R, inR, x);
      const bool straight = !strcmp(kind, "straight"), interproc = !strcmp(kind, "straight-interproc");
      if ((straight || interproc) && !allowLinear && !(interproc && allowInterproc))
      {
        st.linear++;
        (straight ? st.skipStraight : st.skipStraightInterproc)++;
        continue;
      }
      if (!strcmp(kind, "recursion"))
        st.regionRecursion++;
      else if (!strcmp(kind, "loop"))
        st.regionLoop++;
      else if (!strcmp(kind, "iterating-callee"))
        st.regionIterating++;

      const unsigned cx = G.nodeCtx[x];
      BitVector assigned(G.V);
      for (unsigned n : R)
        assigned |= G.assigned[n];
      BitVector liveOut = G.liveIn[x];
      liveOut |= G.escaped;
      liveOut &= assigned;
      for (unsigned g : liveOut.set_bits())
        if (!G.ancestorOrSelf(G.varCtx[g], cx))
          liveOut.reset(g);        // that frame is gone by X
      if (strict && liveOut.count() != 1)
        continue;

      for (unsigned v : liveOut.set_bits())
      {
        const RegionVar &ov = G.var(v);
        if (!ov.isInt || !(ov.isSource || ov.isRetval || ov.isValue))
          continue;
        for (unsigned i = 0; i < R.size(); i++)
          pos[R[i]] = i;
        std::vector<char> relevant;
        BitVector ins = regionInputs(G, R, pos, x, v, !strict, sums, &relevant);
        for (unsigned n : R)
          pos[n] = -1;
        for (unsigned g : ins.set_bits())
          if (G.target[g].kind != PtrTarget::None)
            ins.reset(g);          // fixed by the call path: frame structure
        if (ins.count() != 1)
          continue;
        const unsigned u = ins.find_first();
        if (!G.var(u).isInt || !(G.var(u).isSource || G.var(u).isValue))
          continue;
        // judged again on only what this output depends on
        const char *okind = regionKind(G, R, inR, x, &relevant);
        const bool ostraight = !strcmp(okind, "straight"),
                   ointerproc = !strcmp(okind, "straight-interproc");
        if ((ostraight || ointerproc) && !allowLinear && !(ointerproc && allowInterproc))
        {
          st.linear++;
          if (!strcmp(kind, "recursion"))
            st.incidentalRecursion++;
          else if (!strcmp(kind, "loop"))
            st.incidentalLoop++;
          else if (!strcmp(kind, "iterating-callee"))
            st.incidentalIterating++;
          continue;
        }

        // the shallowest frame involved: every frame the region runs in, the
        // input's and output's, and those its pointers point into
        unsigned top = cx;
        std::vector<unsigned> frames;
        for (unsigned n : R)
          if (std::find(frames.begin(), frames.end(), G.nodeCtx[n]) == frames.end())
            frames.push_back(G.nodeCtx[n]);
        for (unsigned c : frames)
        {
          top = G.lca(top, c);
          const unsigned base = G.ctxs[c].varBase;
          for (unsigned j = 0; j < G.fnOf(c).vars.size(); j++)
            if (G.target[base + j].kind == PtrTarget::Var)
              top = G.lca(top, G.target[base + j].ctx);
        }
        top = G.lca(top, G.varCtx[u]);
        top = G.lca(top, G.varCtx[v]);

        RegionCandidate cand;
        auto nodeKey = [&](unsigned n) {
          return relPath(G, top, G.nodeCtx[n]) + ":" + std::to_string(G.nodeBlock[n]);
        };
        auto varKey = [&](unsigned g) {
          return relPath(G, top, G.varCtx[g]) + "#" +
                 std::to_string(g - G.ctxs[G.varCtx[g]].varBase);
        };
        for (unsigned n : R)
          cand.nodeKeys.push_back(nodeKey(n));
        std::sort(cand.nodeKeys.begin(), cand.nodeKeys.end());
        std::string key = G.fnOf(top).F->getName().str() + "|E" + nodeKey(e) + "|X" +
                          nodeKey(x) + "|in" + varKey(u) + "|out" + varKey(v);
        for (const std::string &k : cand.nodeKeys)
          key += "|" + k;
        if (!seen.insert(key).second)
          continue;                // the same region, found in another copy

        cand.graph = graphIdx;
        cand.kind = okind;
        cand.frames = frames.size();
        cand.nodes = R;
        cand.entry = e;
        cand.exit = x;
        cand.in = u;
        cand.out = v;
        cand.top = top;
        cand.topFunc = G.fnOf(top).name;
        cand.inName = displayName(G, top, u);
        cand.outName = displayName(G, top, v);
        cand.outUnsigned = ov.isUnsigned;
        // one source segment per function, shallowest first
        std::sort(frames.begin(), frames.end(), [&G](unsigned a, unsigned b) {
          return std::make_pair(G.ctxs[a].depth, a) < std::make_pair(G.ctxs[b].depth, b);
        });
        for (unsigned c : frames)
        {
          const FnInfo &fi = G.fnOf(c);
          auto seg = std::find_if(cand.segments.begin(), cand.segments.end(),
                                  [&fi](const RegionSegment &s) { return s.func == fi.name; });
          if (seg == cand.segments.end())
          {
            cand.segments.push_back({fi.name, fi.file, 0, 0});
            seg = cand.segments.end() - 1;
          }
          for (unsigned n : R)
            if (G.nodeCtx[n] == c)
              blockLines(fi.blocks[G.nodeBlock[n]], seg->lo, seg->hi);
        }
        if (cand.segments.size() == 1)
          cand.where = segmentWhere(cand.segments[0], true) + " in " + cand.segments[0].func + "()";
        else
        {
          bool oneFile = std::all_of(cand.segments.begin(), cand.segments.end(),
                                     [&](const RegionSegment &s) { return s.file == cand.segments[0].file; });
          if (oneFile)
            cand.where = (cand.segments[0].file.empty() ? "<no debug info>" : cand.segments[0].file) + ": ";
          for (size_t i = 0; i < cand.segments.size(); i++)
            cand.where += (i ? " -> " : "") +
                          (oneFile ? cand.segments[i].func + "()" + segmentWhere(cand.segments[i], false)
                                   : segmentWhere(cand.segments[i], true) + " in " +
                                         cand.segments[i].func + "()");
        }
        out.push_back(std::move(cand));
      }
    }
  }
}

// ── EXTRACTION ─────────────────────────────────────────────────────────────

static sigjmp_buf g_regionJmp;
static volatile long long g_regionValue;

// Called by JIT'd code on reaching a region's exit, from however many frames
// deep: hand over the output and unwind them all.
extern "C" void __oeis_region_exit(long long v)
{
  g_regionValue = v;
  siglongjmp(g_regionJmp, 1);
}

// Symbols the module uses but neither it nor this process defines --
// functions written in assembly (.S files), data from a dropped .incbin --
// all resolve to one inaccessible page. A region that calls or reads one
// faults in its sampling child, which costs that input only; without this
// the first unresolved symbol fails the lookup of every region in the module.
class TrapPageGenerator : public DefinitionGenerator
{
  ExecutorAddr page;

public:
  TrapPageGenerator()
  {
    void *p = mmap(nullptr, 4096, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    page = ExecutorAddr::fromPtr(p == MAP_FAILED ? nullptr : p);
  }
  Error tryToGenerate(LookupState &, LookupKind, JITDylib &JD, JITDylibLookupFlags,
                      const SymbolLookupSet &symbols) override
  {
    SymbolMap trap;
    for (const auto &[name, flags] : symbols)
      if (flags != SymbolLookupFlags::WeaklyReferencedSymbol)   // those stay null
        trap[name] = {page, JITSymbolFlags::Exported};
    return JD.define(absoluteSymbols(std::move(trap)));
  }
};

// `i64 name(i64 x)`: the region alone, over private copies of the functions
// whose frames it touches (see the banner). Returns nullptr if anything about
// the copy does not verify. Must run after debug info is stripped.
static Function *buildRegionProgram(Module &M, const ICFG &G, const RegionCandidate &cand,
                                    unsigned id, Function *exitHook)
{
  LLVMContext &lc = M.getContext();
  Type *I64 = Type::getInt64Ty(lc), *I1 = Type::getInt1Ty(lc), *I8 = Type::getInt8Ty(lc);
  PointerType *Ptr = PointerType::getUnqual(lc);
  const std::string pre = "__oeis_r" + std::to_string(id) + "_";
  const unsigned ce = G.nodeCtx[cand.entry], cx = G.nodeCtx[cand.exit];
  const unsigned xb = G.nodeBlock[cand.exit];
  std::vector<char> inR(G.N, 0);
  for (unsigned n : cand.nodes)
    inR[n] = 1;

  // frames on the stack at E, from the top down
  std::vector<unsigned> chain;
  for (unsigned c = ce;; c = G.ctxs[c].parent)
  {
    chain.push_back(c);
    if (c == cand.top)
      break;
  }
  std::reverse(chain.begin(), chain.end());
  std::map<unsigned, int> nextOnChain;
  for (size_t i = 0; i < chain.size(); i++)
    nextOnChain[chain[i]] = i + 1 < chain.size() ? (int)chain[i + 1] : -1;

  // every frame that needs a copy: all on a path from the top to one the
  // region runs in, or holding its input or output
  std::set<unsigned> frames(chain.begin(), chain.end());
  auto addPath = [&](unsigned c) {
    for (unsigned x = c; x != cand.top; x = G.ctxs[x].parent)
      frames.insert(x);
  };
  for (unsigned n : cand.nodes)
    addPath(G.nodeCtx[n]);
  addPath(cx);
  addPath(G.varCtx[cand.in]);
  addPath(G.varCtx[cand.out]);

  auto *inVal = new GlobalVariable(M, I64, false, GlobalValue::InternalLinkage,
                                   ConstantInt::get(I64, 0), pre + "in");
  std::map<unsigned, Function *> clone;
  std::map<unsigned, std::unique_ptr<ValueToValueMapTy>> vmaps;
  std::map<unsigned, GlobalVariable *> table, resume;
  for (unsigned c : frames)
  {
    const FnInfo &fi = G.fnOf(c);
    vmaps[c] = std::make_unique<ValueToValueMapTy>();
    clone[c] = CloneFunction(fi.F, *vmaps[c]);
    clone[c]->setName(pre + "f" + std::to_string(c));
    clone[c]->setLinkage(GlobalValue::InternalLinkage);
    clone[c]->setComdat(nullptr);
    // each entry publishes its objects' addresses, so other frames can find
    // the object a pointer refers to, and the exit can find the output
    auto *T = ArrayType::get(Ptr, std::max<size_t>(1, fi.objs.size()));
    table[c] = new GlobalVariable(M, T, false, GlobalValue::InternalLinkage,
                                  ConstantAggregateZero::get(T), pre + "t" + std::to_string(c));
  }
  for (unsigned c : chain)
    resume[c] = new GlobalVariable(M, I1, false, GlobalValue::InternalLinkage,
                                   ConstantInt::getFalse(lc), pre + "go" + std::to_string(c));
  // the address of byte `off` of object `o` of frame c, as published
  auto objAddr = [&](IRBuilder<> &B, unsigned c, unsigned o, uint64_t off) -> Value * {
    if (!table.count(c))
      return nullptr;
    Value *at = B.CreateConstInBoundsGEP2_32(table[c]->getValueType(), table[c], 0, o);
    Value *p = B.CreateLoad(Ptr, at);
    return off ? B.CreateConstInBoundsGEP1_64(I8, p, off) : p;
  };
  auto varAddr = [&](IRBuilder<> &B, unsigned g) -> Value * {
    const RegionVar &v = G.var(g);
    return objAddr(B, G.varCtx[g], v.obj, v.offset);
  };

  for (unsigned c : frames)
  {
    const FnInfo &fi = G.fnOf(c);
    const Ctx &ctx = G.ctxs[c];
    Function *C = clone[c];
    ValueToValueMapTy &VM = *vmaps[c];

    // output calls and what only feeds them are not part of any region
    std::vector<Instruction *> gone;
    for (const Instruction *I : fi.dropped)
      if (auto *CI = dyn_cast_or_null<Instruction>(VM.lookup(I)))
        gone.push_back(CI);
    for (Instruction *I : gone)
      if (!I->getType()->isVoidTy())
        I->replaceAllUsesWith(PoisonValue::get(I->getType()));
    for (Instruction *I : gone)
      I->eraseFromParent();

    auto cb = [&](unsigned b) { return cast<BasicBlock>(VM[fi.blocks[b]]); };
    DenseMap<const BasicBlock *, unsigned> origOf;
    for (unsigned b = 0; b < fi.blocks.size(); b++)
      origOf[cb(b)] = b;

    // blocks kept: the region's, the frame's allocas, and the call nodes the
    // region returns through or the chain descends through
    std::vector<char> keep(fi.blocks.size(), 0);
    for (unsigned b = 0; b < fi.blocks.size(); b++)
      keep[b] = inR[G.node(c, b)];
    for (auto [b, d] : ctx.childAt)
    {
      if (!frames.count(d))
        continue;
      bool returnsIntoRegion = false;
      for (unsigned r : G.fnOf(d).rets)
        returnsIntoRegion |= (bool)inR[G.node(d, r)];
      if (returnsIntoRegion || (nextOnChain.count(c) && nextOnChain[c] == (int)d))
        keep[b] = 1;
    }
    if (c == cx && keep[xb])
      return nullptr;
    const bool keepRest = keep[0];

    // block 0 -> [allocas] + rest
    BasicBlock *B0 = cb(0);
    Instruction *firstNonAlloca = nullptr;
    for (Instruction &I : *B0)
      if (!isa<AllocaInst>(I) && !I.isDebugOrPseudoInst())
      {
        firstNonAlloca = &I;
        break;
      }
    BasicBlock *rest = B0->splitBasicBlock(firstNonAlloca->getIterator(), "__oeis_body");
    origOf[rest] = 0;
    origOf.erase(B0);

    BasicBlock *dead = BasicBlock::Create(lc, "__oeis_dead", C);
    IRBuilder<>(dead).CreateUnreachable();
    BasicBlock *exitBB = nullptr;
    if (c == cx)
    {
      exitBB = BasicBlock::Create(lc, "__oeis_exit", C);
      IRBuilder<> B(exitBB);
      Value *v = B.CreateLoad(G.var(cand.out).type, varAddr(B, cand.out));
      v = cand.outUnsigned ? B.CreateZExtOrTrunc(v, I64) : B.CreateSExtOrTrunc(v, I64);
      B.CreateCall(exitHook, {v});
      B.CreateUnreachable();
    }
    BasicBlock *Xc = c == cx ? cb(xb) : nullptr;

    // redirect: X -> exit, anything not kept -> dead
    std::vector<BasicBlock *> keptBlocks;
    for (unsigned b = 1; b < fi.blocks.size(); b++)
      if (keep[b])
        keptBlocks.push_back(cb(b));
    if (keepRest)
      keptBlocks.push_back(rest);
    for (BasicBlock *BB : keptBlocks)
    {
      Instruction *T = BB->getTerminator();
      for (unsigned k = 0; k < T->getNumSuccessors(); k++)
      {
        BasicBlock *S = T->getSuccessor(k);
        if (S == Xc)
          T->setSuccessor(k, exitBB);
        else if (auto it = origOf.find(S); it == origOf.end() || !keep[it->second] ||
                                           it->second == 0)
          T->setSuccessor(k, dead);
      }
    }
    // calls into copied frames go to their copies
    for (auto [b, d] : ctx.childAt)
      if (keep[b] && frames.count(d))
        cast<CallInst>(VM[fi.callAt[b]])->setCalledOperand(clone[d]);

    // entry: publish the frame, then resume or run normally
    B0->getTerminator()->eraseFromParent();
    IRBuilder<> B(B0);
    for (unsigned o = 0; o < fi.objs.size(); o++)
    {
      Value *addr;
      if (fi.objs[o].slot)
        addr = VM[fi.objs[o].slot];
      else
      {
        // a stand-in: storage of its own for this copy
        auto *T = ArrayType::get(I8, fi.objs[o].size);
        auto *buf = new GlobalVariable(M, T, false, GlobalValue::InternalLinkage,
                                       ConstantAggregateZero::get(T),
                                       pre + "s" + std::to_string(c) + "_" + std::to_string(o));
        buf->setAlignment(Align(16));
        addr = buf;
      }
      B.CreateStore(addr, B.CreateConstInBoundsGEP2_32(table[c]->getValueType(), table[c], 0, o));
    }
    BasicBlock *resumeBB = nullptr;
    if (resume.count(c))
    {
      resumeBB = BasicBlock::Create(lc, "__oeis_resume", C);
      B.CreateCondBr(B.CreateLoad(I1, resume[c]), resumeBB, keepRest ? rest : dead);
      IRBuilder<> RB(resumeBB);
      RB.CreateStore(ConstantInt::getFalse(lc), resume[c]);
      for (unsigned j = 0; j < fi.vars.size(); j++)
      {
        const unsigned g = ctx.varBase + j;
        Type *T = fi.vars[j].type;
        Value *val = nullptr;
        const PtrTarget &t = G.target[g];
        if (g == cand.in)
          val = RB.CreateTrunc(RB.CreateLoad(I64, inVal), T);
        else if (t.kind == PtrTarget::Var)
          val = objAddr(RB, t.ctx, t.obj, t.off);
        else if (t.kind == PtrTarget::Func)
          val = t.fn;
        RB.CreateStore(val ? val : Constant::getNullValue(T), varAddr(RB, g));
      }
      BasicBlock *to;
      if (c == ce)
        to = cb(G.nodeBlock[cand.entry]);
      else
      {
        to = nullptr;
        for (auto [b, d] : ctx.childAt)
          if ((int)d == nextOnChain[c])
            to = cb(b);
      }
      if (!to)
        return nullptr;
      RB.CreateBr(to);
    }
    else
      B.CreateBr(keepRest ? rest : dead);

    // drop everything else
    std::vector<BasicBlock *> doomed;
    for (unsigned b = 1; b < fi.blocks.size(); b++)
      if (!keep[b])
        doomed.push_back(cb(b));
    if (!keepRest)
      doomed.push_back(rest);
    for (BasicBlock *BB : doomed)
      for (Instruction &I : *BB)
        if (!I.getType()->isVoidTy())
          I.replaceAllUsesWith(PoisonValue::get(I.getType()));
    for (BasicBlock *BB : doomed)
      BB->dropAllReferences();
    for (BasicBlock *BB : doomed)
      BB->eraseFromParent();

    // the call the chain resumes through: its arguments are not computed on
    // the resume path, and the callee's resumed copy does not read them
    if (resumeBB && c != ce)
    {
      BasicBlock *glue = resumeBB->getTerminator()->getSuccessor(0);
      auto *CI = cast<CallInst>(&*glue->getFirstNonPHIOrDbg());
      SmallVector<BasicBlock *, 4> preds(predecessors(glue));
      for (unsigned k = 0; k < CI->arg_size(); k++)
      {
        Value *A = CI->getArgOperand(k);
        if (isa<Constant>(A) && !isa<UndefValue>(A))
          continue;
        Constant *null = Constant::getNullValue(A->getType());
        if (preds.size() == 1)
        {
          CI->setArgOperand(k, null);
          continue;
        }
        IRBuilder<> PB(glue, glue->begin());
        PHINode *phi = PB.CreatePHI(A->getType(), preds.size());
        for (BasicBlock *P : preds)
          phi->addIncoming(P == resumeBB ? null : A, P);
        CI->setArgOperand(k, phi);
      }
    }
    removeUnreachableBlocks(*C);
    if (verifyFunction(*C, &errs()))
      return nullptr;
  }

  Function *W = Function::Create(FunctionType::get(I64, {I64}, false),
                                 GlobalValue::ExternalLinkage,
                                 "__oeis_region_" + std::to_string(id), M);
  IRBuilder<> WB(BasicBlock::Create(lc, "entry", W));
  WB.CreateStore(W->getArg(0), inVal);
  for (unsigned c : chain)
    WB.CreateStore(ConstantInt::getTrue(lc), resume[c]);
  std::vector<Value *> args;
  for (Argument &A : clone[cand.top]->args())
    args.push_back(Constant::getNullValue(A.getType()));
  WB.CreateCall(clone[cand.top], args);
  WB.CreateRet(ConstantInt::get(I64, OptI64::NONE));   // X was never reached
  if (verifyFunction(*W, &errs()))
    return nullptr;
  return W;
}

// Reduce M to the region programs and what they reference. LLJIT compiles a
// whole module at the first lookup, and the rest of a real program refers to
// externals (project libraries, I/O) the JIT cannot resolve; a region can only
// reach summarised functions and read-only globals, so everything else can go.
static void pruneModuleTo(Module &M, const std::vector<Function *> &roots)
{
  std::unordered_set<const GlobalValue *> keep;
  std::unordered_set<const Constant *> seen;
  std::vector<const GlobalValue *> work(roots.begin(), roots.end());
  std::function<void(const Value *)> reach = [&](const Value *V) {
    if (auto *GV = dyn_cast<GlobalValue>(V))
      work.push_back(GV);
    else if (auto *C = dyn_cast<Constant>(V))
      if (seen.insert(C).second)
        for (const Value *op : C->operands())
          reach(op);
  };
  while (!work.empty())
  {
    const GlobalValue *GV = work.back();
    work.pop_back();
    if (!keep.insert(GV).second)
      continue;
    if (auto *F = dyn_cast<Function>(GV))
    {
      if (F->hasPersonalityFn())
        reach(F->getPersonalityFn());
      for (const Instruction &I : instructions(*F))
        for (const Value *op : I.operands())
          reach(op);
    }
    else if (auto *G = dyn_cast<GlobalVariable>(GV))
    {
      if (G->hasInitializer())
        reach(G->getInitializer());
    }
    else if (auto *A = dyn_cast<GlobalAlias>(GV))
      reach(A->getAliasee());
  }

  for (Function &F : M)
    if (!keep.count(&F) && !F.isDeclaration())
    {
      F.deleteBody();
      F.setComdat(nullptr);
    }
  for (GlobalVariable &G : M.globals())
    if (!keep.count(&G) && G.hasInitializer())
    {
      G.setInitializer(nullptr);
      G.setComdat(nullptr);
      G.setLinkage(GlobalValue::ExternalLinkage);
    }
  for (GlobalAlias &A : make_early_inc_range(M.aliases()))
    if (!keep.count(&A))
    {
      if (!A.use_empty())
        A.replaceAllUsesWith(PoisonValue::get(A.getType()));
      A.eraseFromParent();
    }
  for (bool changed = true; changed;)
  {
    changed = false;
    for (GlobalVariable &G : make_early_inc_range(M.globals()))
    {
      G.removeDeadConstantUsers();
      if (!keep.count(&G) && G.use_empty())
      {
        G.eraseFromParent();
        changed = true;
      }
    }
    for (Function &F : make_early_inc_range(M))
    {
      F.removeDeadConstantUsers();
      if (!keep.count(&F) && F.use_empty())
      {
        F.eraseFromParent();
        changed = true;
      }
    }
  }
}

// Sample f(0..len-1) in a child process that streams values back as it goes.
// A crash or hang costs only the input that caused it: sampling resumes from
// the next input in a fresh child. An input for which the region's exit is
// never reached stays undefined.
struct SampleTimes
{
  int crashes = 0, timeouts = 0;         // children lost: died, or no value in time
  double execTotal = 0, execMax = 0;     // s, measured in the child per input
  std::vector<double> exec;              // s per input; -1 where no value came back
};

static SEQ sampleRegion(long long (*FP)(long long), int len, SampleTimes &times)
{
  SEQ out(len);
  times.exec.assign(len, -1);
  int next = 0, failures = 0;
  while (next < len && failures < REGION_MAX_FAILURES)
  {
    int fd[2];
    if (pipe(fd) != 0)
      break;
    std::cout.flush();
    fflush(stdout);
    pid_t pid = fork();
    if (pid < 0)
    {
      close(fd[0]);
      close(fd[1]);
      break;
    }
    if (pid == 0)
    {
      close(fd[0]);
      for (long long k = next; k < len; k++)   // not modified between setjmp and longjmp
      {
        long long rec[2] = {OptI64::NONE, 0};   // value, ns spent in the region
        timespec t0, t1;
        clock_gettime(CLOCK_MONOTONIC, &t0);
        if (sigsetjmp(g_regionJmp, 1) == 0)
          FP(k);                   // returns only if X was never reached
        else
          rec[0] = g_regionValue;
        clock_gettime(CLOCK_MONOTONIC, &t1);
        rec[1] = (t1.tv_sec - t0.tv_sec) * 1000000000LL + (t1.tv_nsec - t0.tv_nsec);
        if (write(fd[1], rec, sizeof rec) != sizeof rec)
          break;
      }
      _exit(0);
    }
    close(fd[1]);
    int got = 0;
    bool failed = false;
    while (next + got < len)
    {
      pollfd p{fd[0], POLLIN, 0};
      long long rec[2];
      if (poll(&p, 1, REGION_SAMPLE_TIMEOUT_MS) <= 0)
      {
        failed = true;             // no value in time: a hang (or a very slow input)
        times.timeouts++;
        break;
      }
      if (read(fd[0], rec, sizeof rec) != sizeof rec)
      {
        failed = true;             // end of pipe: the child died
        times.crashes++;
        break;
      }
      out[next + got] = rec[0];
      times.exec[next + got] = rec[1] * 1e-9;
      times.execTotal += rec[1] * 1e-9;
      times.execMax = std::max(times.execMax, rec[1] * 1e-9);
      got++;
    }
    kill(pid, SIGKILL);
    waitpid(pid, nullptr, 0);
    close(fd[0]);
    if (!failed)
      break;
    failures++;
    next += got + 1;               // that input stays undefined
  }
  return out;
}

// The sampling harness's own cost per input -- sigsetjmp saving the signal
// mask, the region exit's siglongjmp restoring it, two clock reads -- timed on
// an empty region exactly as a real one is: the median of many. The per-input
// times in the stats include it (and the first input of each child also pays
// for its copy-on-write page faults).
static long long execFloorNs()
{
  std::vector<long long> t(1001);
  for (long long &ns : t)
  {
    timespec t0, t1;
    clock_gettime(CLOCK_MONOTONIC, &t0);
    if (sigsetjmp(g_regionJmp, 1) == 0)
      __oeis_region_exit(0);
    clock_gettime(CLOCK_MONOTONIC, &t1);
    ns = (t1.tv_sec - t0.tv_sec) * 1000000000LL + (t1.tv_nsec - t0.tv_nsec);
  }
  std::nth_element(t.begin(), t.begin() + t.size() / 2, t.end());
  return t[t.size() / 2];
}

// ── DRIVER ─────────────────────────────────────────────────────────────────

static const std::vector<std::string> *sourceLines(const std::string &path)
{
  static std::unordered_map<std::string, std::vector<std::string>> cache;
  auto it = cache.find(path);
  if (it == cache.end())
  {
    std::vector<std::string> lines;
    std::ifstream in(path);
    for (std::string l; std::getline(in, l);)
      lines.push_back(l);
    it = cache.emplace(path, std::move(lines)).first;
  }
  return it->second.empty() ? nullptr : &it->second;
}

static void printRegion(const RegionCandidate &c, const std::string &irFile,
                        const std::unordered_map<std::string, SeqMeta> &meta)
{
  std::cout << "\n" << c.where << ": " << c.outName << " = f(" << c.inName << ")   ["
            << c.nodes.size() << " node" << (c.nodes.size() == 1 ? "" : "s") << ", " << c.kind
            << "]\n";
  for (const RegionSegment &s : c.segments)
  {
    if (!s.lo || s.file.empty())
      continue;
    const auto *lines = sourceLines(s.file);
    if (!lines)
      continue;
    if (c.segments.size() > 1)
      std::cout << "  in " << s.func << "():\n";
    unsigned hi = std::min<unsigned>({s.hi, (unsigned)lines->size(),
                                      s.lo + REGION_SNIPPET_LINES - 1});
    for (unsigned l = s.lo; l <= hi; l++)
      std::cout << "  " << std::setw(5) << l << " | " << (*lines)[l - 1] << "\n";
    if (hi < s.hi)
      std::cout << "        | ...\n";
  }
  std::cout << "  f(0.." << c.values.size() - 1 << ") =";
  for (const OLL &x : c.values)
    std::cout << " " << (x.has_value() ? std::to_string(*x) : std::string("-"));
  std::cout << "\n";
  if (!c.closedForm.empty())
    std::cout << "  Matches " << c.closedForm << "\n";
  for (const auto &[id, tr] : c.matches)
  {
    std::cout << "  " << id << " " << tr;
    auto mit = meta.find(id);
    if (mit != meta.end() && !mit->second.desc.empty())
      std::cout << "  " << mit->second.desc;
    std::cout << "\n";
  }

  // one machine-readable line
  std::cout << "REGION," << irFile << "," << c.topFunc << "," << c.where << ","
            << c.outName << "," << c.inName << "," << c.kind;
  if (!c.closedForm.empty())
  {
    std::string f = c.closedForm;          // the line is comma-separated
    f.erase(std::remove(f.begin(), f.end(), ','), f.end());
    std::cout << ",closed " << f;
  }
  for (const auto &[id, tr] : c.matches)
    std::cout << "," << id << " " << tr;
  std::cout << "\n";
}

// Phase times and memory, in order, for <prefix>.phases.tsv.
struct PhaseLog
{
  std::vector<std::pair<std::string, std::string>> kv;
  double last = nowSeconds();
  template <class T> void put(const std::string &k, const T &v)
  {
    std::ostringstream o;
    o << v;
    kv.emplace_back(k, o.str());
  }
  // time since the previous mark, as <name>_s, and resident memory now
  void mark(const std::string &name)
  {
    double t = nowSeconds();
    put(name + "_s", t - last);
    put("rss_after_" + name + "_mb", procStatusMB("VmRSS:"));
    last = t;
  }
};

static std::string tsvField(std::string s)
{
  for (char &ch : s)
    if (ch == '\t' || ch == '\n')
      ch = ' ';
  return s;
}

// <prefix>.phases.tsv: `key<TAB>value` lines. <prefix>.regions.tsv: one row
// per candidate region (an int->int (region, output) pair with one input):
// its tag and place, how long sampling took -- wall time with forks, and the
// region's own time measured in the child (total and slowest of the inputs) --
// how long closed-form/degenerate classification and the database search took,
// and its outcome: unbuilt (could not be extracted or JIT'd), failed (fewer
// than MIN_MATCH_TERMS defined samples), degenerate, redundant (the same
// values from a tighter or identical region), closed, matched or unmatched.
static void writeStats(const std::string &prefix, PhaseLog &ph, const RegionStats &st,
                       const std::vector<RegionCandidate> &cands)
{
  ph.put("functions", st.functions);
  ph.put("functions_too_large", st.tooLarge);
  ph.put("callee_copies", st.copies);
  ph.put("sese_examined", st.examined);
  ph.put("sese_regions", st.regions);
  ph.put("skipped_straight_line", st.linear);
  ph.put("regions_recursion", st.regionRecursion);
  ph.put("regions_loop", st.regionLoop);
  ph.put("regions_iterating_callee", st.regionIterating);
  ph.put("skipped_straight", st.skipStraight);
  ph.put("skipped_straight_interproc", st.skipStraightInterproc);
  ph.put("outputs_incidental_recursion", st.incidentalRecursion);
  ph.put("outputs_incidental_loop", st.incidentalLoop);
  ph.put("outputs_incidental_iterating_callee", st.incidentalIterating);
  ph.put("candidates", st.candidates);
  ph.put("unbuilt", st.unbuilt);
  ph.put("failed", st.failed);
  ph.put("degenerate", st.degenerate);
  ph.put("redundant", st.redundant);
  ph.put("closed", st.closed);
  ph.put("matched", st.matched);
  ph.put("unmatched", st.unmatched);
  int crashes = 0, timeouts = 0;
  double execTotal = 0, sampleWall = 0, matchTotal = 0;
  for (const RegionCandidate &c : cands)
  {
    crashes += c.sampleCrashes;
    timeouts += c.sampleTimeouts;
    execTotal += c.execTotal;
    sampleWall += c.sampleWall;
    matchTotal += c.matchTime;
  }
  ph.put("sample_crashes", crashes);
  ph.put("sample_timeouts", timeouts);
  ph.put("region_exec_total_s", execTotal);
  ph.put("sample_wall_sum_s", sampleWall);
  ph.put("match_cpu_sum_s", matchTotal);
  ph.put("peak_rss_mb", procStatusMB("VmHWM:"));
  {
    std::ofstream f(prefix + ".phases.tsv");
    for (const auto &[k, v] : ph.kv)
      f << k << "\t" << tsvField(v) << "\n";
  }
  std::ofstream f(prefix + ".regions.tsv");
  f << "id\tkind\toutcome\tnodes\tframes\tdefined\tsample_crashes\tsample_timeouts"
       "\tsample_wall_ms\texec_total_us\texec_max_us\texec_ns\tclassify_us\tmatch_ms"
       "\tn_matches\tbest_match\tclosed_form\ttop_func\tlocation\toutput\tinput\n";
  for (size_t i = 0; i < cands.size(); i++)
  {
    const RegionCandidate &c = cands[i];
    size_t defined = 0;
    for (const OLL &x : c.values)
      defined += x.has_value();
    std::string best;
    if (!c.matches.empty())
    {
      std::ostringstream o;
      o << c.matches[0].first << " " << c.matches[0].second;
      best = o.str();
    }
    // per input n = 0, 1, ...: ns spent in the region, '-' where no value came back
    std::string execNs;
    for (size_t k = 0; k < c.exec.size(); k++)
      execNs += (k ? "," : "") + (c.exec[k] < 0 ? std::string("-")
                                                : std::to_string((long long)(c.exec[k] * 1e9)));
    f << i << "\t" << c.kind << "\t" << c.outcome << "\t" << c.nodes.size() << "\t" << c.frames
      << "\t" << defined << "\t" << c.sampleCrashes << "\t" << c.sampleTimeouts << "\t"
      << c.sampleWall * 1e3 << "\t" << c.execTotal * 1e6 << "\t" << c.execMax * 1e6 << "\t"
      << execNs << "\t" << c.classifyTime * 1e6 << "\t"
      << c.matchTime * 1e3 << "\t" << c.matches.size() << "\t" << best << "\t"
      << tsvField(c.closedForm) << "\t" << tsvField(c.topFunc) << "\t" << tsvField(c.where)
      << "\t" << tsvField(c.outName) << "\t" << tsvField(c.inName) << "\n";
  }
}

void ProcessFileForRegions(std::unordered_map<std::string, SEQ> &raw_sequences,
                           const std::unordered_map<std::string, SeqMeta> &meta,
                           const std::string &filename)
{
  const char *statsPrefix = getenv("OEIS_STATS");
  PhaseLog ph;
  ph.put("ir_file", filename);
  ph.put("llvm_version", LLVM_VERSION_STRING);
  {
    char host[256] = "";
    gethostname(host, sizeof host - 1);
    ph.put("host", host);
  }
  {
    std::ifstream cpu("/proc/cpuinfo");
    for (std::string l; std::getline(cpu, l);)
      if (!l.rfind("model name", 0))
      {
        ph.put("cpu_model", l.substr(l.find(':') + 2));
        break;
      }
  }
  ph.put("db_sequences", raw_sequences.size());
  ph.put("db_load_s", g_dbLoadSeconds);
  ph.put("meta_load_s", g_metaLoadSeconds);
  ph.put("rss_after_db_mb", procStatusMB("VmRSS:"));
  LLVMContext lcx;
  SMDiagnostic err;
  std::unique_ptr<Module> M = parseIRFile(filename, err, lcx);
  if (!M)
  {
    err.print("oeis-regions", errs());
    return;
  }
  ph.mark("ir_parse");
  const bool strict = getenv("OEIS_REGION_STRICT") != nullptr;
  // -DGAUSS_UNFILTERED=1 builds a matcher with every region-side filter off,
  // for measuring what the filters cost: degenerate samples are looked up,
  // constant/arithmetic/periodic samples go to the database instead of being
  // reported as closed forms, and straight-line regions are kept.
  const bool keepTrivial = GAUSS_UNFILTERED || getenv("OEIS_REGION_KEEP_TRIVIAL") != nullptr;
  const bool noClosedForm = GAUSS_UNFILTERED || getenv("OEIS_REGION_NO_CLOSED_FORM") != nullptr;
  const bool allowLinear = GAUSS_UNFILTERED || getenv("OEIS_REGION_ALLOW_LINEAR") != nullptr;
  const bool allowInterproc = getenv("OEIS_REGION_ALLOW_INTERPROC") != nullptr;
  unsigned depth = REGION_DEFAULT_DEPTH;
  if (const char *d = getenv("OEIS_REGION_DEPTH"))
    depth = std::max(0, atoi(d));
  RegionStats st;
  ph.put("call_depth", depth);

  // (1) per-function facts, call summaries, then one graph per root function
  GlobalSet ro = readOnlyGlobals(*M);
  CallShape shape = callShapeOf(*M);
  std::vector<FnInfo> fns;
  DenseMap<const Function *, unsigned> fnIndex;
  const DataLayout &DL = M->getDataLayout();
  for (Function &F : *M)
    if (!F.isDeclaration())
    {
      fnIndex[&F] = fns.size();
      fns.emplace_back();
    }
  for (Function &F : *M)
    if (!F.isDeclaration())
    {
      buildFnInfo(fns[fnIndex[&F]], F);
      st.optimised += fns[fnIndex[&F]].optimised;
    }
  Summaries sums = summariseAll(fns, ro);

  std::vector<std::unique_ptr<ICFG>> graphs;
  std::vector<RegionCandidate> cands;
  std::unordered_set<std::string> seen;
  for (unsigned r = 0; r < fns.size(); r++)
  {
    st.functions++;
    if (fns[r].blocks.size() > REGION_MAX_FUNC_BLOCKS)
    {
      st.tooLarge++;
      continue;
    }
    auto G = std::make_unique<ICFG>();
    G->ro = &ro;
    G->shape = &shape;
    G->DL = &DL;
    buildGraph(*G, fns, fnIndex, r, depth);
    st.copies += G->ctxs.size() - 1;
    analyseGraph(*G, sums);
    findRegions(*G, graphs.size(), strict, allowLinear, allowInterproc, sums, st, seen, cands);
    graphs.push_back(std::move(G));
  }
  st.candidates = cands.size();
  ph.mark("analysis");

  // (2) extract each into its own program, and JIT them together
  StripDebugInfo(*M);
  Function *exitHook = Function::Create(
      FunctionType::get(Type::getVoidTy(lcx), {Type::getInt64Ty(lcx)}, false),
      GlobalValue::ExternalLinkage, "__oeis_region_exit", *M);
  exitHook->addFnAttr(Attribute::NoReturn);
  std::vector<Function *> programs;
  for (size_t i = 0; i < cands.size(); i++)
    if (Function *W = buildRegionProgram(*M, *graphs[cands[i].graph], cands[i], i, exitHook))
    {
      cands[i].wrapper = W->getName().str();
      programs.push_back(W);
    }
    else
    {
      st.unbuilt++;
      cands[i].outcome = "unbuilt";
    }
  graphs.clear();                  // the IR they point into is about to be pruned
  fns.clear();
  ph.mark("extract");

  if (!programs.empty())
  {
    pruneModuleTo(*M, programs);
    if (verifyModule(*M, &errs()))
    {
      std::cout << "internal error: the extracted regions do not verify\n";
      if (statsPrefix)
      {
        ph.put("error", "extracted regions do not verify");
        writeStats(statsPrefix, ph, st, cands);
      }
      return;
    }
    ph.mark("prune_verify");
    auto JIT = ExitOnErr(LLJITBuilder().create());
    auto &JD = JIT->getMainJITDylib();
    JD.addGenerator(ExitOnErr(llvm::orc::DynamicLibrarySearchGenerator::GetForCurrentProcess(
        JIT->getDataLayout().getGlobalPrefix())));
    JD.addGenerator(std::make_unique<TrapPageGenerator>());
    // .incbin names a file next to the original source, which is not here;
    // assembling it would abort the whole run. The symbols it defined fall
    // through to the trap page instead.
    if (M->getModuleInlineAsm().find(".incbin") != std::string::npos)
      M->setModuleInlineAsm("");
    ExitOnErr(JD.define(absoluteSymbols(
        {{JIT->mangleAndIntern("__oeis_region_exit"),
          {ExecutorAddr::fromPtr(&__oeis_region_exit),
           JITSymbolFlags::Exported | JITSymbolFlags::Callable}}})));
    M->setDataLayout(JIT->getDataLayout());
    ExitOnErr(JIT->addIRModule(llvm::orc::ThreadSafeModule(
        std::move(M), std::make_unique<llvm::LLVMContext>())));
    ph.mark("jit_setup");
    std::vector<long long (*)(long long)> entry(cands.size(), nullptr);
    for (size_t i = 0; i < cands.size(); i++)
    {
      RegionCandidate &c = cands[i];
      if (c.wrapper.empty())
        continue;
      auto Sym = JIT->lookup(c.wrapper);
      if (!Sym)
      {
        std::cout << "Skipping " << c.wrapper << ": " << toString(Sym.takeError()) << "\n";
        c.wrapper.clear();
        st.unbuilt++;
        c.outcome = "unbuilt";
        continue;
      }
      entry[i] = Sym->toPtr<long long (*)(long long)>();
    }
    // Every sample forks, and fork copies the page tables of every mapped
    // page. The freed graphs and IR stay mapped in glibc's heap unless handed
    // back here: on sqlite3 this takes RSS from 4.6 GB to 0.6 GB and sampling
    // from 1318 s (almost all kernel time) to 124 s.
    ph.mark("jit_compile");        // the first lookup compiles the whole module
    malloc_trim(0);
    ph.mark("trim");
    ph.put("exec_floor_ns", execFloorNs());
    for (size_t i = 0; i < cands.size(); i++)
      if (entry[i])
      {
        SampleTimes times;
        double t0 = nowSeconds();
        cands[i].values = sampleRegion(entry[i], REGION_SAMPLE_LEN, times);
        cands[i].sampleWall = nowSeconds() - t0;
        cands[i].sampleCrashes = times.crashes;
        cands[i].sampleTimeouts = times.timeouts;
        cands[i].exec = std::move(times.exec);
        cands[i].execTotal = times.execTotal;
        cands[i].execMax = times.execMax;
      }
    ph.mark("sample");
  }

  // (3) keep the informative, non-redundant ones
  std::map<std::string, RegionCandidate *> smallest;
  for (RegionCandidate &c : cands)
  {
    if (c.wrapper.empty())
      continue;
    size_t defined_values = 0;
    for (const OLL &x : c.values)
      defined_values += x.has_value();
    if (defined_values < MIN_MATCH_TERMS)
    {
      st.failed++;
      c.outcome = "failed";
      continue;
    }
    // Constant, arithmetic or periodic: report the closed form and skip the
    // database lookup (OEIS_REGION_NO_CLOSED_FORM=1 restores the lookup).
    double t0 = nowSeconds();
    if (!noClosedForm)
      if (auto f = closedFormOf(c.values))
        c.closedForm = *f;
    const bool degenerate = c.closedForm.empty() && !keepTrivial && isDegenerateSequence(c.values);
    c.classifyTime = nowSeconds() - t0;
    if (degenerate)
    {
      c.outcome = "degenerate";
      st.degenerate++;
      continue;
    }
    // the same function of the same variables, found via several regions:
    // keep the tightest
    std::string key = c.topFunc + '\x1f' + c.inName + '\x1f' + c.outName;
    for (const OLL &x : c.values)
      key += '\x1f' + (x.has_value() ? std::to_string(*x) : std::string("-"));
    auto [it, fresh] = smallest.emplace(key, &c);
    if (!fresh)
    {
      st.redundant++;
      if (c.nodes.size() < it->second->nodes.size())
        it->second = &c;
    }
  }
  // A region that strictly contains another computing the same values from
  // the same input adds nothing but a copy (`count` vs. `return count`).
  std::vector<RegionCandidate *> kept;
  for (auto &[key, c] : smallest)
  {
    bool contains = false;
    for (auto &[key2, d] : smallest)
      if (d != c && d->topFunc == c->topFunc && d->inName == c->inName &&
          d->values == c->values && d->nodeKeys.size() < c->nodeKeys.size() &&
          std::includes(c->nodeKeys.begin(), c->nodeKeys.end(),
                        d->nodeKeys.begin(), d->nodeKeys.end()))
        contains = true;
    if (contains)
      st.redundant++;
    else
      kept.push_back(c);
  }
  // The same source region reached from different roots: a small function is
  // copied into every caller's graph, so each caller finds it again, with the
  // input in the caller's frame (`std::_Construct`'s `__args` vs.
  // `new_allocator::construct`'s). Identical to a reader -- same lines, same
  // names, same values -- so it is reported once, for the smallest copy.
  {
    std::map<std::string, RegionCandidate *> shown;
    for (RegionCandidate *c : kept)
    {
      std::string key = c->where + '\x1f' + c->inName + '\x1f' + c->outName;
      for (const OLL &x : c->values)
        key += '\x1f' + (x.has_value() ? std::to_string(*x) : std::string("-"));
      auto [it, fresh] = shown.emplace(key, c);
      if (!fresh && c->nodes.size() < it->second->nodes.size())
        it->second = c;
    }
    st.redundant += kept.size() - shown.size();
    kept.clear();
    for (auto &[key, c] : shown)
      kept.push_back(c);
  }

  ph.mark("filter");

  // (4) match against the database, one candidate per thread at a time
  std::vector<const std::pair<const std::string, SEQ> *> db;
  for (const auto &entry : raw_sequences)
  {
    size_t terms = 0;
    for (const OLL &x : entry.second)
      terms += x.has_value();
    if (terms >= MIN_MATCH_TERMS)   // see MIN_MATCH_TERMS
      db.push_back(&entry);
  }
  unsigned nthreads = std::max(1u, std::min(8u, std::thread::hardware_concurrency()));
  if (const char *t = getenv("OEIS_THREADS"))
    nthreads = std::max(1, atoi(t));
  std::atomic<size_t> nextCand{0};
  auto worker = [&]() {
    for (size_t i; (i = nextCand++) < kept.size();)
    {
      RegionCandidate &c = *kept[i];
      if (!c.closedForm.empty())
        continue;
      double t0 = nowSeconds();
      for (const auto *entry : db)
      {
        int maxOffset = std::max(REGION_SAMPLE_LEN - std::min(2 * SUBSEQUENCE_LEN,
                                                              (int)entry->second.size()),
                                 MIN_INTERESTING);
        if (auto tr = FindMatch(c.values, entry->second, maxOffset))
          c.matches.emplace_back(entry->first, *tr);
      }
      std::sort(c.matches.begin(), c.matches.end(), IsBetterMatch);
      c.matchTime = nowSeconds() - t0;
    }
  };
  std::vector<std::thread> pool;
  for (unsigned t = 0; t < nthreads; t++)
    pool.emplace_back(worker);
  for (std::thread &t : pool)
    t.join();
  ph.put("db_eligible", db.size());
  ph.put("match_threads", nthreads);
  ph.mark("match");

  // (5) report, in source order
  std::sort(kept.begin(), kept.end(), [](const RegionCandidate *a, const RegionCandidate *b) {
    return std::tie(a->where, a->outName, a->inName) < std::tie(b->where, b->outName, b->inName);
  });
  for (RegionCandidate *c : kept)
  {
    if (!c->closedForm.empty())
    {
      st.closed++;
      c->outcome = "closed";
      printRegion(*c, filename, meta);
      continue;
    }
    if (c->matches.empty())
    {
      st.unmatched++;
      c->outcome = "unmatched";
      if (getenv("OEIS_VERBOSE"))
        printRegion(*c, filename, meta);
      continue;
    }
    st.matched++;
    c->outcome = "matched";
    printRegion(*c, filename, meta);
  }
  for (RegionCandidate &c : cands)
    if (!*c.outcome)
      c.outcome = c.wrapper.empty() ? "unbuilt" : "redundant";

  std::cout << "\n" << st.functions << " function(s) as roots (" << st.optimised
            << " optimised, brought back to variable form), " << st.copies
            << " callee copies (depth " << depth << "), " << st.regions
            << " single-entry/single-exit region(s) of " << st.examined
            << " examined (" << st.linear << " straight-line, skipped), " << st.candidates << " int->int (region, output) pair(s); "
            << st.matched << " matched, " << st.closed << " closed form, " << st.unmatched << " unmatched, "
            << st.degenerate << " degenerate (constant/arithmetic/low-information), "
            << st.redundant << " redundant, " << st.failed
            << " crashed or diverged, " << st.unbuilt << " not extractable"
            << (st.tooLarge ? ", " + std::to_string(st.tooLarge) + " function(s) too large" : "")
            << ".\n";
  if (st.candidates == 0)
    std::cout << "(Compile with -g so regions can be named in terms of the source.)\n";
  std::cout.flush();
  ph.mark("report");
  if (statsPrefix)
    writeStats(statsPrefix, ph, st, cands);
}

void initializeLLVM() {
  llvm::InitializeNativeTarget();
  llvm::InitializeNativeTargetAsmPrinter();
  llvm::InitializeNativeTargetAsmParser();
}

// ── BINARY DATABASE ────────────────────────────────────────────────────────
//
// Mirror of write_binary_database() in generate_oeis_db.py; see that comment
// for the layout. The whole file is read in one go and the sequences are built
// straight from the contiguous int64 array -- no tokenising, no per-term
// allocation, no number parsing at all.
static const char BIN_MAGIC[8] = {'O','E','I','S','S','E','Q','\x01'};
#define BIN_VERSION 2u

#pragma pack(push, 1)
struct BinHeader
{
  char magic[8];
  uint32_t version;
  uint32_t count;
  uint64_t names_bytes;
  uint64_t values_count;
};
struct BinRecord
{
  uint64_t name_off;
  uint32_t name_len;
  uint32_t n_terms;
  uint64_t val_off;
};
#pragma pack(pop)

// Returns nullopt (with a reason on stdout) when the file is absent, truncated,
// or not a database this build understands.
// Streamed, not mmap'd. The file is read strictly front-to-back and every
// value is copied out immediately, so mapping the whole blob only adds its
// ~100MB to the resident set alongside the map being built from it (measured
// 284MB against 147MB streaming; MADV_DONTNEED on the consumed prefix did not
// bring the peak down). Reading the small fixed sections up front and then
// streaming the value array bounds memory at records + names + one chunk.
static std::optional<std::unordered_map<std::string, SEQ>>
importRawSequencesBinary(const std::string &filename)
{
  std::ifstream in(filename, std::ios::binary);
  if (!in)
  {
    std::cout << filename << " does not exist.\n";
    return std::nullopt;
  }

  BinHeader hdr;
  if (!in.read((char *)&hdr, sizeof(hdr)) ||
      std::memcmp(hdr.magic, BIN_MAGIC, sizeof(BIN_MAGIC)) != 0)
  {
    std::cout << filename << " is not an OEIS sequence database.\n";
    return std::nullopt;
  }
  if (hdr.version != BIN_VERSION)
  {
    std::cout << filename << " is version " << hdr.version << ", this build reads "
              << BIN_VERSION << ".\n";
    return std::nullopt;
  }

  std::vector<BinRecord> recs(hdr.count);
  if (hdr.count && !in.read((char *)recs.data(),
                            (std::streamsize)hdr.count * sizeof(BinRecord)))
  {
    std::cout << filename << " is truncated (records).\n";
    return std::nullopt;
  }
  std::string names(hdr.names_bytes, '\0');
  if (hdr.names_bytes && !in.read(names.data(), (std::streamsize)hdr.names_bytes))
  {
    std::cout << filename << " is truncated (names).\n";
    return std::nullopt;
  }

  std::unordered_map<std::string, SEQ> out;
  out.reserve(hdr.count * 2);
  uint64_t next_term = 0;               // values consumed so far
  for (uint32_t i = 0; i < hdr.count; i++)
  {
    const BinRecord &rec = recs[i];
    if (rec.name_off + rec.name_len > hdr.names_bytes ||
        rec.val_off != next_term)       // writer emits records in value order
    {
      std::cout << filename << " is inconsistent at record " << i
                << ".\n";
      return std::nullopt;
    }
    // OptI64 is layout-compatible with the int64 written to the file (8 bytes,
    // INT64_MIN meaning "no value" on both sides), so a whole sequence reads
    // straight into the vector -- no per-term branch, no conversion.
    SEQ seq(rec.n_terms);
    if (rec.n_terms &&
        !in.read((char *)seq.data(), (std::streamsize)rec.n_terms * sizeof(int64_t)))
    {
      std::cout << filename << " is truncated (values).\n";
      return std::nullopt;
    }
    next_term += rec.n_terms;
    out.emplace(std::string(names.data() + rec.name_off, rec.name_len), std::move(seq));
  }
  if (next_term != hdr.values_count)
  {
    std::cout << filename << " value count mismatch.\n";
    return std::nullopt;
  }
  std::cout << "loaded " << out.size() << " sequences from " << filename << "\n";
  return out;
}

// The sequence database, raw_sequences.bin (`make db`).
std::unordered_map<std::string, SEQ> importRawSequences(const std::string &seq_filename)
{
  // std::move: `return *db` copy-constructs the whole map (it is an lvalue),
  // which doubles peak RSS for the entire database -- 284MB against 147MB on
  // a 380k-sequence blob.
  if (auto db = importRawSequencesBinary(seq_filename))
    return std::move(*db);
  std::cout << "Cannot load the sequence database; build it with `make db`.\n";
  exit(1);
}

static const char USAGE[] =
    "usage: main -s <raw_sequences.bin> -m <sequence_meta.tsv> <file.ll|file.bc>\n"
    "  Finds int->int regions of the program (best from -g IR) and matches\n"
    "  their values against the OEIS database. Both files come from `make db`.\n";

int main(int argc, char* argv[])
{
  // -s <raw_sequences.bin>: the sequence database. -m <sequence_meta.tsv>:
  // OEIS descriptions, printed beside each match. The one other argument is
  // the IR file.
  std::optional<std::string> seq_filename, meta_filename, ir_filename;
  for (int i = 1; i < argc; i++)
  {
    std::string arg = argv[i];
    if (arg == "-s" || arg == "-m")
    {
      if (i + 1 == argc)
      {
        std::cout << USAGE;
        return 1;
      }
      (arg == "-s" ? seq_filename : meta_filename) = argv[++i];
    }
    else if (!arg.empty() && arg[0] != '-' && !ir_filename)
      ir_filename = arg;
    else
    {
      std::cout << "unexpected argument " << arg << "\n" << USAGE;
      return 1;
    }
  }
  if (!seq_filename || !meta_filename || !ir_filename)
  {
    std::cout << USAGE;
    return 1;
  }

  initializeLLVM();
  double t0 = nowSeconds();
  std::unordered_map<std::string, SEQ> raw_sequences = importRawSequences(*seq_filename);
  g_dbLoadSeconds = nowSeconds() - t0;
  t0 = nowSeconds();
  std::unordered_map<std::string, SeqMeta> meta = importSequenceMeta(*meta_filename);
  g_metaLoadSeconds = nowSeconds() - t0;
  ProcessFileForRegions(raw_sequences, meta, *ir_filename);
}
