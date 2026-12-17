# TPU optimization floor

A Cloud TPU is not a GPU. Every program is compiled ahead of execution by XLA, so the optimization floor is closer to Trainium's than to CUDA's, and several CUDA reflexes are counterproductive here. Start from this file, not from the CUDA one. The stack is libtpu under JAX (custom kernels in Pallas / Mosaic) or under vLLM's TPU platform, which serves PyTorch-defined models on the same compiler.

## 1. Compiled, static-shape hot path

XLA compiles one executable per input shape, and a new shape is a new compile (seconds to minutes). A dynamically-shaped serving loop that is optimal on CUDA recompiles under load here, and shows up as a slowdown or a stall, not as a slow kernel.

- **Bucket** the token count per step and the batch width; pad up to the nearest bucket. vLLM's TPU platform does this itself, governed by `--max-num-batched-tokens` and `--max-num-seqs`.
- **Padding is correct on this backend**, not a baseline to eliminate. The CUDA guidance to remove padding through variable-length packing does not transfer.
- Keep the bucket ladder small (each bucket is a separate compiled executable) and compile every bucket the benchmark sends before measuring.
- Zero recompiles after warm-up: run with `jax.config.update("jax_log_compiles", True)` (JAX) or read the server log (vLLM), and treat any compile during the measured window as a bug.

## 2. Persistent compile cache

Without a warm cache, every process start pays full compilation. VibeSys's `tpu` backend points `JAX_COMPILATION_CACHE_DIR` and `VLLM_XLA_CACHE_PATH` at a host directory that persists across rounds. A "slow startup" report on TPU is almost always a cold cache or a shape outside the ladder.

## 3. KV cache resident in HBM, attention through a Pallas kernel

Preallocate the KV cache in HBM once and update it in place inside the compiled step; only token ids, positions and the block table go in, and sampled ids come out. vLLM's TPU platform pages the cache and reads it with a ragged paged-attention Pallas kernel that handles mixed prefill and decode in one call; keep that path rather than a naive `softmax(QKᵀ)V` that materializes scores in HBM.

## 4. One program owns the chips

libtpu gives one process exclusive use of the chips it opens. A benchmark client, profiler or test that imports JAX while the server holds the chips fails to start, so run clients that do not touch the TPU (an HTTP load generator), and stop the server before running an on-chip probe. The `tpu-safeguards` skill lists this with the other TPU-specific traps.

## 5. BF16, MXU-shaped matmuls, on-device sampling

BF16 is the serving precision; FP8 needs a generation whose MXU supports it (read `fp8_ops_per_second` from `pltpu.get_tpu_info()`, see [`hardware.md`](hardware.md)). Matmul dimensions that are multiples of the MXU width keep it full; odd widths pad inside the compiler. Keep sampling on device and read back only the sampled ids.

## Then

- **Tensor parallelism** across chips over ICI when weights plus cache exceed one chip's HBM: shard with a JAX mesh, or vLLM's `--tensor-parallel-size`. Price the collectives first with the `roofline-analysis` skill.
- **Custom Pallas kernels**: the `write-tpu-kernels` skill (design, accuracy oracle, microbenchmark, probes), with `code-reference` for an upstream example of each Pallas pattern. These are the TPU analog of writing Triton/CUTLASS kernels, and unlike NVIDIA kernel authoring they are *in scope* for this collection.
- **The floor itself**: the `roofline-analysis` skill computes per-op FLOPs, HBM bytes and collective volume, so a gap is measured against what the chip can do, not against another implementation.

## What does not apply

| CUDA technique | On TPU |
|:--|:--|
| CUDA graphs / `mode="reduce-overhead"` | N/A: every XLA program is already one compiled executable |
| Dynamic shapes / `mark_dynamic` | N/A: bucket instead |
| Eliminating padding | **Inverted**: bucketed padding is required |
| FlashInfer / FlashAttention / Triton kernels | N/A: Pallas kernels (vLLM's ragged paged attention, or your own) |
| `nvidia-smi`, nsys, NCU | N/A: `tpu-info` and XProf, see [`profiler.md`](profiler.md) |

## See also

- [`hardware.md`](hardware.md): what to read off the chip, and where the generation facts live
- [`profiler.md`](profiler.md): XProf
