// Region tests: int->int computations buried inside functions that are NOT
// themselves int->int, so they have no signature of their own to match.
//
// Annotation format, checked by run_tests.sh:
//   // EXPECTED-REGION: <function> <output>=f(<input>) <A-number>
//   // UNEXPECTED-REGION: <function> <output>=f(<input>)
// ***** expected sequence annotations are not necessarily complete *****

#include <stdio.h>

// Fibonacci in main(): the bound comes from scanf, so `n` escapes, and the
// result is printed rather than returned.
// EXPECTED-OPT: main A000045
// EXPECTED-REGION: main a=f(n) A000045
int main(void)
{
    int n;
    if (scanf("%d", &n) != 1)
        return 1;
    long a = 0, b = 1;
    for (int i = 0; i < n; i++)
    {
        long t = a + b;
        a = b;
        b = t;
    }
    printf("%ld\n", a);
    return 0;
}

// Triangular numbers written through a pointer: void(int, int*).
// EXPECTED-REGION: store_triangle tri=f(n) A000217
void store_triangle(int n, int *out)
{
    int tri = 0;
    for (int i = 0; i <= n; i++)
        tri += i;
    *out = tri;
    printf("%d\n", tri);
}

// Sum of squares, then combined with a second parameter: (int, long) -> long.
// EXPECTED-REGION: scaled_square_sum sq=f(n) A000330
long scaled_square_sum(int n, long scale)
{
    long sq = 0;
    for (int k = 1; k <= n; k++)
        sq += (long)k * k;
    return sq * scale;
}

// A straight-line region: t = x*x + 1 is int->int, but has no loop and no
// call, so it is not reported (OEIS_REGION_ALLOW_LINEAR=1 would admit it).
// UNEXPECTED-REGION: poly_mix t=f(x)
int poly_mix(int x, int y)
{
    int t = x * x + 1;
    int u = t * y;
    return u;
}

// Factorial, with an unrelated side computation in the same loop: `noise`
// reads `m` but never reaches `f`, so it must not count as a second input.
// EXPECTED-OPT: fact_mod A000142
// EXPECTED-REGION: fact_mod f=f(n) A000142
long fact_mod(int n, long m)
{
    long f = 1;
    long noise = 0;
    for (int i = 2; i <= n; i++)
    {
        f *= i;
        noise += m;
    }
    printf("%ld\n", noise);
    return f % m;
}

// Powers of two, guarded by an unrelated condition on a second parameter.
// EXPECTED-OPT: guarded_pow2 A000079
// EXPECTED-REGION: guarded_pow2 p=f(e) A000079
int guarded_pow2(int e, int verbose)
{
    int p = 1;
    for (int i = 0; i < e; i++)
        p *= 2;
    if (verbose)
        printf("2^%d = %d\n", e, p);
    return p;
}

// Calls a pure helper: the region `s = 0; for ... s += cube(j)` is int->int.
static int cube(int v) { return v * v * v; }
// EXPECTED-REGION: sum_cubes_print s=f(n) A000537
void sum_cubes_print(int n)
{
    int s = 0;
    for (int j = 1; j <= n; j++)
        s += cube(j);
    printf("%d\n", s);
}

// Two inputs genuinely reach `r`: no region computing `r` may be reported.
// UNEXPECTED-REGION: two_inputs r=f(a)
// UNEXPECTED-REGION: two_inputs r=f(b)
void two_inputs(int a, int b)
{
    int r = 0;
    for (int i = 0; i < a; i++)
        r += b * i;
    printf("%d\n", r);
}

// A loop between the input and the output that the output does not depend on
// (cadical's Options::optimize): v is only clamped, and with inputs 0..23 the
// clamp never shows, so v = f(n) would read as the identity. The loop is not
// a reason to report v; it is for f2.
// UNEXPECTED-REGION: incidental_loop v=f(n)
void incidental_loop(int n)
{
    int v = n;
    if (v > 31)
        v = 31;
    long f2 = 1;
    for (int i = 0; i < v && f2 <= 1000000000L; i++)
        f2 *= 2;
    printf("%d %ld\n", v, f2);
}

// Reads a mutable global: the global is a hidden input.
int g_step = 3;
// UNEXPECTED-REGION: reads_global acc=f(n)
void reads_global(int n)
{
    int acc = 0;
    for (int i = 0; i < n; i++)
        acc += g_step * i * i;
    g_step++;
    printf("%d\n", acc);
}

// ── Interprocedural regions ────────────────────────────────────────────────

// Starts in the caller, ends inside the callee: sq = (2n+1)^2, the odd squares.
// Straight-line once inlined, so not reported unless OEIS_REGION_ALLOW_INTERPROC=1.
static void show(int k)
{
    int sq = k * k;
    printf("%d\n", sq);
}
// UNEXPECTED-REGION: caller_into_callee show[1]::sq=f(n)
void caller_into_callee(int n)
{
    int m = 2 * n + 1;
    show(m);
}

// Starts inside the callee, ends in the caller: z is dead, so only x reaches
// s = x^3. No region of either function alone has a single input. Straight-line
// once inlined, so not reported unless OEIS_REGION_ALLOW_INTERPROC=1.
static int bump(int x, int y)
{
    int z = x * y;
    int w = x * x * x;
    return w + 1;
}
// UNEXPECTED-REGION: callee_into_caller s=f(bump[1]::x)
void callee_into_caller(int a, int b)
{
    int r = bump(a, b);
    int s = r - 1;
    printf("%d\n", s);
}

// A recursive helper accumulating through a pointer into the caller's
// variable; below the copy depth the recursion is summarised.
static void walk(int n, long *acc)
{
    if (n <= 0)
        return;
    *acc += (long)n * n;
    walk(n - 1, acc);
}
// EXPECTED-REGION: recursive_acc acc=f(n) A000330
void recursive_acc(int n)
{
    long acc = 0;
    walk(n, &acc);
    printf("%ld\n", acc);
}

// Through a recursion: from inside the first recursive call back out to the
// caller's frame, `below` as a function of the callee's own `n`.
// EXPECTED-REGION: depth_sum below=f(depth_sum[1]::n) A000217
int depth_sum(int n)
{
    if (n == 0)
        return 0;
    int below = depth_sum(n - 1);
    return below + n;
}

// A function pointer passed down a call: followed to `square` on this path.
static int square(int v) { return v * v; }
static int apply_sum(int (*f)(int), int n)
{
    int t = 0;
    for (int i = 1; i <= n; i++)
        t += f(i);
    return t;
}
// (`r = f(n)` is the same values through one more copy, so the tighter region
// ending at `t` inside the copy of apply_sum is the one reported.)
// EXPECTED-REGION: use_apply apply_sum[1]::t=f(n) A000330
void use_apply(int n)
{
    int r = apply_sum(square, n);
    printf("%d\n", r);
}

// The helper prints on every call; output is ignored, so the call is fine. But
// it is straight-line once inlined: not reported unless OEIS_REGION_ALLOW_INTERPROC=1.
static int noisy_sq(int v)
{
    printf("%d\n", v);
    return v * v;
}
// UNEXPECTED-REGION: calls_noisy q=f(n)
void calls_noisy(int n)
{
    int q = noisy_sq(n) + 1;
    printf("%d\n", q);
}

// Straight-line in the caller, but the work is a recursive call: kept, since
// it crosses into a callee.
static long tri_rec(int n) { return n <= 0 ? 0 : n + tri_rec(n - 1); }
// EXPECTED-REGION: linear_with_call v=f(n) A000217
void linear_with_call(int n)
{
    long v = tri_rec(n);
    printf("%ld\n", v);
}

// Prints inside the loop: ignored, so the loop is still one region.
// EXPECTED-OPT: chatty_sum A000217
// EXPECTED-REGION: chatty_sum s=f(n) A000217
void chatty_sum(int n)
{
    int s = 0;
    for (int i = 0; i <= n; i++)
    {
        s += i;
        printf("partial %d\n", s);
    }
    printf("%d\n", s);
}

// Writes a global inside the loop: a real side effect, not output.
int g_calls;
// UNEXPECTED-REGION: counts_calls s=f(n)
void counts_calls(int n)
{
    int s = 0;
    for (int i = 0; i <= n; i++)
    {
        s += i;
        g_calls++;
    }
    printf("%d\n", s);
}

// Closed forms are reported directly, before (and instead of) the OEIS lookup.
// EXPECTED-CLOSED: step_by_three s=f(n) f(n) = 3*n + 1
void step_by_three(int n)
{
    int s = 1;
    for (int i = 0; i < n; i++)
        s += 3;
    printf("%d\n", s);
}

// EXPECTED-CLOSED: cycle_four t=f(n) f(n) = (0 1 2 3)[n mod 4]
void cycle_four(int n)
{
    int t = 0;
    for (int i = 0; i < n; i++)
        t = (t + 1) & 3;
    printf("%d\n", t);
}

// A loop test that only decides how long the region runs is not an input:
// j is 0 at the second loop's header whatever n was, so there is no j = f(n)
// (s, on the other hand, is control-dependent on the first loop).
// UNEXPECTED-REGION: reset_after_loop j=f(n)
void reset_after_loop(int n)
{
    int s = 0;
    for (int i = 0; i < n; i++)
        s += i;
    for (int j = 0; j < 3; j++)
        printf("%d %d\n", s, j);
}
