---
name: tpu-safeguards
description: "Required safeguards for any change that runs on Google Cloud TPU, and how to follow the vendored tpu-agent-suite skills (write-tpu-kernels, code-reference, roofline-analysis) inside a VibeSys run: a checklist a lead copies into every implement and combine brief and a planner checks before freezing a plan. Use when briefing, planning or implementing a change for a task on the tpu backend, above all one that adds a Pallas kernel, changes compiled shapes, or must pass an on-chip correctness check."
---

# TPU safeguards

A TPU task runs on a Cloud TPU host: libtpu drives the chips, JAX and Pallas (or vLLM's TPU
platform) compile through XLA, and a candidate's compiled program is only proven on the chip.
Several failures show only there, late, and cost a whole protected check. These safeguards make
them fail fast and cheap.

## Checklist

Lead: copy this block whole into every implement and combine brief. Planner: check your plan
against items 4 and 5 before you write its body.

```
Safeguards (TPU):
1. One process owns the chips. libtpu gives a process exclusive use of the chips it opens, so a
   test, probe or profiler started while a server holds them fails or hangs. Stop the server
   first, or drive the check through the running server; on a startup error that names a chip
   already in use, find and stop the holder instead of retrying.
2. Time only finished work. JAX dispatches asynchronously: call `block_until_ready()` on the
   outputs before reading the clock, warm up past the first (compiling) call, and report the
   median of several runs.
3. Keep compiled shapes fixed. A new input shape triggers an XLA recompile that can take minutes
   and lands inside the measurement. Pad to the buckets the server already compiles, warm up
   every bucket the benchmark sends, and check the server log for compiles after warm-up.
4. Pallas `interpret=True`, CPU runs and a reference comparison on CPU do not show a kernel is
   correct or fast on the chip: Mosaic lowering errors and tiling faults appear only there. Run
   the kernel on the chip against the reference at the largest shapes the run uses, and pass the
   task's correctness check on the chip before you claim.
5. Every launch requirement the plan pins (flag, environment variable, libtpu, JAX or vLLM
   version, chip count, topology) must also hold for the input revision: the baseline is checked
   with the same launch.
```

## Why each item

1. **Chip ownership.** A second process that imports JAX on a host whose chips are held cannot
   initialize them, and depending on the version it errors or waits. A killed server can leave
   its claim behind until the process is reaped.
2. **Async dispatch.** Without a barrier the clock measures dispatch, not execution, and a fast
   number is an artifact. The first call also includes compilation.
3. **Recompiles.** XLA compiles one program per input shape. A change that lets a new shape
   through looks like a slowdown or a hang under load, and the cause is in the compile log, not
   the kernel.
4. **On-chip proof.** Interpret mode checks the kernel's arithmetic, not its lowering, its memory
   layout or its speed. The tiling rules the `write-tpu-kernels` references give are enforced only
   when Mosaic compiles for a real chip.
5. **Launch requirements.** Read the input revision (`git show <input sha>:<path>`) for each
   requirement the plan pins. When it cannot hold there, make the candidate's own code supply it
   instead of the launch.

## Reading the vendored tpu-agent-suite skills

`write-tpu-kernels`, `code-reference` and `roofline-analysis` come from Google's
tpu-agent-suite, whose skills run inside that suite's own runtime and subagents. VibeSys ships
neither, so read their instructions this way:

- **Paths.** `references/...`, `scripts/...` and `schemas/...` are relative to the skill's own
  directory, beside its `SKILL.md`. The scripts need only the Python standard library.
- **`<suite-runtime> compute inspect --json`.** You are already on the TPU host. Read the chip
  type and count from `python -c "import jax; print(jax.devices())"` (each device's
  `device_kind`), or `tpu-info` when the image has it.
- **`<suite-runtime> compute run --code F ...`.** Run `F` directly in your workspace; `--input`
  and `--output` files are local paths there. Respect item 1: the chips must be free.
- **`<suite-runtime> compute submit`, `job wait`, `job logs`.** Start the command in the
  background with its output in a log file, and read the log when it finishes. The suite's rule
  holds: never `sleep` in the foreground to wait.
- **The suite's `tpu-diagnostics` subagent.** Do its work yourself: capture an XProf trace with
  `jax.profiler.trace(<dir>)` around the measured region (or vLLM's TPU profiler for a served
  model), and read it with the `xprof` tools when the image has them. When it does not, say the
  profile is missing rather than inferring one.
- **Skills not vendored** (`accuracy-check`, `critical-review`, `exit-review`, and the rest of
  the suite). The task's accuracy checker and benchmark, and the run's judge, take their place.
  Where a vendored skill asks for one, use the task's own command.
- **Stops for a human.** A VibeSys run has no human in the loop. Where a vendored skill says to
  stop for approval, record the decision and its evidence in your report and go on.
- **`<suite-runs>`, `<suite-package>`.** The suite's own directories; use a directory in your
  workspace instead.
