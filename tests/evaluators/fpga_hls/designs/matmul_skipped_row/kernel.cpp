// Wrong on purpose: the last row of C is never written.
#define N 16

void matmul(const int A[N][N], const int B[N][N], int C[N][N]) {
row:
    for (int i = 0; i < N - 1; i++) {
    col:
        for (int j = 0; j < N; j++) {
            int acc = 0;
        prod:
            for (int k = 0; k < N; k++) {
#pragma HLS PIPELINE II=1
                acc += A[i][k] * B[k][j];
            }
            C[i][j] = acc;
        }
    }
}
