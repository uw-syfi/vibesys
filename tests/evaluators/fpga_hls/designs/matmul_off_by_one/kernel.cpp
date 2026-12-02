// Wrong on purpose: the inner product skips the last term.
#define N 16

void matmul(const int A[N][N], const int B[N][N], int C[N][N]) {
row:
    for (int i = 0; i < N; i++) {
    col:
        for (int j = 0; j < N; j++) {
            int acc = 0;
        prod:
            for (int k = 0; k < N - 1; k++) {
#pragma HLS PIPELINE II=1
                acc += A[i][k] * B[k][j];
            }
            C[i][j] = acc;
        }
    }
}
