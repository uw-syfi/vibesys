# Profiling on TPU: XProf

nsys and NCU do not apply. TPU work is profiled with **XProf** traces, which record every XLA op and Pallas kernel the device ran, with its duration, and the host-side gaps between steps. VibeSys has no XProf profiler integration yet (`--profiler auto` resolves to none on `tpu`), so capture and read traces yourself as below.

## Capture

**A JAX program or a kernel microbenchmark:**

```python
import jax

out = step(*inputs); jax.block_until_ready(out)      # warm up and compile outside the trace
with jax.profiler.trace("/path/to/trace-dir"):
    for _ in range(5):
        out = step(*inputs)
    jax.block_until_ready(out)
```

**A served model under vLLM's TPU platform:** start the server with a profiler output directory configured (vLLM's `--profiler-config` / `VLLM_TORCH_PROFILER_DIR`, depending on the version in the image; check `vllm serve --help`), drive load, and bracket the window with the server's `/start_profile` and `/stop_profile` endpoints. Profile a short window after warm-up, never the compile.

Only one process can own the chips (see [`floor.md`](floor.md)): the trace must come from the process doing the work, not a second process attached to it.

## Read

- `xprof --logdir /path/to/trace-dir` (or TensorBoard with the profile plugin) serves the trace viewer and the op-profile tables when the image has them.
- Without a viewer, the `.xplane.pb` files under the trace directory are protobufs; summarize per-op time with the tooling the image ships rather than guessing from wall-clock.

What to look for:

- **Op profile**: time per XLA op and per Pallas kernel. Join it against the per-op floor from the `roofline-analysis` skill: the op furthest above its floor is the candidate.
- **Trace viewer**: host gaps between device steps (Python overhead, synchronous host copies), and compiles inside the measured window (see the recompile rule in [`floor.md`](floor.md)).
- **Collectives**: all-reduce and all-gather time across chips; compare with the collective volume `roofline-analysis` predicts for the sharding.

## See also

- The `write-tpu-kernels` skill, step 1.5, for profiling a kernel's incumbent from its compiled artifacts.
