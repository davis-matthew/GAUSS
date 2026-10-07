// Region tests for C++: member state reached through `this`, local
// objects, and std::ostream output. Same annotation format as tests_regions.c.

#include <cstdio>
#include <iostream>

struct Counter
{
    long total = 0;
    int steps = 0;

    void add(int i)
    {
        total += (long)i * i;
        steps++;
    }

    // The method as a root: `this` gets a stand-in object, so the field is
    // the output.
    // EXPECTED-REGION: Counter::sumTo this->total=f(n) A000330
    long sumTo(int n)
    {
        total = 0;
        for (int i = 1; i <= n; i++)
            add(i);
        return total;
    }
};

// A local object: its fields are variables, and `this` in the copied methods
// is followed to it. (`r = f(n)` is the same values one copy later, so the
// tighter region ending at the field is the one reported.)
// EXPECTED-REGION: main c.total=f(n) A000330
int main()
{
    int n;
    std::cin >> n;
    Counter c;
    long r = c.sumTo(n);
    std::cout << r << std::endl;
    return 0;
}

// A getter: the input is a field. (Out of line, so that it is emitted even
// though nothing calls it.)
struct Tri
{
    int n;
    long value() const;
};
// EXPECTED-REGION: Tri::value s=f(this->n) A000217
long Tri::value() const
{
    long s = 0;
    for (int i = 1; i <= n; i++)
        s += i;
    return s;
}

// std::cout inside the loop is ignored.
// EXPECTED-REGION: chattyCube c=f(n) A000578
void chattyCube(int n)
{
    long c = 1;
    for (int k = 0; k < 3; k++)
    {
        c *= n;
        std::cout << "step " << k << ": " << c << std::endl;
    }
    std::cout << c << "\n";
}

// A struct passed by pointer and filled in by a helper.
struct Pair
{
    long a, b;
};
static void fibStep(Pair *p)
{
    long t = p->a + p->b;
    p->a = p->b;
    p->b = t;
}
// EXPECTED-OPT: fibViaStruct A000045
// EXPECTED-REGION: fibViaStruct p.a=f(n) A000045
void fibViaStruct(int n)
{
    Pair p = {0, 1};
    for (int i = 0; i < n; i++)
        fibStep(&p);
    printf("%ld\n", p.a);
}
