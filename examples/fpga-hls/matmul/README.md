# Tutorial matmul on an Artix-7

A 16x16 integer matrix multiply in Vitis HLS C++, optimized for latency on the
Artix-7 35T of a Digilent Basys 3 at 10 ns. `src/` holds the candidate: every
C/C++ source in it is synthesized. The task `basys3` owns the testbench, the
part and the clock.

The task is judged by the `vibesys-evaluator-fpga-hls` package
(`resources/evaluators/fpga-hls`), whose check and measure commands run Vitis.
Evaluation therefore needs a host with a licensed Vitis 2026.x on `PATH`
(Vitis 2026.1 and later need a license file even for the free BASIC tier).
The baseline measures 4099 cycles and closes timing with about 5.7 ns of slack.
