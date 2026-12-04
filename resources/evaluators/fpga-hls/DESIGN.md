# FPGA HLS Evaluator Design

The evaluator grades a candidate FPGA accelerator written in high-level
synthesis (HLS) C++ for tasks in the `fpga-hls` domain. It answers three
questions in order: is the design correct, does it fit the target device at
the target clock, and how fast is it. When a design does not fit, it names the
binding limit with the report numbers that show it.

AMD Vitis does the hardware work. It is slow (synthesis takes minutes and
implementation can take far longer), it needs a licensed install, and CI does
not have it. The design therefore keeps every decision in code that runs
without Vitis, and confines Vitis to one narrow shell that the tests replace
with recorded reports.

## Terms

- **Stage**: one Vitis flow step. In order: C simulation (runs the C++ against
  the testbench), C synthesis (produces RTL and estimates of latency and
  resources), co-simulation (runs the generated RTL against the same
  testbench and measures cycles), and implementation (places and routes the
  design on the device and reports real resource use and timing).
- **Device**: the target FPGA part, for example `xc7a35tcpg236-1` (the Artix-7
  on a Digilent Basys 3 board). Its capacity per resource class (LUT,
  flip-flop, DSP, block RAM, UltraRAM) lives in the evaluator's device table.
- **Slack**: how much time is left in the clock period on the slowest path.
  Negative worst slack means the design does not close timing at the target
  clock.
- **Binding limit**: the resource class or the timing constraint that a design
  exceeds, or the one closest to its limit.
- **Verdict**: the evaluator's result for one candidate: failed correctness,
  infeasible with a binding limit, or feasible with measured performance.

## Who owns what

The task owns the reference, the testbench, the accuracy checker, the device
part, the clock period and the problem shape. It passes the part and clock to
the evaluator as entrypoint arguments. The evaluator writes the Vitis script
itself. The candidate supplies only kernel source files. Nothing the
candidate edits can change the part, the clock, the testbench or the tool
configuration; the example registry's trust-policy check keeps the files the
commands read out of the candidate's writable set.

The package exposes one entrypoint, `fpga-hls`, with two commands. A task's
`[check]` runs `fpga-hls check`: C simulation, and with `--cosim` also
synthesis and co-simulation; it exits 0 only when every stage passed. A task's
`[measure]` runs `fpga-hls measure`: C simulation, synthesis, co-simulation and
implementation, and writes an evaluator result protocol 2 stream to
`--vs-output`. Both take `--top`, `--testbench` (repeatable), `--part` and
`--clock-ns`, and the kernel as either `--kernel` (repeatable) or
`--workspace ${PROJECT_ROOT} --kernel-dir <dir>`: every C/C++ source in that
directory of the candidate's checkout, skipping symbolic links. Tasks use the
second form, so the files the candidate edits are found in its workspace
rather than listed as task inputs, which the trust-policy check keeps
read-only. A directory with no sources is the candidate's failure, decided
before any tool runs.

Measure always co-simulates, because co-simulation is the only latency the
candidate cannot change with pragmas. A feasible design reports
`latency_cycles` (the worst case over the testbench's calls), `latency_ns` (at
the task's clock), `achieved_period_ns`, and the use of each resource class.

## Structure: pure core, thin shell

The core is pure functions over typed values:

- **Report parsing**: raw report files to typed numbers (latency in cycles,
  initiation interval, estimated and achieved clock, worst slack, use of each
  resource class). A missing or malformed field is an error that names the
  file and the field, never a silent zero.
- **Verdict**: typed reports plus a device to a verdict. Post-implementation
  numbers replace synthesis estimates whenever both exist.
- **Stage machine**: the current stage and its result to the next stage or a
  stop. Every stop records its reason, such as "stopped after csynth: DSP 768
  of 90". After synthesis it stops early only on hard blocks (DSP, block RAM,
  UltraRAM), which synthesis binds exactly; fabric estimates (LUT, flip-flop)
  are pessimistic (the smoke GEMV estimated 562 LUTs and used 442), so they wait
  for implementation.

The shell is the only code that knows Vitis commands, paths and environment
variables. It sits behind one interface, `HlsToolchain`, whose one method,
`run(stage)`, runs a stage of the job the toolchain was built for and returns
what happened without judging it: the exit status and log with the solution
directory, a timeout, or a tool that could not start. The stage machine names
the stage, so one method keeps every toolchain the same shape.

`HlsToolchain` has two implementations:

- `VitisHlsToolchain` runs the real tools as subprocesses with a configurable
  timeout per stage.
- `RecordedHlsToolchain` replays report directories captured from real runs.
  It also injects faults: a crash, a timeout, a license failure, or a report
  directory that is partial or missing.

Both pass the same contract suite. The real implementation runs that suite
only on a host with Vitis installed.

## Failure classification

A failed stage maps to the existing `EvidenceFailureKind`:

- **Workload**: the candidate failed: wrong outputs, a synthesis error caused
  by its code, a resource class over capacity, or negative slack. This is a
  permanent fact about that candidate.
- **Infrastructure**: the machinery failed: a license error, a missing tool,
  a crash of the tool itself, or a stage timeout. This says nothing about the
  candidate and must never become an infeasibility verdict.
- **Ambiguous**: the evaluator cannot tell which one occurred.

Getting this wrong in the infrastructure-to-workload direction is the worst
error the evaluator can make, because it would turn a tool problem into a
false hardware limit.

Classification reads the log from the most specific evidence down. An `ERROR`
line that names a license or `HLS 200-1023` is infrastructure, whatever else
the log says: a missing license reports itself as an unsupported part. An
informational license line is not. A co-simulation whose simulator could not
build its model of the RTL (the generated C failed to compile, or the snapshot
is missing) is infrastructure, although co-simulation then also reports FAIL:
the candidate never ran. Then a failed testbench run (C or RTL) is workload, a
tool crash is infrastructure, any other `ERROR` line is workload, and a nonzero
exit that names nothing is ambiguous. A stage that exits cleanly but leaves a
missing or malformed report is infrastructure; C simulation writes no report,
so a clean exit without its "CSim done" line is infrastructure too (a tool that
fails to start can still exit 0).

Measure carries the classification to VibeSys in the protocol's `error_kind`.
A candidate's failure is `requirement_not_met`, naming `correct-results`,
`fits-<class>`, `meets-timing` or `passes-<stage>`, so it is never measured
again; an infeasible design also reports the binding limit's use against its
capacity as the partial measurement. Infrastructure and ambiguous failures are
`transient`, so they may be measured again. Check reports through its exit
status alone (1 workload, 3 infrastructure, 4 ambiguous, 2 usage), which the
check stage does not yet distinguish.

## Correctness properties

| Property | Cheapest check |
| --- | --- |
| The candidate cannot change the part, clock, testbench, reference or tool script. | By construction: they come from task arguments and the evaluator's own script, and the trust-policy check covers the files. |
| A verdict is feasible exactly when every resource class is at or under capacity and worst slack is at least zero. | Property test over generated report numbers and every device in the table. |
| An infeasible verdict names a limit that the report numbers exceed. | The same property test. |
| Implementation numbers override synthesis estimates when both exist. | Unit test on recorded report pairs. |
| Tool, license and timeout failures are infrastructure, never workload. | Fault injection through `RecordedHlsToolchain`. |
| No later stage runs after an earlier stage fails, and every stop records its reason. | Stage-machine tests with `RecordedHlsToolchain`. |
| Known-wrong kernels fail correctness. | Off-by-one, too-narrow accumulator and skipped-row kernels must fail C simulation. |
| Latency cannot be changed by pragmas alone. | Co-simulation cycles are compared with the synthesis estimate; a mismatch beyond the tolerance is flagged, which catches trip-count hints that disagree with real loop bounds. |
| Malformed reports fail loudly. | Parser tests on truncated reports and reports with missing fields. |

## Verification ladder

Each level runs only after the one below it passes.

1. **Static.** Typed `Device`, `Stage` and `Verdict` values. The device table
   refuses a part it does not list.
2. **Unit and property tests.** Parser, verdict and stage machine against
   recorded reports. These are deterministic and run in CI in seconds.
3. **Fault injection.** Crashes, timeouts, license errors and partial report
   directories through `RecordedHlsToolchain`.
4. **Real tier, on a host with Vitis.** Four designs whose outcomes are known
   in advance:
   - a 64-element vector add, which fits;
   - a baseline tutorial matmul, which fits;
   - a matmul unrolled past the device's 90 DSPs, which is infeasible with DSP
     binding;
   - a design constrained to a clock it cannot meet, which is infeasible with
     timing binding.

   Their report directories become the fixtures for level 2, which also
   checks that the recorded replay matches the real tools.
5. **Live.** One small VibeSys run on the tutorial matmul task, run only when
   level 4 passes, so a broken evaluator never costs a full agent run.

These levels map onto the repository's test tiers: levels 1 to 3 are
deterministic-tier tests, and level 4 belongs with the real tiers.

Where they live:

- The designs, with three known-wrong kernels (off by one, a 16-bit
  accumulator, a skipped row), are under `tests/evaluators/fpga_hls/designs`,
  and their recordings under `tests/evaluators/fpga_hls/recorded`, one
  directory per stage holding `outcome.json`, the log lines classification
  reads, and only the report files the parsers read.
  `tests/evaluators/fpga_hls/record_fixtures.py` records them again on a Vitis
  host, replacing machine-local paths with `@WORK@`, `@REPO@` and `@HOME@`.
- Levels 1 to 3 are `tests/evaluators/test_fpga_hls_core.py` and
  `tests/evaluators/test_fpga_hls_flow.py`.
- Level 4 is `tests/e2e/test_fpga_hls_vitis_real.py`, skipped unless
  `VIBESYS_REAL_VITIS=1` and `vitis-run` is on `PATH`. It checks each real
  outcome against both the known outcome and the replay of the recording.

## Current limits

- Only parts listed in the device table can be targeted; the first entry is
  `xc7a35tcpg236-1`.
- Measurements come from reports and co-simulation, not from a programmed
  board.
- A run-level infeasibility verdict is not modeled: a design that does not
  fit is a workload failure of that candidate.
- The evaluator runs where Vitis runs. It needs Python 3.11 or later and
  nothing outside the standard library, so it runs with the `python3` of a
  Vitis host. Vitis 2026.1 and later need a license file even for the free
  BASIC tier; without one every stage fails as infrastructure.
- Co-simulation warns about, and can fail on, long Windows paths, so a
  `--work-dir` on Windows should be short.
