"""Whole evolve runs on the production shell, simulated by vs-dst: the end result only.

The flow stories (`test_stories.py`) pin each decision; these runs check that the same search,
through the real core and shell, ends with what the story says.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from tests.support.dynamic_script import TERMS
from tests.vibesys.evolve_world import EvolveWorld

from vibesys.orchestration.evolve.search.api import OPERATIONS, JudgePrompt, RenderRoleArtifacts
from vs_core.api import (
    AgentMeasurementRequested,
    CoreState,
    DispatchTurn,
    ExecuteRegisteredOperation,
    Finish,
    MeasurementPlan,
    MeasurementStage,
    ObservationStatus,
    Request,
    RevisionRef,
    Settle,
    SnapshotAndRetain,
    StartAttempt,
    Wait,
    Withdraw,
    Within,
)
from vs_core.testing.drive import Answer, Succeeded
from vs_dst.api import Admission, SimulatedRun, simulate

if TYPE_CHECKING:
    from vs_sim.api import SleepingClock


def adopted(run: SimulatedRun) -> str | None:
    """The commit the run adopted; None when no candidate was."""
    assert run.finished
    assert not run.liveness_violations
    final = run.decisions[-1]
    assert isinstance(final, Finish)
    chosen = final.result.selection
    return None if chosen is None else chosen.revision.git_commit


def starts(run: SimulatedRun) -> int:
    waits = (item.request for item in run.decisions if isinstance(item, Wait))
    return sum(isinstance(item, StartAttempt) for item in waits)


def test_a_run_adopts_its_best_individual() -> None:
    world = EvolveWorld(max_generations=1, children_per_generation=2, throughputs=(100.0, 150.0))
    run = simulate(world)

    commit = adopted(run)
    assert commit is not None
    assert starts(run) == 3  # one cold start and one generation of two children
    final = run.decisions[-1]
    assert isinstance(final, Finish)
    assert final.result.outcome == "success"
    best = max(world.headline(item) or 0.0 for item in _commits(run))
    assert world.headline(commit) == best


def _commits(run: SimulatedRun) -> list[str]:
    """The revisions the run's workspaces settled with a candidate."""
    waits = (item.request for item in run.decisions if isinstance(item, Wait))
    withdrawn = (item.disposition for item in waits if isinstance(item, Withdraw))
    return [
        item.candidate.revision_id.root
        for item in withdrawn
        if isinstance(item, Settle) and item.candidate is not None
    ]


_EVAL_COMMIT = RevisionRef.of_git_commit("b8c9611" + "0" * 33)
_CHECKPOINT_COMMIT = RevisionRef.of_git_commit("9567670" + "0" * 33)


class _ServingMutatorEval:
    def __init__(self, world: _AgentEvalWorld, admission: Admission, clock: SleepingClock) -> None:
        self._world = world
        self._admission = admission
        self._clock = clock

    async def during(self, request: Request, core: CoreState) -> None:
        del core
        if (
            not self._world.submitted
            and isinstance(request, DispatchTurn)
            and request.turn.session.role_id.root.endswith("mutator")
        ):
            self._world.submitted = True
            plan = MeasurementPlan(
                purpose="local-validation",
                candidate=_EVAL_COMMIT,
                measured_input=self._world.eval_input,
                evaluator_digest="evaluator",
                workload_digest="workload",
                environment_digest="environment",
                recipe=TERMS.recipe,
                stages=tuple(
                    MeasurementStage(
                        stage_id=stage.stage_id, execution_budget=stage.execution_seconds
                    )
                    for stage in TERMS.stages
                ),
                accuracy_stage=TERMS.accuracy_stage,
                accuracy_gated=TERMS.accuracy_gated,
                queue_allowance=TERMS.queue_allowance,
                policy="ordered",
                submitted_at=self._clock.now(),
            )
            self._admission.admit(
                AgentMeasurementRequested(
                    scope=request.scope,
                    plan=plan,
                    within=Within(limit=60.0),
                    call_id="agent-eval-1",
                ),
                now_at=self._clock.now(),
            )

    async def close(self) -> None:
        return None


class _AgentEvalWorld(EvolveWorld):
    """Evolve world where the first mutator submits an agent evaluation on a different commit."""

    def __init__(self, *, eval_input: str, checkpoint_input: str) -> None:
        super().__init__(max_generations=1, children_per_generation=1, throughputs=(1179.04,))
        self.eval_input = eval_input
        self.checkpoint_input = checkpoint_input
        self.submitted = False
        self.snapshots = 0
        self.judge_prompts: list[JudgePrompt] = []

    def serve(self, admission: Admission, clock: SleepingClock) -> _ServingMutatorEval:
        return _ServingMutatorEval(self, admission, clock)

    def __call__(self, request: Request, core: CoreState) -> Answer:
        if isinstance(request, ExecuteRegisteredOperation):
            typed = OPERATIONS.registry().decode(request.operation)
            if isinstance(typed, RenderRoleArtifacts) and isinstance(typed.context, JudgePrompt):
                self.judge_prompts.append(typed.context)
        answer = super().__call__(request, core)
        if isinstance(request, SnapshotAndRetain) and isinstance(answer, Succeeded):
            self.snapshots += 1
            if self.snapshots == 1:
                return replace(
                    answer,
                    revision=_CHECKPOINT_COMMIT,
                    measured_input=self.checkpoint_input,
                )
        return answer


@pytest.mark.parametrize(
    ("eval_input", "checkpoint_input", "expects_cited"),
    [
        pytest.param("same-tree", "same-tree", True, id="same-input"),
        pytest.param("old-tree", "edited-tree", False, id="changed-input"),
    ],
)
def test_judge_cites_mutator_evaluation_across_commits_only_when_measured_input_matches(
    eval_input: str, checkpoint_input: str, *, expects_cited: bool
) -> None:
    """Issue #4036: mutator evaluation on b8c9611 reaches judge on 9567670 iff measured_input matches."""
    world = _AgentEvalWorld(eval_input=eval_input, checkpoint_input=checkpoint_input)
    run = simulate(world)

    assert adopted(run) is not None
    judge_prompt = world.judge_prompts[0]
    assert judge_prompt.candidate == _CHECKPOINT_COMMIT
    if not expects_cited:
        assert judge_prompt.cited_evidence == ()
        return
    assert len(judge_prompt.cited_evidence) == len(TERMS.stages)
    assert all(
        ref.candidate == _EVAL_COMMIT
        and ref.purpose == "local-validation"
        and ref.status is ObservationStatus.SUCCEEDED
        for ref in judge_prompt.cited_evidence
    )
