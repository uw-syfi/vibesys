// Infeasible on purpose: pipelining the row loop unrolls every product of a row,
// 16x16 32-bit multipliers bound to DSPs, far past the Artix-7 35T's 90.
#define N 16

void matmul(const int A[N][N], const int B[N][N], int C[N][N]) {
#pragma HLS ARRAY_PARTITION variable=A dim=2 complete
#pragma HLS ARRAY_PARTITION variable=B complete dim=0
#pragma HLS ARRAY_PARTITION variable=C dim=2 complete
row:
    for (int i = 0; i < N; i++) {
#pragma HLS PIPELINE II=1
    col:
        for (int j = 0; j < N; j++) {
            int acc = 0;
        prod:
            for (int k = 0; k < N; k++) {
                int p = A[i][k] * B[k][j];
#pragma HLS BIND_OP variable=p op=mul impl=dsp
                acc += p;
            }
            C[i][j] = acc;
        }
    }
}
