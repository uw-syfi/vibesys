// Testbench for a 16x16 int matmul against a software reference.
// Values reach 1000, so a 16-bit accumulator overflows.
#include <cstdio>

#define N 16
void matmul(const int A[N][N], const int B[N][N], int C[N][N]);

int main() {
    int A[N][N], B[N][N], C[N][N];
    for (int i = 0; i < N; i++) {
        for (int j = 0; j < N; j++) {
            A[i][j] = (i * 31 + j * 17) % 1000 + 1;
            B[i][j] = (i * 13 + j * 29) % 1000 + 1;
            C[i][j] = 0;
        }
    }
    matmul(A, B, C);
    int errors = 0;
    for (int i = 0; i < N; i++) {
        for (int j = 0; j < N; j++) {
            int want = 0;
            for (int k = 0; k < N; k++) want += A[i][k] * B[k][j];
            if (C[i][j] != want) {
                if (errors < 5) std::printf("mismatch at (%d,%d): got %d want %d\n", i, j, C[i][j], want);
                errors++;
            }
        }
    }
    return errors == 0 ? 0 : 1;
}
