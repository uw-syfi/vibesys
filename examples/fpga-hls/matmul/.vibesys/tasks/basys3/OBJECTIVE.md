Make a 16x16 integer matrix multiply as fast as possible on an AMD Artix-7 35T
FPGA (`xc7a35tcpg236-1`, the Digilent Basys 3) at a 10 ns clock, written in
Vitis HLS C++.

Headline metric: `latency_cycles` (minimize), the worst-case latency of one call
measured by C/RTL co-simulation.

Preserve the required interface:
- Keep the top function `matmul` in a C/C++ source under `src/`, with the signature
  `void matmul(const int A[16][16], const int B[16][16], int C[16][16])`.
- Compute exactly `C = A * B` in 32-bit integers for every input; the trusted
  testbench checks every element against a software reference.

The design must fit the device and close timing: every resource class (LUT,
flip-flop, DSP, block RAM) at or under the part's capacity after place and
route, and worst slack at least zero at 10 ns. The part has 90 DSPs, so fully
unrolling the multiply does not fit. A design that does not fit is rejected
with the binding limit named; latency comes from co-simulation, so trip-count
or latency pragmas cannot change it.

Start from the baseline in `src/matmul.cpp`: a pipelined inner product, correct
and slow.
