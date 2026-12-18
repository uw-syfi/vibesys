"""Every agent container of a Docker run can reach the run's evaluation socket.

Regression for #1593: the socket sat at a host path no container mounted, so the
evaluation tool failed with ``FileNotFoundError`` inside the container for every
provider. The run opens real ``DockerSandbox`` objects over a fake Docker daemon;
the daemon records each container's bind mounts.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from tests.support.real_git import NO_GITHUB, REAL_GIT
from tests.vibesys.orchestration.plugin import EmptyOptions
from tests.vibesys.run.test_core_host_composition import _plugin, _request, _write_project
from tests.vibesys.run.test_docker_candidate_sandboxes import _DaemonBackend

from vibesys.api.request import RunEnvironmentSpec
from vibesys.api.testing import FakeProfilerPreflight
from vibesys.run.evaluation_socket import evaluation_socket_path
from vibesys.run.host import open_product_core_host
from vibesys.run.integration import LocalRunIntegration
from vs_agent.api import AgentCapabilities
from vs_agent.api.testing import FakeAgentClient, FakeAgentInvocationStore, FakeDockerBuildRunner
from vs_runtime.api.core import RunTiming
from vs_runtime.api.testing import FakeStopTimer, idle_environment_system
from vs_sandbox.api.testing import FakeDockerEngine
from vs_sim.api import OsThreads, ThreadBlockingRunner, UnixNetwork
from vs_sim.api.testing import (
    FakePipedProcessLauncher,
    VirtualClock,
    run_virtual,
)


def _containers_that_reach_the_socket(root: Path, candidates: int) -> list[bool]:
    """For the root container and each candidate's, whether the socket path is mounted in it."""
    project_root = root / "project"
    templates = root / "templates"
    templates.mkdir()
    _write_project(project_root)
    engine = FakeDockerEngine(root / "engine", launcher=FakePipedProcessLauncher())

    def backend_factory(
        _name: object,
        *,
        log_dir: Path,
        log: object = None,
        image: str | None = None,
        **_ignored: object,
    ) -> _DaemonBackend:
        # The fake backend ignores clock, events and container_memory_cap: it records no
        # timestamps, has no device to watch, and starts no container a cap applies to.
        made = _DaemonBackend(
            log_dir,
            log=log,  # ty: ignore[invalid-argument-type]
            image=image,
            threads=OsThreads(),
            launcher=FakePipedProcessLauncher(),
        )
        made.engine = engine
        return made

    request = _request(project_root).model_copy(
        update={
            "agent_backend": "cli",
            "run_environment": RunEnvironmentSpec(
                "docker", {"build_runner": FakeDockerBuildRunner(), "docker": engine}
            ),
        }
    )
    clock = VirtualClock(at=0.0)
    integration = LocalRunIntegration(
        clock=clock,
        git=REAL_GIT,
        github=NO_GITHUB,
        threads=OsThreads(),
        system=idle_environment_system(),
    )

    def reaches(run_id: str) -> list[bool]:
        # The run names its directory from the resolved project root and the temporary directory
        # as the process sees it. Where either sits behind a symlink (macOS: /var -> /private/var)
        # the host side of a mount is the resolved path, the container side the path as given.
        socket = evaluation_socket_path(project_root.resolve(), run_id)
        return [
            any(
                container_path == str(socket.parent)
                and host_path.resolve() == socket.parent.resolve()
                for container_path, host_path in container.mounts.items()
            )
            for container in engine.containers()
        ]

    async def exercise() -> list[bool]:
        async with open_product_core_host(
            request,
            integration,
            plugin=_plugin(templates),
            options=EmptyOptions(),
            timing=RunTiming(clock, OsThreads()),
            agent_client_factory=lambda **_: FakeAgentClient(
                capabilities=AgentCapabilities(provider_session_resume=True), threads=OsThreads()
            ),
            backend_factory=backend_factory,
            invocation_store_factory=lambda _state, _key: FakeAgentInvocationStore(),
            stop_timer=FakeStopTimer(threads=OsThreads()),
            blocking=ThreadBlockingRunner(),
            network=UnixNetwork(),
            profiler_preflight=FakeProfilerPreflight(),
        ) as host:
            for _ in range(candidates):
                await host.workspaces.create_candidate()
            (run_id,) = {c.labels["vibesys.run-id"] for c in engine.containers()}
            return reaches(run_id)

    try:
        return run_virtual(clock, exercise())
    finally:
        integration.close()


def test_every_agent_container_mounts_the_evaluation_socket_directory() -> None:
    """The root's container and two candidates' (Budget: a whole host over a fake daemon)."""
    candidates = 2
    previous = os.environ.get("ANTHROPIC_API_KEY")
    os.environ["ANTHROPIC_API_KEY"] = "test-key"
    try:
        with tempfile.TemporaryDirectory() as directory:
            reached = _containers_that_reach_the_socket(Path(directory), candidates)
    finally:
        if previous is None:
            del os.environ["ANTHROPIC_API_KEY"]
        else:
            os.environ["ANTHROPIC_API_KEY"] = previous

    assert len(reached) >= 1 + candidates
    assert all(reached)
