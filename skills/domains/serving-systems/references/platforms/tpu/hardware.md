# Google Cloud TPU for serving

TPU generations differ in HBM size, bandwidth, MXU width, FP8 support and how many TensorCores a chip has, so read the numbers off the chip you are on rather than from a datasheet. For how a served model maps onto the hardware, see [`floor.md`](floor.md); for writing kernels, the `write-tpu-kernels` skill.

## Read the chip you have

```python
import jax
from jax.experimental.pallas import tpu as pltpu

print(jax.devices())          # one entry per addressable TensorCore; device_kind names the generation
print(pltpu.get_tpu_info())   # per-TensorCore capacities and peak rates
```

`tpu-info`, when the image has it, shows each chip's HBM use and which process holds it.

## The denominator trap

`pltpu.get_tpu_info()` describes **one TensorCore**, which on some generations is half a chip. On those generations it divides HBM capacity, HBM bandwidth and peak FLOP rates by the TensorCores per chip but does **not** divide VMEM or SMEM, which are already per core. Compare a divided field against a chip-level datasheet and you are off by 2×; multiply an undivided field back up and you budget for VMEM that does not exist. The `write-tpu-kernels` skill's `references/write-tpu-kernels/hardware-facts.md` records which fields are divided on which generation, with the source it was read from.

## What a kernel author sees

- **HBM**: device memory; weights and the KV cache live here. Its bandwidth is the decode floor.
- **VMEM**: the on-core vector scratchpad a Pallas kernel tiles into (tens of MiB). Working tiles must fit here, double-buffered.
- **SMEM**: small scalar memory for indices and block tables.
- **MXU**: the matmul systolic arrays; `num_mxus` and `mxu_column_size` in `get_tpu_info()`.
- **VPU**: vector unit for elementwise work, laid out as sublanes × lanes (8 × 128 for 32-bit data). Block shapes whose last two dimensions do not respect that layout force relayouts or fail to lower.
- **ICI**: the chip-to-chip interconnect a slice's collectives run over; its topology (for example 2x2x1) is part of the slice name.

## Sizing a deployment

- Weights plus KV cache at the target concurrency must fit HBM across the chips the model is sharded over; the `roofline-analysis` skill estimates KV capacity and maximum concurrent requests.
- Decode is HBM-bandwidth bound at small batch; prefill is MXU bound. Report both against the floor `roofline-analysis` gives, not against another engine.
