// 64-element vector add, one element per cycle.
#define N 64

void vadd(const int a[N], const int b[N], int c[N]) {
add:
    for (int i = 0; i < N; i++) {
#pragma HLS PIPELINE II=1
        c[i] = a[i] + b[i];
    }
}
