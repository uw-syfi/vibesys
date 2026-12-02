// Testbench for vadd: c[i] == a[i] + b[i] for all 64 elements.
#include <cstdio>

#define N 64
void vadd(const int a[N], const int b[N], int c[N]);

int main() {
    int a[N], b[N], c[N];
    for (int i = 0; i < N; i++) {
        a[i] = i * 7 - 100;
        b[i] = 3 * i * i;
        c[i] = 0;
    }
    vadd(a, b, c);
    int errors = 0;
    for (int i = 0; i < N; i++) {
        if (c[i] != a[i] + b[i]) {
            std::printf("mismatch at %d: got %d want %d\n", i, c[i], a[i] + b[i]);
            errors++;
        }
    }
    return errors == 0 ? 0 : 1;
}
