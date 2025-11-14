#include <stdio.h>
#include <stdbool.h>

// Function declarations
int fun_a(int x);
int fun_b(int x);
int fun_c(int x, int y);
int fib(int n);
bool fun_d(void);

int main(void) {
    int a = 10;
    int b = 5;

    /*int result_a = fun_a(a);
    int result_b = fun_b(a, b);
    bool result_c = fun_c();

    printf("fun_a(%d) = %d\n", a, result_a);
    printf("fun_b(%d, %d) = %d\n", a, b, result_b);
    printf("fun_c() = %s\n", result_c ? "true" : "false");*/

    return 0;
}

// Function definitions
/*int fun_a(int x) {
    return x * x;
}

int fun_b(int x) {
    return 2 * x;
}*/



int np(int n) {
    if (n < 0)
      return -1;
    else if (n == 0)
      return 1;
    else if (n == 1)
      return 12;
    else if (n == 2)
      return 42;
    else {
      int count = 0;
      count += 12;            // edge particles
      count += (n - 1) * 30;  // side particles
      for (int i = 1; i <= n - 2; i++)
        count += i * 20;  // body particles
      return count;
    }
  }


int getNpoints(int n) {
    int count = 0;
    for (int i = 0; i <= n; i++)
      count += np(i);
    return count;
  }

/*
int fib(int n) {
    if (n == 0) {
        return 0;
    }
    if (n == 1) {
        return 1;
    }
    return fib(n-1) + fib(n-2);
}*/


int fun_c(int x, int y) {
    // Example: return the sum of the two arguments
    return x + y;
}

bool fun_d(void) {
    // Example: always return true
    return true;
}
