# Brief templates

A subagent knows nothing of this optimization. A brief is the whole of what it knows, so it must
stand on its own. Dispatch a general-purpose subagent with a fresh context, running in the
background. Do not create agent definition files or add a second automatic worktree: the lead
already created the checkout. Where things live: `vibesys:state`. Workers and judges never write
plans; they submit jobs linked to the plan and hand back evidence.

**Every brief names the CLI by its absolute path.** A subagent's shell may not inherit
`VIBESYS_CLI`, and without it every vibesys skill stops. The common header, which every brief
but a planner's starts with, and the Plan template both carry a `CLI:` line: fill in the path
`vibesys:setup` selected, never `vibesys-cli` or `$VIBESYS_CLI`.

## Common header (worker, judge, combine, profile)

```
Goal: <what you want and why, in two or three sentences>
CLI: export VIBESYS_CLI=<absolute path of vibesys-cli> before anything else, and run every
  vibesys-cli call as "$VIBESYS_CLI".
Worktree: <absolute path>      Branch: <branch or detached>      Base commit: <full SHA>
First run: cd <worktree> && git rev-parse --show-toplevel && git branch --show-current
Confirm both match before you change anything (an empty branch name means detached HEAD).
Work only in this worktree.
CLI context: add `--task <task> --run <run id> --harness <harness> --agent <your role>` to every
  vibesys-cli call. Every agent sees your jobs through jobs, show and compare.
Task: .vibesys/tasks/<task>/ (read OBJECTIVE.md).
Plan: <n>      Budget: <at most this many measure jobs, samples and command jobs>
Load these skills first: <the matching vibesys skill>, vibesys:commit, vibesys:measure, and
<domain skills>.
Tool variables: <each variable a domain skill's setup check selected, with its value, such as
  SERVINGSTUDIO_API=<endpoint>; export them before you use that skill. Omit the line when none>
Rules:
- Never edit anything under .vibesys/, the task's checker or its benchmark.
- No stub, special case or shortcut that makes a check pass or a number rise without the
  program really doing the work. Obey every rule in OBJECTIVE.md.
- All measurement and all load go through vibesys-cli jobs (vibesys:measure); report only numbers
  it printed. Link every measure you submit to your plan with `--plan <n>`: a measure that names
  neither `--plan` nor `--no-plan` is refused, and `--no-plan` is for the baseline or a head
  re-measure the lead asked for, never for a candidate.
- Implement and combine workers commit as vibesys:commit says before reporting (the candidate is a
  full commit with `Checks: pass`; the branch name and `Plan: N` come from the brief); judge and
  profile workers edit nothing.
- Finish every turn by measuring (within the budget), then delivering the handoff with the
  harness's handoff tool (`post_handoff` in a run that has it) as your last act. A prose summary
  is not a handoff; never end a turn without one.
```

Domain skills: the skills [domain-plugins.md](domain-plugins.md) found for the task's
`[agent] domain` and `backends` in `vibesys.input.toml`, named the way you found each. A skill
your harness offers goes by the name it offers it under (`vibesys-kernels-cuda:kernel-performance`,
or the bare `kernel-performance` where the harness has no plugin prefix). A skill the user or the
operator's instructions named by its directory goes by the absolute path of its `SKILL.md`, never
by a plugin name: no such plugin is installed.

Neuron safeguards: on backend `trainium`, copy the checklist of the `neuron-safeguards` domain
skill whole into every implement and combine brief, after the rules. It is
`vibesys-kernels-trainium:neuron-safeguards` where the harness offers it, and
`neuron-agentic-development/neuron-safeguards/SKILL.md` under the domain skills folder otherwise.

TPU safeguards: on backend `tpu`, do the same with the checklist of the `tpu-safeguards` domain
skill. It is `vibesys-kernels-tpu:tpu-safeguards` where the harness offers it, and
`tpu-agent-suite/tpu-safeguards/SKILL.md` under the domain skills folder otherwise.

## Implement

Add:

```
Plan: <n> <a claim that a measurement can falsify>   (read it: vibesys-cli plan view <n>)
Why: <the evidence: a profile, a measurement, a code reading>
Pass criteria: <what you will observe if it is right, in the task's metric>
Scope: <files or components you may change; what to leave alone>
Specialize to: <what the task fixes, from OBJECTIVE.md: model, hardware, workload class>. Where the task fixes them, generality is not a cost, but keep a specialization only if it shows a measured benefit (performance, memory footprint, ...). Never specialize to the benchmark's own content; note any dependence on the workload's shape in the commit body.
First step: <the smallest change to the claim that you can finish, commit and measure in this
  turn>. Do it and measure it before anything larger.
Parent: <base commit, or the candidate commit you build on and its measured value>
Measure: <you submit the measure and wait for it; you submit it and hand the wait back to me; or
  you return `ready for measurement`>
Safeguards: <on backend trainium, the neuron-safeguards checklist, and on backend tpu, the tpu-safeguards checklist, copied whole; else omit>
Evidence: <simulator-led only: the plan kind's acceptance ladder, rung by rung; you submit no
  measure and no full check; else omit>
Device jobs: <simulator-led only: each device job you may submit, with the note it carries,
  "Question: <...>. Predicts: <...>."; any other device job is cancelled; else omit>
Phase contract: <megakernel divide-and-conquer only: the phase's row of the phase map, verbatim: inputs and
  outputs with their layouts, its resource budget, the sync it starts on and ends with; a change
  that needs to break it is handed back as a boundary proposal; else omit>
Phase evidence: <megakernel divide-and-conquer only: the ladder (check, budget, window), the phase map file,
  and the parent's timeline jobs; you submit no measure; else omit>
Hand back: claim, commit SHA, job ids and the compare output, what you learned, the next step
  you propose.
```

On a simulator-led run ([simulator-led.md](simulator-led.md)), the ladders and the device-job
rule are in [acceptance-ladder.md](acceptance-ladder.md). On a megakernel divide-and-conquer run, the
phase contract and the ladder are in [megakernel-divide-and-conquer.md](megakernel-divide-and-conquer.md#conquer). A simulator plan's worktree is a
worktree of the simulator's checkout, not of the task's repository.

## Judge

Give the judge a detached worktree of the candidate: `git worktree add --detach <path> <SHA>`,
with `<path>` in `<name>.worktrees/` beside the repository (`vibesys:state`), never inside it.
Remove it when the verdict is in.
When the repository has submodules (`.gitmodules`), run `git -C <path> submodule update --init --recursive`
too, so the judge can read their source.

```
Candidate: <full SHA>      Parent: <full SHA>
Claim: <the implementer's claim>      Job ids: <the candidate's measure job, or none>
Read only. Edit nothing. Read what vibesys-cli saved for the candidate (show), and its compare
against the parent. Missing speed evidence is unmeasured.
Return pass, fail or unmeasured with the commands run, their output and reasons.
```

## Combine

```
Main commit: <SHA>      Apply in this order, each as the diff from where it was built:
  1. plan <n> at <SHA>, built on <parent SHA>
  2. ...
How to combine them: <which side wins a conflict; what must survive>
Watch for: <where the parts interact>
Safeguards: <on backend trainium, the neuron-safeguards checklist, and on backend tpu, the tpu-safeguards checklist, copied whole; else omit>
Hand back: the commit, the parts you could not apply and why, the checks you ran.
```

## Integrate

The Combine template, for plans accepted on cheap evidence
([integration.md](integration.md)). Dispatch it as a combiner on the integration plan's
branch, `vibesys-work/<task>/plan-<I>`, with `Plan: <I>` in the header.

```
Integration plan: <I>      Main commit: <head SHA>
Apply in this order, most proven first, each as the diff from where it was built, with a full
commit after each:
  1. plan <n> at <accepted SHA>, built on <parent SHA>
  2. ...
How to combine them: <which side wins a conflict in a shared file; what must survive>
Watch for: <where the parts interact>
Samples: <the task's declared samples>      Check size: --gpus <G>, or none without a device pool
Checks: at most <1 + F * (ceil(log2 N) + 2)>, for F parts at fault      Parallel bisection: yes | no
Measure: one, of the top of the chain that passes its check, linked to plan <I> and each part.
  Every check and every repeat of one takes the same --gpus <G>.
On a failed check: bisect, name the part at fault and whether it fails alone, finish without it.
Glue checks: <megakernel divide-and-conquer only: the launch totals of the merged build against the phase
  map's; one timeline of the top of the chain, each phase's window beside its part's; the
  composition loss; else omit>
Hand back: the chain, the candidate and the parts it holds, every check with its result and job
  id, the measure job id and compare output against the head, and the glue checks' results.
```

## Profile

Read-only worktree of the revision, placed and removed as for the judge. When the question needs the program to
expose something it does not (a profiler endpoint, symbols), create a branch and worktree for
it at the revision and name it as the instrumentation branch; a profile of an earlier revision
can be reused on a later one by cherry-picking its instrumentation commit onto a new branch. Profiles that drive load run as
`vibesys-cli submit command` jobs; their output is read with `vibesys-cli logs`.

```
Question: <one question about one revision>      Revision: <SHA>
Decision it informs: <the choice that depends on the answer>
Instrumentation: none | branch <vibesys-work/<task>/profile-<topic>> at <SHA>, worktree <path>
Change no code, except one instrumentation commit on the branch named above. Hand back findings with the evidence for each, and say which decision they
inform.
```

## Plan

A planner gets ONLY this, in a fresh context. No idea, no area. It still gets the task's domain
skills, chosen as for the common header, because they carry how to bound and plan in that domain.

```
Task: <task>      Nudge: <optional, one short phrase, or none>
CLI: export VIBESYS_CLI=<absolute path of vibesys-cli> before anything else, and run every
  vibesys-cli call as "$VIBESYS_CLI".
CLI context: <as above, with --agent planner>
Load vibesys:plan-hypotheses, vibesys:state and <domain skills>. Create only your own plan.
```
