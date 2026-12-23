from __future__ import annotations

import base64
import io
import json
import shlex
import subprocess
import sys
import tarfile
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import pytest
from tests.support import run_test_command

from vibesys.constants import ComputeBackend
from vibesys.inputs import (
    WorkspaceSource,
    load_project_task,
)
from vibesys.orchestration.profilers import ProfilerKind
from vibesys.run.environment import agent_environment_notes, open_run_environment
from vs_agent.api.images import ImagePushError
from vs_agent.api.testing import FakeDockerBuildRunner, fake_profiles
from vs_project.api import Project, RunEnvironmentRecord, RunResourceRequest
from vs_runtime._container_mount_plan import container_mount_plan
from vs_runtime._run_environment import (
    _cli_container_env,
    _cli_provider_env_and_auth_files,
    _ensure_pushed_for_remote_backend,
)
from vs_runtime._skypilot_environment import _SkyPilotRunEnvironmentSession
from vs_runtime.api.infrastructure import (
    SANDBOX_EVALUATOR_GO_MODULES_ROOT,
    EvaluatorPackageRequirement,
    ResolvedEvaluatorPackage,
    RunEnvironment,
    RunEnvironmentPresentation,
    RunEnvironmentRequest,
    RunEnvironmentSession,
    RunEnvironmentSpec,
    RunEnvironmentView,
    SkyPilotEnvironment,
    TrustedEvaluatorRequirements,
    build_run_environment,
    docker_evaluator_tools_root,
    evaluator_go_module_ready_path,
    make_run_environment_spec,
    prepare_trusted_evaluator,
    run_environment_record,
)
from vs_runtime.api.infrastructure import (
    resolve_evaluator_package as _resolve_evaluator_package,
)
from vs_runtime.api.testing import idle_environment_system, unconfined_host_environment
from vs_sandbox.api import (
    CommandResult,
    EnvironmentBindMount,
    HostResource,
    HostResourceAccess,
    ProjectPathPolicy,
    SandboxKind,
    SandboxLifecycle,
)
from vs_sandbox.api.evaluator_tools import (
    EvaluatorToolError,
    EvaluatorToolLifecycleHooks,
    evaluator_tools_install_command,
    prepare_evaluator_tools,
    tool_install_root,
    tool_spec_digest,
)
from vs_sandbox.api.slurm import (
    BrokeredProcesses,
    SlurmGpuAliasError,
    load_slurm_operator_settings,
    read_slurm_capture_plan,
)
from vs_sandbox.api.testing import FakeLifecycleRunner

# test-isolation: the Modal trusted evaluator is a standalone stdlib file mounted into the
# editor; this module path is the only way to run the helper the gate command invokes.
from vs_sandbox.modal_evaluator import ModalHost, ProgramResult, run_evaluator
from vs_sim.api import DISCARD, ProcessOutcome, ProcessSpec, UnixNetwork
from vs_sim.api.testing import FakeProcesses, ManualClock, ProcessScript

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from vs_runtime.api.infrastructure import RunEnvironment
    from vs_sandbox.api import CommandRunner, ContentionMonitor


# A committed two-file overlay, not a submodule: the contract under test is
# how the run environment expands and quotes nested shell argv, not any
# particular candidate repository.
NESTED_SHELL_PROJECT = Path(__file__).parent / "fixtures" / "nested_shell_project"
_EVALUATOR_PACKAGES_ROOT = Path(__file__).parents[3] / "resources" / "evaluators"


def resolve_evaluator_package(
    requirement: EvaluatorPackageRequirement,
) -> ResolvedEvaluatorPackage:
    """Resolve a bundled package through the lower package API for these integration tests."""
    return _resolve_evaluator_package(_EVALUATOR_PACKAGES_ROOT, requirement)


def _slurm_spec(config_path: Path) -> RunEnvironmentSpec:
    """Select the Slurm environment with an in-memory agent image build."""
    return RunEnvironmentSpec(
        "slurm", {"config_path": str(config_path), "build_runner": FakeDockerBuildRunner()}
    )


def _open(environment: RunEnvironment, request: RunEnvironmentRequest) -> RunEnvironmentSession:
    return open_run_environment(environment, request)


def _as_mount_tuples(resources: Sequence[HostResource]) -> list[tuple[str, str, bool]]:
    """Invert resource lowering for assertions written against the old shape.

    Lets tests keep comparing against plain ``(host, container, readonly)``
    tuples after ``container_mount_plan`` moved from raw bind mounts to a
    ``HostResource`` list.
    """
    return [
        (
            str(resource.path),
            resource.agent_path if resource.agent_path is not None else str(resource.path),
            resource.access is HostResourceAccess.READ_ONLY,
        )
        for resource in resources
    ]


def _add_linked_worktree(repository: Path, worktree: Path) -> None:
    """Create *repository* with one commit and *worktree* as its linked worktree."""
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    repository.mkdir()
    for args in (
        ("init", "-q"),
        ("commit", "-q", "--allow-empty", "-m", "base"),
        ("worktree", "add", "-q", "--detach", str(worktree)),
    ):
        run_test_command(["git", *identity, *args], cwd=repository, check=True, capture_output=True)


def _assert_worktree_git_is_read_only_at_its_host_path(
    root: Path, backends: dict[str, FakeBackend]
) -> None:
    """Check each environment's linked worktree ``<root>/<name>/workspace`` has readable Git.

    Its own gitdir and the shared objects and refs are mounted read-only at their
    host path, which the worktree's ``.git`` file names, and hooks are withheld.
    """
    for name, backend in backends.items():
        repository = root / name / "project" / ".git"
        by_path = {resource.path: resource for resource in backend.calls[0][1]["resources"]}
        for readable in (
            repository / "worktrees" / "workspace",
            repository / "objects",
            repository / "refs",
        ):
            assert by_path[readable].access is HostResourceAccess.READ_ONLY, (name, readable)
            assert by_path[readable].agent_path is None, (name, readable)
        assert repository / "hooks" not in by_path, name


def _fake_agent_path(
    host_workspace: str, resources: Sequence[HostResource]
) -> Callable[[Path | str], str]:
    """Build a lookup mirroring ``DockerSandbox.agent_path`` from the same inputs.

    Longest host-prefix wins, exactly like the real sandbox, so a test can
    assert on ``AgentPaths`` without starting a real container.
    """
    entries = [
        (str(Path(host_workspace)), "/workspace"),
        *(
            (str(resource.path), resource.agent_path or str(resource.path))
            for resource in resources
        ),
    ]
    entries.sort(key=lambda pair: len(pair[0]), reverse=True)

    def lookup(host_path: Path | str) -> str:
        normalized = str(Path(host_path))
        for host_prefix, container_prefix in entries:
            if normalized == host_prefix:
                return container_prefix
            if normalized.startswith(host_prefix + "/"):
                return container_prefix + normalized[len(host_prefix) :]
        return normalized

    return lookup


class FakeBackend:
    """Structural stand-in for ``ComputeBackendImpl`` that records sandbox calls."""

    image = "fake-image"
    name: ComputeBackend = ComputeBackend.CPU
    profiler_kind: ProfilerKind = ProfilerKind.LINUX_CPU

    def __init__(self) -> None:
        self.sandbox = MagicMock()
        self.evaluator_builder = FakeLifecycleRunner()
        self.calls: list[tuple[SandboxKind, dict[str, Any]]] = []
        self.evaluator_builder_calls: list[tuple[SandboxKind, dict[str, Any]]] = []

    def make_sandbox(self, kind: SandboxKind, **kwargs: object) -> CommandRunner:
        host_workspace = kwargs.get("host_workspace", "")
        if (
            kind is SandboxKind.DOCKER
            and isinstance(host_workspace, str)
            and Path(host_workspace).name == "evaluator-go-module-builder-workspace"
        ):
            self.evaluator_builder_calls.append((kind, kwargs))
            return self.evaluator_builder
        self.calls.append((kind, kwargs))
        if kind is SandboxKind.DOCKER:
            # A real DockerSandbox derives agent_path from (host_workspace,
            # resources); give the mock the same behavior so AgentPaths
            # assertions exercise the real lookup instead of a bare Mock.
            resources = kwargs.get("resources", ())
            if not isinstance(host_workspace, str) or not isinstance(resources, (list, tuple)):
                raise TypeError
            if any(not isinstance(resource, HostResource) for resource in resources):
                raise TypeError
            self.sandbox.agent_path.side_effect = _fake_agent_path(
                host_workspace, cast("Sequence[HostResource]", resources)
            )
        return self.sandbox

    def ensure_accelerator_available(self) -> None:
        return

    def make_monitor(self, log_dir: Path) -> ContentionMonitor | None:
        del log_dir
        return None

    def reselect_device(self) -> None:
        return


def _request(tmp_path: Path, backend: FakeBackend, **overrides: object) -> RunEnvironmentRequest:
    workspace_value = overrides.pop("workspace", tmp_path / "workspace")
    if not isinstance(workspace_value, Path):
        raise TypeError
    workspace = workspace_value
    workspace.mkdir(exist_ok=True)
    log_dir = tmp_path / "logs"
    values: dict[str, Any] = {
        "log_dir": log_dir,
        "workspace": workspace,
        "ref_dir": None,
        "backend": backend,
        "agent_backend": "stub",
        "cli_provider": None,
        "run_id": "run-123",
        "framework_root": tmp_path / "framework",
        "clock": ManualClock(),
        "system": idle_environment_system(),
    }
    package_root = overrides.pop("evaluator_package_root", None)
    tools_root = overrides.pop("evaluator_tools_root", None)
    if "evaluator_requirements" not in overrides:
        if package_root is None:
            values["evaluator_requirements"] = TrustedEvaluatorRequirements(
                tools_root=cast("Path | None", tools_root)
            )
        else:
            prepared = prepare_trusted_evaluator(
                cast("Path", package_root),
                cast("Path | None", tools_root) or tmp_path / "operator-tools",
            )
            module = prepared.requirements.go_module
            if module is not None:
                module.cache_root.mkdir(parents=True)
                evaluator_go_module_ready_path(module, module.cache_root).mkdir()
            values["evaluator_requirements"] = prepared.requirements
    values.update(overrides)
    log_dir.mkdir(exist_ok=True)
    return RunEnvironmentRequest(**values)


#: The profiles these tests drive container setup with. agentshim registers
#: `claude` only in the release VibeSys builds against, so `codex` is supplied
#: here rather than depending on when the library ships it.
_CLI_PROFILES = {
    "claude": fake_profiles.profile(
        "claude",
        state_dirs=(".claude", ".claude.json", ".config/claude"),
        auth_files=(".claude/.credentials.json", ".claude.json"),
        credential_files=(".claude/.credentials.json",),
        auth_env_vars=(
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_BASE_URL",
            "ANTHROPIC_CUSTOM_HEADERS",
        ),
        container_install=("install-claude",),
    ),
    "codex": fake_profiles.profile(
        "codex",
        state_dirs=(".codex", ".config/codex"),
        auth_files=(".codex/auth.json",),
        credential_files=(".codex/auth.json",),
        auth_env_vars=("OPENAI_API_KEY", "OPENAI_BASE_URL"),
        container_install=("install-codex",),
    ),
}


_FAKE_AGENT_IMAGE = "sha256:" + "a" * 64


@pytest.fixture(autouse=True)
def fake_agent_image(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Stub the real Docker build behind ``agent_image`` for every Docker-path test.

    ``DockerEnvironment.open()`` always resolves an agent image before
    starting the container now; letting it shell out to a real ``docker
    build`` would make these unit tests into (slow, Docker-dependent)
    integration tests. Returns the recorded calls so a test can assert on the
    base image and toolchains it was asked to build.
    """
    calls: list[dict[str, Any]] = []

    def fake_agent_image(
        base_image: str,
        *,
        features: Sequence[Any] = (),
        **_kwargs: object,
    ) -> str:
        pip = [f for f in features if f.feature_id == "vibesys-pip-extras"]
        calls.append(
            {
                "base_image": base_image,
                "toolchains": frozenset(
                    f.feature_id.removeprefix("vibesys-") for f in features if f not in pip
                ),
                "pip_extras": frozenset(r for f in pip for r in f.options["requirements"].split()),
            }
        )
        return _FAKE_AGENT_IMAGE

    monkeypatch.setattr("vs_agent.api.images.agent_image", fake_agent_image)
    return calls


_PUSHED_DIGEST = "ghcr.io/uw-syfi/vibesys-agent@sha256:" + "b" * 64


@pytest.fixture(autouse=True)
def fake_ensure_pushed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stub the registry push behind ``ensure_pushed`` for Modal/SkyPilot tests.

    A real push hits the network and a logged-in Docker daemon; letting it
    run would make these unit tests flaky integration tests. Returns the
    image IDs it was asked to push, and always reports the same
    ``repository@sha256:...``-shaped reference, so a test can assert a
    Modal or SkyPilot sandbox is started from *that* digest.
    """
    calls: list[str] = []

    def fake_ensure_pushed(image_id: str, **_kwargs: object) -> str:
        calls.append(image_id)
        return _PUSHED_DIGEST

    monkeypatch.setattr("vs_agent.api.images.ensure_pushed", fake_ensure_pushed)
    return calls


@pytest.fixture(autouse=True)
def _synthetic_cli_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin a deterministic host auth source for container CLI setup.

    ``_cli_container_env`` fails loud when a provider has neither a staged
    host file nor an auth environment variable, so these tests must not depend
    on whichever CLI the developer running them happens to be logged into.
    """
    fake_profiles.install(monkeypatch, _CLI_PROFILES)
    for profile in _CLI_PROFILES.values():
        for name in profile.auth_env_vars:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-openai-key")


def test_cli_compatibility_flags_keep_options_scoped_to_selected_environment() -> None:
    assert make_run_environment_spec().name == "docker"
    assert make_run_environment_spec().options == {"image": None}
    assert make_run_environment_spec(docker_image="editor").options == {"image": "editor"}

    remote = make_run_environment_spec(
        use_modal=True,
        docker_image="editor",
        modal_gpu="accelerator",
        modal_model_volume="weights",
        modal_app="candidate",
    )
    assert remote.name == "modal"
    assert remote.options == {
        "image": "editor",
        "gpu": "accelerator",
        "model_volume": "weights",
        "app": "candidate",
    }

    configured = make_run_environment_spec(
        use_modal=True,
        modal_entrypoint="examples/deployment/service.py",
        modal_container_wait_seconds=7200,
    )
    assert configured.options["entrypoint"] == "examples/deployment/service.py"
    assert configured.options["container_wait_seconds"] == 7200

    resources = RunResourceRequest(nodes=1, accelerators_per_node=4, accelerator_backend="rocm")
    skypilot = make_run_environment_spec(
        use_skypilot=True,
        cluster_profile="remote-gpu",
        cluster_profiles_file=Path("/operator/clusters.toml"),
        skypilot_executable="sky-custom",
        resources=resources,
    )
    assert skypilot.name == "skypilot"
    assert skypilot.options["profile"] == "remote-gpu"
    assert skypilot.options["profiles_file"] == Path("/operator/clusters.toml")
    assert skypilot.options["executable"] == "sky-custom"


def test_skypilot_selection_requires_profile_and_resources() -> None:
    resources = RunResourceRequest(accelerators_per_node=1, accelerator_backend="rocm")
    with pytest.raises(ValueError, match="cluster-profile"):
        make_run_environment_spec(use_skypilot=True, resources=resources)
    with pytest.raises(ValueError, match=r"\[resources\]"):
        make_run_environment_spec(use_skypilot=True, cluster_profile="gpu")
    with pytest.raises(ValueError, match="mutually exclusive"):
        make_run_environment_spec(
            use_modal=True,
            use_skypilot=True,
            cluster_profile="gpu",
            resources=resources,
        )


def test_run_environment_record_captures_operator_selected_options() -> None:
    assert run_environment_record(make_run_environment_spec()) == RunEnvironmentRecord(
        name="docker"
    )
    assert run_environment_record(
        make_run_environment_spec(docker_image="editor")
    ) == RunEnvironmentRecord(name="docker", image="editor")
    assert run_environment_record(
        make_run_environment_spec(
            use_modal=True,
            modal_gpu="accelerator",
            modal_model_volume="weights",
            modal_app="candidate",
            # Declared by the input bundle, so it is re-derived rather than recorded.
            modal_entrypoint="examples/deployment/service.py",
            # Launch policy for the capacity at hand, given again on resume.
            modal_container_wait_seconds=7200,
        )
    ) == RunEnvironmentRecord(
        name="modal",
        gpu="accelerator",
        model_volume="weights",
        app="candidate",
    )

    resources = RunResourceRequest(
        nodes=1,
        accelerators_per_node=4,
        accelerator_backend="rocm",
        cpus_per_node=192,
    )
    assert run_environment_record(RunEnvironmentSpec(resources=resources)) == RunEnvironmentRecord(
        name="docker", resources=resources
    )
    assert run_environment_record(
        RunEnvironmentSpec("slurm", {"config_path": "/operator/slurm.toml"})
    ) == RunEnvironmentRecord(name="slurm", config_path="/operator/slurm.toml")


def test_slurm_environment_edits_in_docker_and_routes_trusted_tools_through_the_host(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "slurm.toml"
    config_path.write_text(
        """[slurm]
name = "test-cluster"
remote_workspace_root = "/remote/vibesys"
job_timeout_seconds = 900

[slurm.transport]
kind = "ssh"
host = "test-cluster"

[vibesys]
remote_python = "/remote/venv/bin/python"
""",
        encoding="utf-8",
    )
    profiler = tmp_path / "rocprof_profiler"
    profiler.mkdir()
    environment = build_run_environment(_slurm_spec(config_path))

    backend = FakeBackend()
    session = _open(
        environment,
        _request(
            tmp_path,
            backend,
            accuracy_command="uv run python accuracy_checker/checker.py",
            benchmark_command="uv run python benchmark/benchmark.py",
            profiler_support_path=str(profiler),
            profiler_support_name="rocprof_profiler",
        ),
    )

    assert session.view.env_kind == "slurm"
    assert session.view.supports_parallel_candidate_evaluation is True
    assert session.view.profile_execution == "remote"
    # The agent runs in a GPU-less Docker container with the workspace at its host path.
    (kind, options), *_ = backend.calls
    assert kind is SandboxKind.DOCKER
    assert options["same_path_workspace"] is True
    assert options["attach_accelerator"] is False
    # Trusted evaluation runs on the cluster through the evaluation tool: the agent is handed
    # no accuracy or benchmark command to run in its container.
    assert session.view.paths.accuracy_command is None
    assert session.view.paths.benchmark_command is None
    profiler_env = dict(session.view.profiler_mcp_env)
    # The profiler reads the run's own rendering of the settings it validated.
    assert load_slurm_operator_settings(
        Path(profiler_env["VIBESYS_SLURM_CONFIG"])
    ) == load_slurm_operator_settings(config_path)
    assert profiler_env["VIBESYS_SLURM_EVALUATOR_PLAN"] == str(
        tmp_path / "logs/slurm-capture-plan.json"
    )
    assert Path(profiler_env["VIBESYS_SLURM_BROKER_SOCKET"]).is_socket()
    assert profiler_env["VIBESYS_SLURM_BROKER_TOKEN"]
    # The import roots are the container launcher's, not the environment's.
    assert "PYTHONPATH" not in profiler_env
    assert session.view.cluster_evaluation is not None
    evaluation = session.view.cluster_evaluation.plan
    capture = read_slurm_capture_plan(tmp_path / "logs/slurm-capture-plan.json")
    cluster_state_root = tmp_path / "logs/slurm-cluster"
    assert evaluation.cluster_state_root == cluster_state_root
    assert cluster_state_root.is_dir()
    assert (
        HostResource(
            cluster_state_root,
            HostResourceAccess.READ_WRITE,
            "Slurm cluster operation state and transfers",
        )
        in session.view.profiler_mcp_resources
    )
    assert evaluation.accuracy_command == (
        "/remote/venv/bin/python",
        "accuracy_checker/checker.py",
    )
    assert capture.profile_command is None
    assert capture.support_paths["rocprof_profiler"] == profiler
    # Without a configured service there is nothing to capture under load.
    assert evaluation.profile_command is None
    session.close()


def test_a_slurm_agent_on_a_linked_worktree_is_told_its_git_is_read_only(tmp_path: Path) -> None:
    config_path = tmp_path / "slurm.toml"
    config_path.write_text(
        """[slurm]
name = "test-cluster"
remote_workspace_root = "/remote/vibesys"
job_timeout_seconds = 900

[slurm.transport]
kind = "ssh"
host = "test-cluster"

[vibesys]
remote_python = "/remote/venv/bin/python"
""",
        encoding="utf-8",
    )
    _add_linked_worktree(tmp_path / "project", tmp_path / "workspace")

    session = _open(
        build_run_environment(_slurm_spec(config_path)), _request(tmp_path, FakeBackend())
    )
    session.close()

    assert session.view.agent_git_writable is False


def test_a_slurm_service_with_a_staged_profiler_plans_a_trusted_capture(tmp_path: Path) -> None:
    config_path = tmp_path / "slurm.toml"
    config_path.write_text(
        """[slurm]
name = "test-cluster"
remote_workspace_root = "/remote/vibesys"
job_timeout_seconds = 900

[slurm.transport]
kind = "ssh"
host = "test-cluster"

[vibesys]
remote_python = "/remote/venv/bin/python"

[vibesys.service]
command = ["python", "-m", "engine.server", "--port", "VIBESYS_DYNAMIC_PORT"]
readiness_url = "http://127.0.0.1:VIBESYS_DYNAMIC_PORT/health"
startup_timeout_seconds = 600
""",
        encoding="utf-8",
    )
    profiler = tmp_path / "rocprof_profiler"
    profiler.mkdir()
    environment = build_run_environment(_slurm_spec(config_path))

    session = _open(
        environment,
        _request(
            tmp_path,
            FakeBackend(),
            accuracy_command="uv run python accuracy_checker/checker.py",
            benchmark_command="uv run python benchmark/benchmark.py",
            profile_command="uv run python benchmark/profile.py --base-url http://127.0.0.1:VIBESYS_DYNAMIC_PORT/v1",
            profile_timeout_seconds=120,
            profiler_support_path=str(profiler),
            profiler_support_name="rocprof_profiler",
        ),
    )

    assert session.view.cluster_evaluation is not None
    evaluation = session.view.cluster_evaluation.plan
    assert evaluation.profile_command is not None
    assert evaluation.profile_command[:2] == (
        "/remote/venv/bin/python",
        "rocprof_profiler/remote_capture.py",
    )
    request = json.loads(evaluation.profile_command[3])
    assert request["kind"] == "timeline"
    assert "benchmark/profile.py" in request["lifecycle"]["load_command"]
    assert "benchmark/benchmark.py" not in request["lifecycle"]["load_command"]
    assert "${PORT}" in request["lifecycle"]["load_command"]
    assert request["lifecycle"]["timeout_s"] == 801.0
    session.close()


def test_slurm_profiler_broker_stages_candidate_workspaces_of_the_run(tmp_path: Path) -> None:
    """The run-wide profiler broker must stage a candidate worktree, not only the root.

    The profiler tool is bound once per run, so its server runs in whichever
    candidate worktree hosts the agent and rsyncs that worktree through the
    root broker.
    """
    config_path = tmp_path / "slurm.toml"
    config_path.write_text(
        """[slurm]
name = "test-cluster"
remote_workspace_root = "/remote/vibesys"

[slurm.transport]
kind = "ssh"
host = "test-cluster"
ssh_command = ["/usr/bin/true"]
rsync_command = ["/bin/true"]
""",
        encoding="utf-8",
    )
    worktrees = tmp_path / "worktrees"
    candidate = worktrees / "m-member" / "workspace"
    candidate.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    session = _open(
        build_run_environment(_slurm_spec(config_path)),
        _request(
            tmp_path,
            FakeBackend(),
            run_owned_roots=(worktrees,),
            system=idle_environment_system(
                FakeProcesses(lambda _spec: ProcessScript(), pass_time=ManualClock().advance)
            ),
        ),
    )
    profiler_env = dict(session.view.profiler_mcp_env)
    socket = Path(profiler_env["VIBESYS_SLURM_BROKER_SOCKET"])
    token = profiler_env["VIBESYS_SLURM_BROKER_TOKEN"]

    def upload(local: Path) -> int:
        argv = (
            "/bin/true",
            "-a",
            "-e",
            # The configured ssh_command with every prompt off (SlurmSshTransport.ssh_argv).
            "/usr/bin/true -o BatchMode=yes",
            "--",
            f"{local}/",
            "test-cluster:/remote/vibesys/test-cluster/job/",
        )
        processes = BrokeredProcesses(socket, token, network=UnixNetwork())
        run = processes.run(ProcessSpec(argv), timeout=5, output=DISCARD)
        assert isinstance(run, ProcessOutcome)
        return run.returncode

    try:
        assert upload(candidate) == 0
        assert upload(tmp_path / "workspace") == 0
        with pytest.raises(PermissionError, match="run-owned roots"):
            upload(outside)
    finally:
        session.close()


def test_slurm_prompt_notes_state_the_service_command_and_read_only_inputs(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "slurm.toml"
    config_path.write_text(
        """[slurm]
name = "test-cluster"
remote_workspace_root = "/remote/vibesys"

[slurm.transport]
kind = "ssh"
host = "test-cluster"

[vibesys]
remote_python = "/remote/venv/bin/python"

[vibesys.service]
command = ["python", "-m", "engine.server", "--model", "m p", "--port", "VIBESYS_DYNAMIC_PORT"]
readiness_url = "http://127.0.0.1:VIBESYS_DYNAMIC_PORT/v1/models"
startup_timeout_seconds = 600
""",
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    (workspace / "reference").mkdir(parents=True)
    (workspace / "benchmark").mkdir()
    environment = build_run_environment(_slurm_spec(config_path))

    session = _open(
        environment,
        _request(
            tmp_path,
            FakeBackend(),
            project_path_policy=ProjectPathPolicy(read_only_paths=("reference", "benchmark")),
        ),
    )
    notes = session.view.prompt_notes
    session.close()

    assert (
        "`/remote/venv/bin/python -m engine.server --model 'm p' --port VIBESYS_DYNAMIC_PORT`"
        in notes
    )
    assert "read-only" in notes
    assert "`reference`" in notes
    assert "`benchmark`" in notes


def test_the_slurm_gpu_alias_rejects_task_gpus_above_the_operator_limit(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "slurm-gpu.toml"
    config_path.write_text(
        '[slurm_gpu]\npartitions = ["main"]\nmax_gpus = 4\nmax_time_minutes = 60\n',
        encoding="utf-8",
    )
    spec = RunEnvironmentSpec(
        "slurm-gpu",
        {"config_path": str(config_path)},
        RunResourceRequest(accelerators_per_node=8, accelerator_backend="cuda"),
    )

    with pytest.raises(SlurmGpuAliasError, match=r"slurm_gpu\.max_gpus.*limit is 4"):
        build_run_environment(spec)


def test_the_retired_local_environment_can_be_neither_built_nor_recorded() -> None:
    with pytest.raises(ValueError, match="agents always run in Docker"):
        build_run_environment(RunEnvironmentSpec("local"))
    with pytest.raises(ValueError, match="unknown run environment"):
        run_environment_record(RunEnvironmentSpec("local"))


def test_run_environment_record_rejects_an_unknown_environment() -> None:
    with pytest.raises(ValueError, match="unknown run environment"):
        run_environment_record(RunEnvironmentSpec("kubernetes"))


def _modal_runtime_document(tmp_path: Path) -> str:
    return (tmp_path / "logs" / "runtime-environment.md").read_text()


def test_local_environment_opens_local_sandbox_with_host_paths(tmp_path: Path) -> None:
    backend = FakeBackend()
    env = unconfined_host_environment()

    session = _open(
        env,
        _request(
            tmp_path,
            backend,
            accuracy_command="uv run python accuracy_checker/checker.py",
            benchmark_command="uv run python benchmark/benchmark.py",
        ),
    )

    assert backend.calls[0][0] is SandboxKind.LOCAL
    assert session.sandbox is backend.sandbox
    assert session.view.paths.accuracy_command == "uv run python accuracy_checker/checker.py"
    assert session.view.paths.benchmark_command == "uv run python benchmark/benchmark.py"
    assert session.view.isolated is False
    backend.sandbox.start.assert_not_called()


def test_local_environment_materializes_effective_objective_outside_workspace(
    tmp_path: Path,
) -> None:
    backend = FakeBackend()
    env = unconfined_host_environment()
    effective = "Optimize the service.\n\n## Operator constraints\n\n- BF16 only\n"

    session = _open(env, _request(tmp_path, backend, objective=effective))

    objective_path = Path(session.view.paths.objective)
    assert objective_path == tmp_path / "logs" / "effective-objective.md"
    assert objective_path.read_text() == effective
    assert not objective_path.is_relative_to(tmp_path / "workspace")


def test_host_agent_reads_a_committed_objective_through_a_copy_outside_the_project(
    tmp_path: Path,
) -> None:
    """The committed objective sits in the hidden run record, so a host agent gets a copy."""
    backend = FakeBackend()
    env = unconfined_host_environment()
    effective = "Optimize the service.\n"
    workspace = tmp_path / "workspace"
    committed = workspace / ".vibesys/state/runs/run-123/runtime/effective-objective.md"
    committed.parent.mkdir(parents=True)
    committed.write_text(effective)

    session = _open(
        env,
        _request(
            tmp_path,
            backend,
            objective=effective,
            objective_document=committed,
            workspace=workspace,
        ),
    )

    objective_path = Path(session.view.paths.objective)
    assert objective_path == tmp_path / "logs" / "effective-objective.md"
    assert objective_path.read_text() == effective
    assert not objective_path.is_relative_to(workspace)
    assert session.view.agent_host_resources == (
        HostResource(objective_path, HostResourceAccess.READ_ONLY),
    )


def test_docker_environment_opens_one_started_sandbox_with_agent_paths(
    tmp_path: Path,
    fake_agent_image: list[dict[str, Any]],
) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("docker"))

    session = _open(
        env,
        _request(
            tmp_path,
            backend,
            accuracy_command="uv run python accuracy_checker/checker.py",
            benchmark_command="uv run python benchmark/benchmark.py",
        ),
    )

    assert backend.calls[0][0] is SandboxKind.DOCKER
    assert session.view.isolated is True
    assert session.view.cli_sandboxed is True
    # Regression for #1549: each candidate gets its own container.
    assert session.view.supports_parallel_candidate_evaluation is True
    assert session.view.profile_execution == "local"
    assert session.view.paths.accuracy_command == "uv run python accuracy_checker/checker.py"
    assert session.view.paths.benchmark_command == "uv run python benchmark/benchmark.py"
    assert backend.calls[0][1]["extra_env"]["UV_CACHE_DIR"] == "/home/agent/.cache/uv"
    assert backend.calls[0][1]["lifecycle_hooks"] == []
    # The container always starts from a resolved agent image, built from the
    # backend's own base image, even when the run needs no evaluator tools.
    assert backend.calls[0][1]["container_image"] == "sha256:" + "a" * 64
    assert fake_agent_image[-1]["base_image"] == backend.image
    assert fake_agent_image[-1]["toolchains"] == frozenset()
    backend.sandbox.start.assert_called_once()

    session.close()
    backend.sandbox.stop.assert_called_once()


_READ_ONLY_GIT_NOTE = (
    "`.git` is read-only; submit_evaluation snapshots your working tree, including new files; "
    "do not commit"
)


def test_a_docker_agent_on_a_linked_worktree_is_told_its_git_is_read_only_and_not_to_commit(
    tmp_path: Path, fake_agent_image: list[dict[str, Any]]
) -> None:
    del fake_agent_image
    _add_linked_worktree(tmp_path / "project", tmp_path / "workspace")

    session = _open(
        build_run_environment(RunEnvironmentSpec("docker")), _request(tmp_path, FakeBackend())
    )
    session.close()

    assert session.view.agent_git_writable is False
    assert _READ_ONLY_GIT_NOTE in agent_environment_notes(session.view)


class _RootLayout(StrEnum):
    """How the run's root workspace keeps its Git metadata."""

    MAIN_CHECKOUT = "main_checkout"
    LINKED_WORKTREE = "linked_worktree"


def _root_workspace(tmp_path: Path, layout: _RootLayout) -> Path:
    workspace = tmp_path / "workspace"
    if layout is _RootLayout.LINKED_WORKTREE:
        _add_linked_worktree(tmp_path / "project", workspace)
    else:
        workspace.mkdir()
        run_test_command(["git", "init", "-q"], cwd=workspace, check=True, capture_output=True)
    return workspace


def _git_metadata_read_only(resources: Sequence[HostResource], repository: Path) -> bool:
    """Whether a mount set binds *repository*'s Git metadata, and only read-only."""
    git_dirs = [r for r in resources if r.path.is_relative_to(repository.resolve() / ".git")]
    return bool(git_dirs) and all(r.access is HostResourceAccess.READ_ONLY for r in git_dirs)


@pytest.mark.parametrize("layout", list(_RootLayout))
def test_a_docker_run_tells_agents_git_is_read_only_whatever_its_root_checkout(
    tmp_path: Path, fake_agent_image: list[dict[str, Any]], layout: _RootLayout
) -> None:
    """Regression (review P2-3): the prompt-visible fact is the candidates', not the root's.

    A Docker run writes every candidate in a linked worktree of its own, and that
    worktree's Git metadata is mounted read-only, so no implementer can commit even when
    the root the run started from is a writable main checkout.
    """
    del fake_agent_image
    root = _root_workspace(tmp_path, layout)
    environment = build_run_environment(RunEnvironmentSpec("docker"))
    session = _open(environment, _request(tmp_path, FakeBackend(), workspace=root))
    session.close()
    candidate = tmp_path / "candidate"
    _add_linked_worktree(tmp_path / "candidate-repo", candidate)
    candidate_mounts = container_mount_plan(
        _request(tmp_path, FakeBackend(), workspace=candidate)
    ).resources

    assert session.view.supports_parallel_candidate_evaluation is True
    assert _git_metadata_read_only(candidate_mounts, tmp_path / "candidate-repo") is True
    assert session.view.agent_git_writable is False
    assert _READ_ONLY_GIT_NOTE in agent_environment_notes(session.view)


@pytest.mark.parametrize("layout", list(_RootLayout))
def test_a_container_mount_plan_reports_git_writable_exactly_when_it_mounts_git_writable(
    tmp_path: Path, layout: _RootLayout
) -> None:
    """The fact comes from the plan that mounts the metadata, so the two cannot disagree."""
    workspace = _root_workspace(tmp_path, layout)
    repository = tmp_path / "project" if layout is _RootLayout.LINKED_WORKTREE else workspace

    plan = container_mount_plan(_request(tmp_path, FakeBackend(), workspace=workspace))

    # A main checkout's `.git` is inside the workspace, under its read-write mapping.
    read_only = _git_metadata_read_only(plan.resources, repository)
    assert read_only is (layout is _RootLayout.LINKED_WORKTREE)
    assert plan.agent_git_writable is not read_only


def test_a_docker_run_links_cache_layout_weights_outside_the_workspace_as_root(
    tmp_path: Path, fake_agent_image: list[dict[str, Any]]
) -> None:
    """A Hugging Face cache snapshot needs ``/model`` linked, which only root may create.

    A link inside the workspace is on the host's bind mount, so the agent user makes it.
    """
    del fake_agent_image
    repository = tmp_path / "hub" / "models--org--name"
    snapshot = repository / "snapshots" / "rev"
    snapshot.mkdir(parents=True)
    (repository / "blobs").mkdir()
    (repository / "blobs" / "digest").write_text("weights", encoding="utf-8")
    (snapshot / "model.bin").symlink_to("../../blobs/digest")
    reference = tmp_path / "workspace" / "reference"
    reference.mkdir(parents=True)
    (reference / "weights").symlink_to(snapshot)
    backend = FakeBackend()
    backend.sandbox.execute.return_value = CommandResult(exit_code=0, output="")
    backend.sandbox.execute_as_root.return_value = CommandResult(exit_code=0, output="")
    request = _request(
        tmp_path,
        backend,
        ref_dir=reference,
        environment_bind_mounts=(EnvironmentBindMount(snapshot, "/model", read_only=True),),
    )

    _open(build_run_environment(RunEnvironmentSpec("docker")), request)
    SandboxLifecycle(backend.calls[0][1]["lifecycle_hooks"]).before_ready(backend.sandbox)

    assert [call.args[0] for call in backend.sandbox.execute_as_root.call_args_list] == [
        "ln -sfnT /workspace/_mounts/model/snapshots/rev /model"
    ]
    assert [call.args[0] for call in backend.sandbox.execute.call_args_list] == [
        "ln -sfn /workspace/_mounts/weights/snapshots/rev /workspace/reference/weights"
    ]


@pytest.mark.parametrize("layout", list(_RootLayout))
def test_a_host_run_reports_the_git_writability_of_the_root_it_writes_in(
    tmp_path: Path, layout: _RootLayout
) -> None:
    """A host run writes in its root; a linked root's metadata is bound read-only there too."""
    root = _root_workspace(tmp_path, layout)
    session = _open(
        unconfined_host_environment(), _request(tmp_path, FakeBackend(), workspace=root)
    )

    assert session.view.supports_parallel_candidate_evaluation is False
    writable = layout is _RootLayout.MAIN_CHECKOUT
    assert session.view.agent_git_writable is writable
    assert (_READ_ONLY_GIT_NOTE in agent_environment_notes(session.view)) is not writable


def test_isolated_environment_mounts_and_translates_evaluator_package(
    tmp_path: Path,
    fake_agent_image: list[dict[str, Any]],
) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("docker"))
    package = resolve_evaluator_package(
        EvaluatorPackageRequirement(name="vibesys-evaluator-queue", version="0.1.0")
    )
    command = shlex.join(
        package.command(
            "vibesys-queue",
            "check",
            "--workspace",
            "${PROJECT_ROOT}",
            "--nested-json",
            f'["go","-C","{package.root}"]',
        )
    )

    request = _request(
        tmp_path,
        backend,
        accuracy_command=command,
        benchmark_command=command,
        evaluator_package_root=package.root,
    )
    session = _open(env, request)

    translated = session.view.paths.accuracy_command
    assert translated is not None
    assert str(package.root) not in translated
    assert "${PROJECT_ROOT}" not in translated
    assert "/opt/vibesys-evaluator-package" in translated
    assert "/workspace" in translated
    translated_arguments = shlex.split(translated)
    assert translated_arguments[:3] == [
        "env",
        f"GOMODCACHE={SANDBOX_EVALUATOR_GO_MODULES_ROOT}",
        "GOPROXY=off",
    ]
    assert (
        str(package.root),
        "/opt/vibesys-evaluator-package",
        True,
    ) in _as_mount_tuples(backend.calls[0][1]["resources"])
    module = request.evaluator_requirements.go_module
    assert module is not None
    assert (
        str(module.cache_root),
        str(SANDBOX_EVALUATOR_GO_MODULES_ROOT),
        True,
    ) in _as_mount_tuples(backend.calls[0][1]["resources"])
    # The evaluator package's declared toolchains (go, rust) are baked into
    # the agent image at build time now, not installed per-run.
    assert "extra_init_commands" not in backend.calls[0][1]
    assert fake_agent_image[-1]["toolchains"] == frozenset({"go", "rust"})


def test_local_environment_prepares_and_translates_evaluator_tool(
    tmp_path: Path,
) -> None:
    backend = FakeBackend()
    backend.sandbox.execute.return_value = MagicMock(exit_code=0, output="", truncated=False)
    env = unconfined_host_environment()
    package = resolve_evaluator_package(
        EvaluatorPackageRequirement(
            name="vibesys-evaluator-request-factory",
            version="0.1.0",
        )
    )
    command = shlex.join(
        package.command(
            "request-factory-engine",
            "--trace",
            "trace.jsonl",
            "--model",
            "m",
            "--input-file-format",
            "multimodal-independent-v1",
            "--dry-run",
        )
    )
    tools_root = tmp_path / "operator-tools"

    session = _open(
        env,
        _request(
            tmp_path,
            backend,
            accuracy_command="true",
            benchmark_command=command,
            evaluator_package_root=package.root,
            evaluator_tools_root=tools_root,
        ),
    )

    lifecycle_hooks = backend.calls[0][1]["lifecycle_hooks"]
    assert len(lifecycle_hooks) == 1
    SandboxLifecycle(lifecycle_hooks).before_ready(backend.sandbox)
    backend.sandbox.execute.assert_called_once_with(
        evaluator_tools_install_command(package.metadata.tools, tools_root),
        timeout=660,
        output=DISCARD,
    )
    tool = package.metadata.tools["request-factory"]
    benchmark = shlex.split(session.view.paths.benchmark_command or "")
    engine = tool_install_root(tools_root, "request-factory", tool) / "bin" / "session_runner"
    assert benchmark == [
        str(engine),
        "--trace",
        "trace.jsonl",
        "--model",
        "m",
        "--input-file-format",
        "multimodal-independent-v1",
        "--dry-run",
    ]
    assert "${TOOL:" not in (session.view.paths.benchmark_command or "")


def test_local_environment_installs_tools_with_the_login_shells_path(tmp_path: Path) -> None:
    """A run started by a non-login shell still finds the user's cargo, as a login shell would."""
    backend = FakeBackend()
    backend.sandbox.execute.return_value = CommandResult(exit_code=0, output="", truncated=False)
    package = resolve_evaluator_package(
        EvaluatorPackageRequirement(name="vibesys-evaluator-request-factory", version="0.1.0")
    )
    tools_root = tmp_path / "operator-tools"
    reads: list[str] = []

    def login_environment() -> dict[str, str]:
        reads.append("read")
        return {"PATH": "/login/cargo/bin:/usr/bin", "HOME": "/home/user"}

    request = _request(
        tmp_path,
        backend,
        accuracy_command="true",
        benchmark_command=shlex.join(package.command("request-factory-engine")),
        evaluator_package_root=package.root,
        evaluator_tools_root=tools_root,
        system=replace(idle_environment_system(), login_environment=login_environment),
    )
    assert reads == []

    _open(unconfined_host_environment(), request)

    SandboxLifecycle(backend.calls[0][1]["lifecycle_hooks"]).before_ready(backend.sandbox)
    backend.sandbox.execute.assert_called_once_with(
        evaluator_tools_install_command(
            package.metadata.tools, tools_root, search_path="/login/cargo/bin:/usr/bin"
        ),
        timeout=660,
        output=DISCARD,
    )
    assert reads == ["read"]


def test_local_environment_rejects_evaluator_tools_root_inside_workspace(
    tmp_path: Path,
) -> None:
    backend = FakeBackend()
    env = unconfined_host_environment()
    package = resolve_evaluator_package(
        EvaluatorPackageRequirement(
            name="vibesys-evaluator-request-factory",
            version="0.1.0",
        )
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    with pytest.raises(ValueError, match="must be outside the candidate workspace"):
        _open(
            env,
            _request(
                tmp_path,
                backend,
                workspace=workspace,
                accuracy_command="true",
                benchmark_command="true",
                evaluator_package_root=package.root,
                evaluator_tools_root=workspace / "cache",
            ),
        )

    assert backend.calls == []


def _install_fake_evaluator_tool(
    arguments: Sequence[str],
) -> subprocess.CompletedProcess[str]:
    install_root = Path(arguments[arguments.index("--root") + 1])
    for index, argument in enumerate(arguments):
        if argument != "--bin":
            continue
        binary = install_root / "bin" / arguments[index + 1]
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)
    return subprocess.CompletedProcess(arguments, 0, "", "")


@pytest.mark.parametrize("environment_name", ["docker", "modal"])
def test_isolated_environments_install_and_translate_evaluator_tools(
    tmp_path: Path,
    environment_name: str,
) -> None:
    backend = FakeBackend()
    package = resolve_evaluator_package(
        EvaluatorPackageRequirement(
            name="vibesys-evaluator-request-factory",
            version="0.1.0",
        )
    )
    env = build_run_environment(RunEnvironmentSpec(environment_name))
    command = shlex.join(
        package.command(
            "request-factory-engine",
            "--trace",
            "trace.jsonl",
            "--dry-run",
        )
    )
    request = _request(
        tmp_path,
        backend,
        accuracy_command="true",
        benchmark_command=command,
        evaluator_package_root=package.root,
        evaluator_tools_root=tmp_path / "operator-tools",
    )
    if environment_name == "docker":
        tool = package.metadata.tools["request-factory"]
        requirements = request.evaluator_requirements
        host_parent = docker_evaluator_tools_root(
            requirements,
            request.workspace,
            image_identity=_FAKE_AGENT_IMAGE,
        )
        prepare_evaluator_tools(
            requirements.tools,
            host_parent,
            command_runner=_install_fake_evaluator_tool,
        )
        built_root = tool_install_root(host_parent, "request-factory", tool)
        container_root = tool_install_root(
            Path("/opt/vibesys-evaluator-tools"), "request-factory", tool
        )

    session = _open(env, request)

    rendered = session.view.paths.benchmark_command or ""
    assert "${TOOL:" not in rendered
    assert "evaluator-tools" in rendered
    if environment_name == "docker":
        assert "/opt/vibesys-evaluator-tools" in rendered
        assert backend.calls[0][1]["container_image"] == _FAKE_AGENT_IMAGE
        assert not any(
            isinstance(hook, EvaluatorToolLifecycleHooks)
            for hook in backend.calls[0][1]["lifecycle_hooks"]
        )
        assert (str(built_root), str(container_root), True) in _as_mount_tuples(
            backend.calls[0][1]["resources"]
        )
        # Cargo-git tools are prebuilt and mounted read-only; nothing installs
        # Rust in the running container.
        assert "extra_init_commands" not in backend.calls[0][1]
    else:
        # The local editor container starts from a prebuilt agent image and
        # installs nothing at start; the evaluator's own toolchain setup
        # (checked below) travels as an argument to the remote evaluator
        # helper script, not as a container init command.
        assert "extra_init_commands" not in backend.calls[0][1]
        arguments = shlex.split(rendered)
        separator = arguments.index("--")
        assert arguments[separator + 1].startswith(".vibesys-evaluator-tools/request-factory/")
        assert "--setup-command-base64" in arguments[:separator]
        encoded_setup = arguments[arguments.index("--setup-command-base64") + 1]
        setup_argv = json.loads(base64.urlsafe_b64decode(encoded_setup))
        assert setup_argv[:2] == ["sh", "-c"]
        assert "cargo" in setup_argv[2]
        assert ".vibesys-evaluator-tools" in setup_argv[2]
        assert "RUSTUP_HOME" in setup_argv[2]
        assert "CARGO_HOME" in setup_argv[2]
        assert "apt-get" not in setup_argv[2]
        assert "/root" not in setup_argv[2]
        assert setup_argv[2].index("rm -rf") < setup_argv[2].index("cargo install")
        for bootstrap_path in (".bin", ".pip", ".uv-cache"):
            assert bootstrap_path not in setup_argv[2].splitlines()[1]
        assert arguments[arguments.index("--evaluator-package-root") + 1] == (
            "/opt/vibesys-evaluator-package"
        )


def test_docker_environment_requires_a_backend_image(tmp_path: Path) -> None:
    backend = FakeBackend()
    backend.image = ""
    environment = build_run_environment(RunEnvironmentSpec("docker"))

    with pytest.raises(EvaluatorToolError, match="requires a configured backend image"):
        _open(environment, _request(tmp_path, backend))


def test_environment_quotes_project_root_after_token_expansion(tmp_path: Path) -> None:
    backend = FakeBackend()
    workspace = tmp_path / "candidate's; touch injected"
    workspace.mkdir()
    env = unconfined_host_environment()

    request = _request(
        tmp_path,
        backend,
        workspace=workspace,
        accuracy_command="python checker.py --workspace '${PROJECT_ROOT}'",
        benchmark_command="true",
    )
    session = _open(env, request)

    command = session.view.paths.accuracy_command
    assert command is not None
    assert shlex.split(command) == [
        "python",
        "checker.py",
        "--workspace",
        str(request.workspace),
    ]


def test_local_environment_resolves_python_token_to_running_interpreter(tmp_path: Path) -> None:
    backend = FakeBackend()
    env = unconfined_host_environment()

    session = _open(
        env,
        _request(
            tmp_path,
            backend,
            accuracy_command="'${PYTHON}' checker.py",
            benchmark_command="true",
        ),
    )

    assert shlex.split(session.view.paths.accuracy_command or "") == [sys.executable, "checker.py"]


@pytest.mark.parametrize("environment_name", ["docker", "modal"])
def test_isolated_environment_resolves_python_token_without_host_path(
    tmp_path: Path, environment_name: str
) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec(environment_name))

    session = _open(
        env,
        _request(
            tmp_path,
            backend,
            accuracy_command="'${PYTHON}' checker.py",
            benchmark_command="true",
        ),
    )

    command = session.view.paths.accuracy_command or ""
    arguments = shlex.split(command)
    if environment_name == "docker":
        assert arguments == ["python3", "checker.py"]
    else:
        assert "python3" in arguments
        assert "checker.py" in arguments
    assert "${PYTHON}" not in command
    assert sys.executable not in command


def test_environment_quotes_nested_shell_paths(tmp_path: Path) -> None:
    backend = FakeBackend()
    workspace = tmp_path / "candidate's; touch injected"
    workspace.mkdir()
    vibesys_project = Project.open(NESTED_SHELL_PROJECT)
    bundle = load_project_task(vibesys_project, vibesys_project.select_task("nested-shell"))
    env = unconfined_host_environment()

    session = _open(
        env,
        _request(
            tmp_path,
            backend,
            workspace=workspace,
            accuracy_command=bundle.accuracy_command_display,
            benchmark_command=bundle.benchmark_command_display,
            evaluator_package_root=bundle.evaluator_package_root,
        ),
    )

    command = session.view.paths.benchmark_command
    assert command is not None
    outer = shlex.split(command)
    nested = json.loads(outer[outer.index("--run-command-json") + 1])
    assert nested[5] == str(workspace / "service" / "docker-compose.yml")
    assert "${PROJECT_ROOT}" not in json.dumps(nested)


@pytest.mark.parametrize(
    "nested",
    [
        '["sh","-c","printf \\"%s\\" \\"${PROJECT_ROOT}\\""]',
        '["bash","-ec","printf %s ${PROJECT_ROOT}"]',
        '["bash","-o","pipefail","-c","printf %s ${PROJECT_ROOT}"]',
        '["/usr/bin/bash","-c","printf %s ${PROJECT_ROOT}"]',
        '["env","sh","-c","printf %s ${PROJECT_ROOT}"]',
        '["/usr/bin/env","-i","MODE=test","bash","-ec","printf %s ${PROJECT_ROOT}"]',
        '["env","-S","sh -c \'printf %s ${PROJECT_ROOT}\'"]',
    ],
)
def test_environment_rejects_semantic_tokens_in_nested_shell_source(
    tmp_path: Path,
    nested: str,
) -> None:
    backend = FakeBackend()
    env = unconfined_host_environment()

    with pytest.raises(ValueError, match="positional arguments"):
        _open(
            env,
            _request(
                tmp_path,
                backend,
                accuracy_command=shlex.join(["checker", "--run-command-json", nested]),
                benchmark_command="true",
            ),
        )


@pytest.mark.parametrize(
    "command",
    [
        ["sh", "-c", "printf %s ${PROJECT_ROOT}"],
        ["python", "-c", "print('${PROJECT_ROOT}')"],
        ["node", "--eval", "console.log('${PROJECT_ROOT}')"],
    ],
)
def test_environment_rejects_semantic_tokens_in_top_level_executable_source(
    tmp_path: Path,
    command: list[str],
) -> None:
    backend = FakeBackend()
    env = unconfined_host_environment()

    with pytest.raises(ValueError, match="positional arguments"):
        _open(
            env,
            _request(
                tmp_path,
                backend,
                accuracy_command=shlex.join(command),
                benchmark_command="true",
            ),
        )


def test_go_only_package_does_not_install_rust(
    tmp_path: Path,
    fake_agent_image: list[dict[str, Any]],
) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("docker"))
    package_root = tmp_path / "packages" / "go-only"
    package_root.mkdir(parents=True)
    (package_root / "vibesys.evaluator.toml").write_text(
        'schema_version = 1\nname = "vibesys-evaluator-go-only"\nversion = "0.1.0"\n'
        'protocol_version = 1\ntoolchains = ["go"]\n\n[entrypoints]\ncheck = ["go", "version"]\n',
        encoding="utf-8",
    )

    _open(
        env,
        _request(
            tmp_path,
            backend,
            accuracy_command="true",
            benchmark_command="true",
            evaluator_package_root=package_root,
        ),
    )

    assert fake_agent_image[-1]["toolchains"] == frozenset({"go"})


def test_docker_environment_mounts_effective_objective_read_only(tmp_path: Path) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("docker"))
    effective = "Optimize.\n\n## Operator constraints\n\n- exact BF16\n"

    session = _open(env, _request(tmp_path, backend, objective=effective))

    host_path = tmp_path / "logs" / "effective-objective.md"
    assert host_path.read_text() == effective
    assert (
        str(host_path),
        "/opt/vibesys-runtime/objective.md",
        True,
    ) in _as_mount_tuples(backend.calls[0][1]["resources"])
    assert session.view.paths.objective == "/opt/vibesys-runtime/objective.md"


def test_local_environment_objective_defaults_to_the_bare_workspace_relative_name(
    tmp_path: Path,
) -> None:
    """The host answer for an unset objective is identity: no lookup, no rewrite."""
    backend = FakeBackend()
    env = unconfined_host_environment()

    session = _open(env, _request(tmp_path, backend))

    assert session.view.paths.objective == "OBJECTIVE.md"


def testcontainer_mount_plan_declares_named_resources_with_agent_paths(tmp_path: Path) -> None:
    """``container_mount_plan`` returns ``HostResource`` entries, not bind-mount
    tuples, with ``access`` and ``agent_path`` set for every named mount."""
    backend = FakeBackend()
    history = tmp_path / "experiment-history"
    history.mkdir()
    package_root = tmp_path / "evaluator-package"
    package_root.mkdir()
    request = _request(
        tmp_path,
        backend,
        objective="Optimize the service.\n",
        git_history_root=history,
        evaluator_requirements=TrustedEvaluatorRequirements(package_root=package_root),
        agent_backend="cli",
        cli_provider="codex",
    )

    resources = container_mount_plan(request).resources

    assert all(isinstance(resource, HostResource) for resource in resources)
    by_agent_path = {resource.agent_path: resource for resource in resources}

    objective_resource = by_agent_path["/opt/vibesys-runtime/objective.md"]
    assert objective_resource.access is HostResourceAccess.READ_ONLY
    assert objective_resource.path == tmp_path / "logs" / "effective-objective.md"

    history_resource = by_agent_path["/opt/vibesys-history"]
    assert history_resource.access is HostResourceAccess.READ_ONLY
    assert history_resource.path == history

    package_resource = by_agent_path["/opt/vibesys-evaluator-package"]
    assert package_resource.access is HostResourceAccess.READ_ONLY
    assert package_resource.path == package_root

    framework_resource = by_agent_path["/opt/vibesys"]
    assert framework_resource.access is HostResourceAccess.READ_ONLY
    assert framework_resource.path == request.framework_root


@pytest.mark.parametrize("environment_name", ["docker", "modal"])
def test_isolated_environment_enforces_project_path_policy(
    tmp_path: Path, environment_name: str
) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec(environment_name))
    project = tmp_path / "workspace"
    (project / ".git").mkdir(parents=True)
    (project / ".state" / "local").mkdir(parents=True)
    (project / ".state" / "project.json").write_text("{}\n")
    (project / "vibesys.input.toml").write_text('version = "0.1"\n')
    (project / "agent.toml").write_text("[model]\nname = 'private'\n")
    policy = ProjectPathPolicy(
        read_only_paths=(".git", ".state", "vibesys.input.toml"),
        hidden_paths=(".state/local", "agent.toml"),
    )

    _open(
        env,
        _request(
            tmp_path,
            backend,
            agent_backend="cli",
            cli_provider="codex",
            project_path_policy=policy,
        ),
    )

    mounts = _as_mount_tuples(backend.calls[0][1]["resources"])
    assert (str(project / ".git"), "/workspace/.git", True) in mounts
    assert (str(project / ".state"), "/workspace/.state", True) in mounts
    assert (
        str(project / "vibesys.input.toml"),
        "/workspace/vibesys.input.toml",
        True,
    ) in mounts
    hidden_mounts = {
        container: Path(host)
        for host, container, read_only in mounts
        if read_only and container in {"/workspace/.state/local", "/workspace/agent.toml"}
    }
    assert hidden_mounts["/workspace/.state/local"].is_dir()
    assert hidden_mounts["/workspace/agent.toml"].is_file()
    assert hidden_mounts["/workspace/.state/local"].is_relative_to(tmp_path / "logs")
    assert hidden_mounts["/workspace/agent.toml"].is_relative_to(tmp_path / "logs")


def test_cli_container_env_and_setup_agree_on_the_container_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_cli_provider_env_and_auth_files`` (Modal/SkyPilot) agrees with
    ``_cli_container_env`` (the plain Docker path) on the container
    environment, and additionally returns the staged auth copy pairs a
    prebuilt-image container needs instead of a shell install recipe.
    """
    backend = FakeBackend()
    home = tmp_path / "synthetic-home"
    auth_file = home / ".codex" / "auth.json"
    auth_file.parent.mkdir(parents=True)
    auth_file.write_text('{"synthetic": true}\n')
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    request = _request(tmp_path, backend, agent_backend="cli", cli_provider="codex")

    resolved = _cli_container_env(request)
    env, auth_files = _cli_provider_env_and_auth_files(request)

    assert resolved is not None
    provider, resolved_env = resolved
    assert provider == "codex"
    assert env == resolved_env
    # A credential file is mounted writable at its final path, not copied.
    assert auth_files == []


def test_cli_container_env_is_none_for_a_non_cli_agent_backend(tmp_path: Path) -> None:
    backend = FakeBackend()
    request = _request(tmp_path, backend, agent_backend="stub", cli_provider="codex")

    assert _cli_container_env(request) is None


def test_docker_environment_shares_credentials_writable_and_copies_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("docker"))
    home = tmp_path / "synthetic-home"
    credentials = home / ".claude" / ".credentials.json"
    credentials.parent.mkdir(parents=True)
    credentials.write_text('{"synthetic": true}\n')
    settings_file = home / ".claude.json"
    settings_file.write_text('{"synthetic": true}\n')
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))

    _open(env, _request(tmp_path, backend, agent_backend="cli", cli_provider="claude"))

    kwargs = backend.calls[0][1]
    mounts = _as_mount_tuples(kwargs["resources"])
    # The credential file is the host's file at its final path, writable, so a
    # token refresh in the container reaches the host login.
    assert (str(credentials), "/home/agent/.claude/.credentials.json", False) in mounts
    # Settings are staged read-only and copied as a start-time DockerSandbox
    # step, not via extra_init_commands.
    assert (str(settings_file), "/opt/vibesys-auth/1", True) in mounts
    assert not any(container == "/opt/vibesys-auth/0" for _, container, _ in mounts)
    assert "extra_init_commands" not in kwargs
    assert kwargs["auth_files"] == [("/opt/vibesys-auth/1", "/home/agent/.claude.json")]


def test_docker_environment_forwards_host_cli_auth_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("docker"))
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "proxy-token")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://proxy.invalid/v1")
    monkeypatch.setenv("ANTHROPIC_MODEL", "host-selected-model")

    _open(env, _request(tmp_path, backend, agent_backend="cli", cli_provider="claude"))

    container_env = backend.calls[0][1]["extra_env"]
    assert container_env["ANTHROPIC_AUTH_TOKEN"] == "proxy-token"  # noqa: S105  # lint-waiver: LW-006012; provider auth variable name is an explicit environment contract.
    assert container_env["ANTHROPIC_BASE_URL"] == "https://proxy.invalid/v1"
    # VibeSys owns per-role model selection, so a host export must not reach
    # the container and override it.
    assert "ANTHROPIC_MODEL" not in container_env
    # The agent image runs the CLI as the non-root "agent" user, so Claude's
    # root-only IS_SANDBOX=1 escape hatch is no longer needed or forwarded.
    assert "IS_SANDBOX" not in container_env
    assert container_env["PYTHONPATH"] == "/opt/vibesys"


def test_docker_environment_rejects_a_cli_provider_without_any_auth_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("docker"))
    home = tmp_path / "absent-home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    with pytest.raises(ValueError, match="no 'codex' CLI authentication") as excinfo:
        _open(env, _request(tmp_path, backend, agent_backend="cli", cli_provider="codex"))

    message = str(excinfo.value)
    assert str(home / ".codex" / "auth.json") in message
    assert "OPENAI_API_KEY" in message
    assert "OPENAI_BASE_URL" in message
    assert backend.calls == []


def test_docker_environment_exposes_framework_git_history_read_only(tmp_path: Path) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("docker"))
    history = tmp_path / "experiment-history"
    history.mkdir()

    session = _open(
        env,
        _request(
            tmp_path,
            backend,
            agent_backend="cli",
            cli_provider="codex",
            git_history_root=history,
        ),
    )

    kwargs = backend.calls[0][1]
    assert (str(history), "/opt/vibesys-history", True) in _as_mount_tuples(kwargs["resources"])
    assert kwargs["extra_env"]["VIBESYS_GIT_HISTORY"] == "/opt/vibesys-history"
    assert "/opt/vibesys-history" in session.view.prompt_notes


def test_docker_environment_uses_environment_bind_mounts(tmp_path: Path) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("docker"))
    model_dir = tmp_path / "model"
    model_dir.mkdir()

    _open(
        env,
        _request(
            tmp_path,
            backend,
            environment_bind_mounts=(EnvironmentBindMount(model_dir, "/model", read_only=True),),
        ),
    )

    kwargs = backend.calls[0][1]
    assert (str(model_dir), "/model", True) in _as_mount_tuples(kwargs["resources"])


def test_docker_environment_mounts_selected_profiler_support(tmp_path: Path) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("docker"))
    support = tmp_path / "custom-profiler"
    support.mkdir()

    session = _open(
        env,
        _request(
            tmp_path,
            backend,
            profiler_support_path=str(support),
            profiler_support_name="fixture_profiler",
        ),
    )

    kwargs = backend.calls[0][1]
    assert (str(support), "/workspace/fixture_profiler", True) in _as_mount_tuples(
        kwargs["resources"]
    )
    assert session.view.paths.profiler_support == "fixture_profiler"


def test_docker_environment_mounts_extra_profiler_support_dirs(tmp_path: Path) -> None:
    """A candidate sub-context does not restage the workspace, so the shared
    capture runtime and any declared extra plugin dirs must reach the
    container through the same bind-mount plan as the primary profiler
    support dir, not through Workspace copies."""
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("docker"))
    support = tmp_path / "rocprof"
    support.mkdir()
    common = tmp_path / "_common"
    common.mkdir()
    torch = tmp_path / "torch"
    torch.mkdir()

    _open(
        env,
        _request(
            tmp_path,
            backend,
            profiler_support_path=str(support),
            profiler_support_name="rocprof_profiler",
            profiler_support_extra=(
                (str(common), "profilers_common"),
                (str(torch), "torch_profiler"),
            ),
        ),
    )

    mounts = _as_mount_tuples(backend.calls[0][1]["resources"])
    assert (str(common), "/workspace/profilers_common", True) in mounts
    assert (str(torch), "/workspace/torch_profiler", True) in mounts


def test_docker_environment_ignores_profiler_support_extra_without_a_primary_profiler(
    tmp_path: Path,
) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("docker"))
    common = tmp_path / "_common"
    common.mkdir()

    _open(
        env,
        _request(
            tmp_path,
            backend,
            profiler_support_extra=((str(common), "profilers_common"),),
        ),
    )

    mounts = _as_mount_tuples(backend.calls[0][1]["resources"])
    assert all(container_path != "/workspace/profilers_common" for _, container_path, _ in mounts)


def test_docker_environment_does_not_infer_model_mount_from_reference_dir(tmp_path: Path) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("docker"))
    ref_dir = tmp_path / "reference"
    (ref_dir / "model").mkdir(parents=True)

    _open(env, _request(tmp_path, backend, ref_dir=ref_dir))

    mounts = _as_mount_tuples(backend.calls[0][1]["resources"])
    assert all(container_path != "/model" for _, container_path, _ in mounts)


def test_environment_session_context_manager_closes(tmp_path: Path) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("docker"))

    with _open(env, _request(tmp_path, backend)) as session:
        assert session.sandbox is backend.sandbox
        backend.sandbox.stop.assert_not_called()

    backend.sandbox.stop.assert_called_once()
    session.close()
    backend.sandbox.stop.assert_called_once()


def test_modal_environment_uses_local_docker_for_editing(
    tmp_path: Path,
    fake_agent_image: list[dict[str, Any]],
    fake_ensure_pushed: list[str],
) -> None:
    """Post-refactor (April 2026): Modal mode runs the agent in a local
    Docker container; only GPU-bound work the implementer dispatches via
    `modal run` actually touches Modal."""
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("modal"))

    session = _open(env, _request(tmp_path, backend, agent_backend="cli", cli_provider="codex"))

    # The sandbox is local Docker, not a Modal sandbox.
    assert backend.calls[0][0] is SandboxKind.DOCKER
    assert backend.calls[0][1]["attach_accelerator"] is False
    # The container starts from the same kind of agent image the plain
    # Docker path builds, pushed to and pulled back from a registry.
    assert fake_agent_image[-1]["base_image"] == backend.image
    assert fake_ensure_pushed == ["sha256:" + "a" * 64]
    assert backend.calls[0][1]["container_image"] == _PUSHED_DIGEST
    assert session.view.cli_sandboxed is True
    assert session.view.profile_execution == "remote"
    assert session.view.supports_parallel_candidate_evaluation is True
    assert session.view.deployment_release_env_var == "VIBESYS_RELEASE_MODAL_DEPLOYMENT"
    backend.sandbox.start.assert_called_once()


def test_modal_prepared_environment_requires_runtime_presentation(tmp_path: Path) -> None:
    """Lower infrastructure fails closed when product composition omits policy text."""
    environment = build_run_environment(RunEnvironmentSpec("modal"))
    prepared = environment.prepare(_request(tmp_path, FakeBackend()))

    with pytest.raises(ValueError, match="explicit runtime presentation document"):
        prepared.open(RunEnvironmentPresentation(prompt_notes=""))


def test_modal_environment_wraps_service_evaluators_with_remote_dispatch(tmp_path: Path) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("modal"))

    session = _open(
        env,
        _request(
            tmp_path,
            backend,
            agent_backend="cli",
            cli_provider="codex",
            accuracy_command="uv run python accuracy_checker/checker.py",
            benchmark_command="uv run python benchmark/benchmark.py --concurrency 16",
        ),
    )

    helper = "/opt/vibesys-modal-evaluator.py"
    prefix = (
        f"python {helper} --readiness-timeout-seconds 1200 "
        "--container-discovery-timeout-seconds 1200 --"
    )
    assert session.view.paths.accuracy_command == (
        f"{prefix} uv run python accuracy_checker/checker.py"
    )
    assert session.view.paths.benchmark_command == (
        f"{prefix} uv run python benchmark/benchmark.py --concurrency 16"
    )
    assert session.view.framework_setup_timeout_seconds == 2400
    assert any(
        container_path == helper and read_only
        for _, container_path, read_only in _as_mount_tuples(backend.calls[0][1]["resources"])
    )


def test_modal_environment_wraps_custom_deployment_entrypoint(tmp_path: Path) -> None:
    backend = FakeBackend()
    env = build_run_environment(
        RunEnvironmentSpec(
            "modal",
            {"entrypoint": "examples/deployment/service with space.py"},
        )
    )

    session = _open(
        env,
        _request(
            tmp_path,
            backend,
            agent_backend="cli",
            cli_provider="codex",
            accuracy_command="trusted-check",
            benchmark_command="trusted-benchmark",
        ),
    )

    helper = "/opt/vibesys-modal-evaluator.py"
    prefix = (
        f"python {helper} --entrypoint 'examples/deployment/service with space.py' "
        "--readiness-timeout-seconds 1200 --container-discovery-timeout-seconds 1200 --"
    )
    assert session.view.paths.accuracy_command == f"{prefix} trusted-check"
    assert session.view.paths.benchmark_command == f"{prefix} trusted-benchmark"


@pytest.mark.regression
@pytest.mark.parametrize(
    "declared",
    [
        pytest.param(None, id="default"),
        pytest.param("examples/deployment/service with space.py", id="declared"),
    ],
)
def test_modal_runtime_notes_name_the_file_the_trusted_evaluator_deploys(
    tmp_path: Path, declared: str | None
) -> None:
    """Regression (#4037): the notes said no filename was fixed, yet the evaluator deploys one.

    The deployed file is the one the gate command passes as ``--entrypoint``, or the
    evaluator's documented ``main.py`` when the task declares none; the agent must learn it
    and that the file defines the app as ``app``.
    """
    backend = FakeBackend()
    options = {} if declared is None else {"entrypoint": declared}
    session = _open(
        build_run_environment(RunEnvironmentSpec("modal", options)),
        _request(
            tmp_path,
            backend,
            agent_backend="cli",
            cli_provider="codex",
            accuracy_command="trusted-check",
        ),
    )

    gate_command = session.view.paths.accuracy_command
    assert gate_command is not None
    gate = shlex.split(gate_command)
    deployed = gate[gate.index("--entrypoint") + 1] if "--entrypoint" in gate else "main.py"
    notes = _modal_runtime_document(tmp_path)
    assert f"runs `modal deploy` on `{deployed}`" in notes
    assert "under the name `app`" in notes
    assert "no incumbent filename is fixed" not in notes


def _option_value(arguments: list[str], option: str) -> str:
    return arguments[arguments.index(option) + 1]


@pytest.mark.regression
@pytest.mark.parametrize("wait", [1, 1200, 7200, 86_400])
def test_the_operators_modal_container_wait_bounds_both_waits_and_the_gate(
    tmp_path: Path, wait: int
) -> None:
    """Regression (#4099): every Modal gate waited a fixed 1200 s for readiness and 90 s for
    discovery, so a container queued for a scarce GPU failed the gate as a broken candidate.

    The operator's wait reaches the helper as both bounds, and the gate's extra budget is
    both waits together, so neither wait is cut short by the gate's own timeout.
    """
    session = _open(
        build_run_environment(RunEnvironmentSpec("modal", {"container_wait_seconds": wait})),
        _request(
            tmp_path,
            FakeBackend(),
            accuracy_command="trusted-check",
            benchmark_command="trusted-benchmark",
        ),
    )

    for command in (session.view.paths.accuracy_command, session.view.paths.benchmark_command):
        arguments = shlex.split(command or "")
        helper_arguments = arguments[: arguments.index("--")]
        assert _option_value(helper_arguments, "--readiness-timeout-seconds") == str(wait)
        assert _option_value(helper_arguments, "--container-discovery-timeout-seconds") == str(wait)
    assert session.view.framework_setup_timeout_seconds == 2 * wait


@pytest.mark.parametrize(
    ("options", "named"),
    [
        pytest.param({"container_wait_seconds": 0}, "container_wait_seconds", id="zero"),
        pytest.param({"container_wait_seconds": -60}, "container_wait_seconds", id="negative"),
        pytest.param({"container_wait_seconds": 86_401}, "container_wait_seconds", id="over-max"),
        pytest.param({"container_wait_seconds": 600.5}, "container_wait_seconds", id="fraction"),
        pytest.param({"container_wait_seconds": "600"}, "container_wait_seconds", id="text"),
        pytest.param({"container_wait_seconds": True}, "container_wait_seconds", id="boolean"),
        pytest.param({"container_wait": 600}, "container_wait", id="unknown-key"),
    ],
)
def test_a_modal_environment_rejects_an_unbounded_wait_or_unknown_option_by_name(
    options: dict[str, object], named: str
) -> None:
    with pytest.raises(ValueError, match=named):
        build_run_environment(RunEnvironmentSpec("modal", options))


class _ModalServingApp:
    """The Modal CLI as one deployed app with one serving container; records what was staged."""

    _APP = "candidate-app"

    def __init__(self) -> None:
        self.staged: list[str] = []
        self.scripts: list[str] = []

    def run(self, argv: Sequence[str], *, cwd: str, timeout: float | None) -> ProgramResult:
        """Answer one ``modal`` subcommand the trusted evaluator runs."""
        del cwd, timeout
        arguments = list(argv)
        modal = arguments[arguments.index("modal") + 1 :]
        if modal[0] == "deploy":
            return ProgramResult(
                0,
                "Web Function URL: https://workspace--candidate.modal.run\n"
                f"View Deployment: https://modal.com/apps/workspace/main/deployed/{self._APP}\n",
                "",
            )
        if modal[:2] == ["container", "list"]:
            # Started after the deploy began, so it runs the version the gate deployed.
            started = datetime.fromtimestamp(_MODAL_DEPLOY_BEGAN + 30, UTC).isoformat(" ")
            listing = [{"app_name": self._APP, "container_id": "ta-1", "start_time": started}]
            return ProgramResult(0, json.dumps(listing), "")
        if modal[:2] == ["container", "exec"]:
            # exec <container> -- sh -c <bootstrap script> vibesys-eval <base64 archive chunks>
            self.scripts.append(modal[6])
            archive = base64.b64decode("".join(modal[8:]))
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as staged:
                self.staged.extend(staged.getnames())
            return ProgramResult(0, "__VIBESYS_EXEC_RC__=0\n", "")
        raise AssertionError(arguments)


_MODAL_DEPLOY_BEGAN = datetime(2026, 11, 7, 12, tzinfo=UTC).timestamp()
"""The fake Modal host's calendar time when the gate's deploy begins."""


class _AdvancingClock:
    """A manual clock whose sleep moves it forward."""

    def __init__(self) -> None:
        self._clock = ManualClock(0.0)

    def now(self) -> float:
        return self._clock.now()

    def sleep(self, seconds: float) -> None:
        self._clock.advance(seconds)


_TASK_INPUTS = (
    ".vibesys/tasks/demo/accuracy_checker/checker.py",
    ".vibesys/tasks/demo/accuracy_checker/cases.json",
    ".vibesys/tasks/demo/benchmark/benchmark.py",
    ".vibesys/shared/requests.jsonl",
)


@pytest.mark.regression
@pytest.mark.parametrize(
    ("stage", "inputs"),
    [
        pytest.param(
            "accuracy",
            (
                ".vibesys/tasks/demo/accuracy_checker/checker.py",
                ".vibesys/tasks/demo/accuracy_checker/cases.json",
            ),
            id="accuracy-script-and-sibling",
        ),
        pytest.param(
            "benchmark",
            (".vibesys/tasks/demo/benchmark/benchmark.py", ".vibesys/shared/requests.jsonl"),
            id="benchmark-script-and-option-value",
        ),
    ],
)
def test_a_modal_gate_stages_the_project_inputs_its_task_command_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, inputs: tuple[str, ...]
) -> None:
    """Regression (#4095): a Modal gate copies a task's ``${PROJECT_ROOT}`` inputs to the server.

    The trusted command runs inside the serving container, which has no ``/workspace``, so
    the helper must stage every project input the command names. The environment used to
    bind ``${PROJECT_ROOT}`` to the editor's ``/workspace``: the helper staged nothing and the
    checker did not exist where it ran.
    """
    monkeypatch.delenv("VIBESYS_CANDIDATE_REVISION", raising=False)
    monkeypatch.delenv("VIBESYS_RELEASE_MODAL_DEPLOYMENT", raising=False)
    workspace = tmp_path / "workspace"
    for relative in _TASK_INPUTS:
        (workspace / relative).parent.mkdir(parents=True, exist_ok=True)
        (workspace / relative).write_text("# task input\n")
    (workspace / "main.py").write_text("app = object()\n")
    session = _open(
        build_run_environment(RunEnvironmentSpec("modal")),
        _request(
            tmp_path,
            FakeBackend(),
            workspace=workspace,
            accuracy_command=(
                "uv run python ${PROJECT_ROOT}/.vibesys/tasks/demo/accuracy_checker/checker.py"
            ),
            benchmark_command=(
                "uv run python ${PROJECT_ROOT}/.vibesys/tasks/demo/benchmark/benchmark.py "
                "--trace ${PROJECT_ROOT}/.vibesys/shared/requests.jsonl"
            ),
        ),
    )
    paths = session.view.paths
    gate = shlex.split(
        (paths.accuracy_command if stage == "accuracy" else paths.benchmark_command) or ""
    )
    assert gate[:2] == ["python", "/opt/vibesys-modal-evaluator.py"]
    command = gate[gate.index("--") + 1 :]
    serving = _ModalServingApp()

    status = run_evaluator(
        command,
        host=ModalHost(
            clock=_AdvancingClock(),
            wall_clock=ManualClock(_MODAL_DEPLOY_BEGAN),
            programs=serving,
            health=lambda _url, _timeout: 200,
            keep_warm=lambda _url: nullcontext(),
        ),
        workspace=str(workspace),
    )

    assert status == 0
    assert [name for name in inputs if name not in serving.staged] == []
    assert serving.scripts
    assert all(shlex.join(command) in script for script in serving.scripts)


_TOOL_CACHE_VARIABLES = ("UV_CACHE_DIR", "CARGO_HOME")


@pytest.mark.parametrize("environment", ["docker", "modal"])
@pytest.mark.parametrize("workspace_kind", ["candidate", "worktrees/m-attempt-1/workspace"])
def test_a_tool_cache_never_lives_inside_the_candidate_workspace(
    tmp_path: Path, environment: str, workspace_kind: str
) -> None:
    """Regression: uv and Cargo caches hold Git checkouts, so inside a workspace they poison it.

    The workspace is one of the host paths a candidate or an attempt gets, mounted at
    ``/workspace``; the cache is the container's, whichever path the workspace has.
    """
    backend = FakeBackend()
    workspace = tmp_path / workspace_kind
    workspace.mkdir(parents=True)
    _open(
        build_run_environment(RunEnvironmentSpec(environment)),
        _request(
            tmp_path,
            backend,
            workspace=workspace,
            agent_backend="cli",
            cli_provider="codex",
        ),
    )

    extra_env = backend.calls[0][1]["extra_env"]
    roots = [workspace, Path("/workspace")]
    for name in _TOOL_CACHE_VARIABLES:
        location = Path(extra_env[name])
        assert location.is_absolute()
        assert not any(location.is_relative_to(root) for root in roots), (name, location)


def test_modal_environment_installs_nothing_at_container_start(tmp_path: Path) -> None:
    """The local Docker container starts from a prebuilt, pushed agent image
    and installs nothing at start, including the Modal Python SDK an earlier
    revision `pip install`ed here: that install ran through
    `extra_init_commands`, which `DockerSandbox` has ignored since the
    agent-image work landed (#675), so it was already dead code."""
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("modal"))

    _open(env, _request(tmp_path, backend, agent_backend="cli", cli_provider="codex"))

    assert "extra_init_commands" not in backend.calls[0][1]
    assert backend.calls[0][1]["extra_env"]["UV_CACHE_DIR"] == "/home/agent/.cache/uv"


def test_modal_environment_mounts_modal_auth_under_the_agent_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Modal SDK inside the editor container reads its token from the
    HOME of the ``agent`` user the image runs as, so the host's
    ``~/.modal.toml`` must land there, not under ``/root``. The first real
    Modal round after #675 failed its accuracy gate with "Token missing"
    because the mount still targeted root's HOME."""
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("modal"))
    home = tmp_path / "synthetic-home"
    home.mkdir()
    (home / ".modal.toml").write_text("[profile]\ntoken_id = 'synthetic'\n")
    (home / ".modal").mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))

    _open(env, _request(tmp_path, backend, agent_backend="cli", cli_provider="codex"))

    mounts = _as_mount_tuples(backend.calls[0][1]["resources"])
    assert (str(home / ".modal.toml"), "/home/agent/.modal.toml", True) in mounts
    assert (str(home / ".modal"), "/home/agent/.modal", True) in mounts
    assert not any(container.startswith("/root/") for _host, container, _ro in mounts)


def test_modal_environment_prompt_references_runtime_document(tmp_path: Path) -> None:
    """Prompts name the runtime manual instead of embedding it in every role."""
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("modal"))

    session = _open(env, _request(tmp_path, backend, agent_backend="cli", cli_provider="codex"))

    notes = session.view.prompt_notes
    runtime = _modal_runtime_document(tmp_path)

    assert notes == (
        "Runtime instructions are at `/opt/vibesys-runtime/environment.md`. Read that "
        "file before executing, deploying, benchmarking, or profiling; it contains "
        "the authoritative environment and lifecycle rules."
    )
    assert "modal run" not in notes
    assert "modal run" in runtime
    assert "@app.cls" in runtime or "@app.function" in runtime
    assert "GPU" in runtime
    assert any(
        container_path == "/opt/vibesys-runtime/environment.md" and read_only
        for _, container_path, read_only in _as_mount_tuples(backend.calls[0][1]["resources"])
    )
    # Tell the agent where to look up volume names rather than baking them in.
    assert "meta.json" in runtime
    # No hardcoded model IDs or vibesys-internal volume names should leak
    # into the runtime-notes block.
    forbidden = (
        "yuhuili",
        "Llama-3",
        "vibesys-model-meta-llama",
        "vibesys-model-yuhuili",
    )
    for token in forbidden:
        assert token not in runtime, f"runtime manual leaks task-specific token {token!r}"
    prior_solution_terms = (
        "EAGLE3",
        "speculative decoding",
        "CUDA graphs",
        "FlashAttention",
        "continuous batching",
        "paged attention",
    )
    for term in prior_solution_terms:
        assert term.casefold() not in runtime.casefold()


def test_modal_environment_mounts_effective_objective_read_only(tmp_path: Path) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("modal"))
    effective = "Optimize.\n\n## Operator constraints\n\n- no quantization\n"

    session = _open(
        env,
        _request(
            tmp_path,
            backend,
            agent_backend="cli",
            cli_provider="codex",
            objective=effective,
        ),
    )

    host_path = tmp_path / "logs" / "effective-objective.md"
    assert host_path.read_text() == effective
    assert (
        str(host_path),
        "/opt/vibesys-runtime/objective.md",
        True,
    ) in _as_mount_tuples(backend.calls[0][1]["resources"])
    assert session.view.paths.objective == "/opt/vibesys-runtime/objective.md"


def test_modal_environment_prompt_notes_require_remote_runtime_fingerprint(tmp_path: Path) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("modal"))

    _open(env, _request(tmp_path, backend, agent_backend="cli", cli_provider="codex"))
    notes = _modal_runtime_document(tmp_path)

    assert "authoritative runtime" in notes
    assert "runtime fingerprint" in notes
    assert "must not be used to infer remote compatibility" in notes
    assert "same Modal image and hardware" in notes


def test_modal_environment_requires_exact_default_h100_identity(tmp_path: Path) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("modal"))

    _open(env, _request(tmp_path, backend, agent_backend="cli", cli_provider="codex"))
    notes = _modal_runtime_document(tmp_path)

    assert "gpu='H100!'" in notes
    assert "Accelerator identity is an experimental contract" in notes
    assert "Modal may upgrade bare `H100` requests to H200" in notes
    assert "fail closed" in notes


def test_modal_environment_documents_history_and_exact_measurement_source(tmp_path: Path) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("modal"))
    history = tmp_path / "experiment-history"
    history.mkdir()

    _open(
        env,
        _request(
            tmp_path,
            backend,
            agent_backend="cli",
            cli_provider="codex",
            git_history_root=history,
        ),
    )
    kwargs = backend.calls[0][1]
    notes = _modal_runtime_document(tmp_path)

    assert (str(history), "/opt/vibesys-history", True) in _as_mount_tuples(kwargs["resources"])
    assert kwargs["extra_env"]["VIBESYS_GIT_HISTORY"] == "/opt/vibesys-history"
    assert "git -c safe.directory=/opt/vibesys-history" in notes
    assert "ls-tree -r --name-only <commit>" in notes
    assert "Do not run `git checkout`" in notes
    assert "preserving Git HEAD, roadmap/progress/Pareto" in notes
    assert "manifest containing only per-file hashes is not sufficient" in notes
    assert "Create this provenance artifact before launch" in notes


def test_modal_environment_uses_explicit_run_id_for_namespace(tmp_path: Path) -> None:
    """Project location does not participate in remote resource identity."""
    backend_a = FakeBackend()
    backend_b = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("modal"))

    ws_a = tmp_path / "projects" / "queue-a"
    ws_a.mkdir(parents=True)
    ws_b = tmp_path / "projects" / "queue-b"
    ws_b.mkdir(parents=True)

    log_a = tmp_path / "logsA"
    log_a.mkdir(exist_ok=True)
    log_b = tmp_path / "logsB"
    log_b.mkdir(exist_ok=True)

    req_a = RunEnvironmentRequest(
        log_dir=log_a,
        workspace=ws_a,
        ref_dir=None,
        backend=backend_a,
        agent_backend="cli",
        cli_provider="codex",
        run_id="20260429-100000-runa",
        framework_root=tmp_path / "framework",
        clock=ManualClock(),
        system=idle_environment_system(),
    )
    req_b = RunEnvironmentRequest(
        log_dir=log_b,
        workspace=ws_b,
        ref_dir=None,
        backend=backend_b,
        agent_backend="cli",
        cli_provider="codex",
        run_id="20260429-100100-runb",
        framework_root=tmp_path / "framework",
        clock=ManualClock(),
        system=idle_environment_system(),
    )
    _open(env, req_a)
    _open(env, req_b)
    notes_a = (log_a / "runtime-environment.md").read_text()
    notes_b = (log_b / "runtime-environment.md").read_text()

    assert "vibesys-20260429-100000-runa" in notes_a
    assert "vibesys-20260429-100100-runb" in notes_b
    assert "vibesys-20260429-100000-runa" not in notes_b
    assert "vibesys-20260429-100100-runb" not in notes_a


def test_modal_environment_runtime_notes_describe_profile_contract(tmp_path: Path) -> None:
    """The runtime notes must spell out the modal_profile / profile_remote
    contract; without it the profiler agent has no Modal entrypoint to
    invoke and falls back to local synthetic-weight profiling."""
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("modal"))

    _open(env, _request(tmp_path, backend, agent_backend="cli", cli_provider="codex"))
    notes = _modal_runtime_document(tmp_path)

    assert "modal_profile" in notes
    assert "profile_remote" in notes
    assert "@app.local_entrypoint()" in notes
    assert "torch.profiler" in notes
    # Schema reference for the analyzer-compatible JSON shape.
    assert "analyze_torch_profile.py" in notes
    assert "_summarize_prof" in notes
    assert "total_cuda_time_us" not in notes
    assert "from torch.autograd import DeviceType" not in notes


def test_modal_environment_prompt_notes_keep_the_uv_cache_out_of_the_workspace(
    tmp_path: Path,
) -> None:
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("modal"))

    _open(env, _request(tmp_path, backend, agent_backend="cli", cli_provider="codex"))
    notes = _modal_runtime_document(tmp_path)

    assert "UV_CACHE_DIR" not in notes
    assert "uv cache lives in the container home, never in the workspace" in notes
    assert "persists outside Git checkpoints" in notes
    assert "do not delete or recreate `.venv`" in notes
    assert ".venv/bin/python -m ..." in notes
    assert "excluding `.venv` and `.cache`" in notes


def test_modal_environment_with_stub_agent_backend_uses_docker_too(tmp_path: Path) -> None:
    """A non-cli agent backend also runs locally in Docker: Modal is a
    dispatch target, not a runtime for the agent."""
    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("modal"))

    _open(env, _request(tmp_path, backend, agent_backend="stub"))

    assert backend.calls[0][0] is SandboxKind.DOCKER


def test_unknown_environment_name_raises() -> None:
    with pytest.raises(ValueError, match="unknown run environment"):
        build_run_environment(RunEnvironmentSpec("wat"))


def test_skypilot_environment_uses_cpu_editor_and_narrow_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_agent_image: list[dict[str, Any]],
    fake_ensure_pushed: list[str],
) -> None:
    profiles = tmp_path / "clusters.toml"
    profiles.write_text(
        """schema_version = 1
[profiles.gpu]
runner = "skypilot"
infra = "slurm/example/gpu"
accelerator_backend = "rocm"
accelerator_type = "MI300A"
accelerators_per_node = 4
remote_artifact_root = "/remote/vibesys"
"""
    )
    resources = RunResourceRequest(nodes=1, accelerators_per_node=4, accelerator_backend="rocm")
    captures: dict[str, object] = {}

    class FakeBridge:
        def __init__(self, *, socket_path: Path, **kwargs: object) -> None:
            captures.update(kwargs)
            captures["socket_path"] = socket_path
            self.socket_path = socket_path
            self.closed = 0

        def start(self) -> None:
            self.socket_path.write_text("socket")

        def close(self) -> None:
            self.closed += 1

    monkeypatch.setattr("vs_runtime._skypilot_environment.SkyPilotBridge", FakeBridge)
    backend = FakeBackend()
    environment = build_run_environment(
        make_run_environment_spec(
            use_skypilot=True,
            cluster_profile="gpu",
            cluster_profiles_file=profiles,
            resources=resources,
        )
    )

    session = _open(
        environment,
        _request(
            tmp_path,
            backend,
            accuracy_command="python checker.py ${PROJECT_ROOT}/candidate.json",
            benchmark_command="python benchmark.py",
            benchmark_output_argument="--output-json",
            state_namespace=MagicMock(),
        ),
    )

    kind, kwargs = backend.calls[0]
    assert kind is SandboxKind.DOCKER
    assert kwargs["attach_accelerator"] is False
    # The local editor container starts from the same kind of pushed agent
    # image the plain Docker path builds, and installs nothing at start; this
    # is unrelated to the accelerator job's own `image_id`, which stays the
    # operator-declared `remote_runtime_image` from the cluster profile.
    assert fake_agent_image[-1]["base_image"] == backend.image
    assert fake_ensure_pushed == ["sha256:" + "a" * 64]
    assert kwargs["container_image"] == _PUSHED_DIGEST
    assert "extra_init_commands" not in kwargs
    mounts = _as_mount_tuples(kwargs["resources"])
    assert any(target == "/opt/vibesys-skypilot/bridge.sock" for _, target, _ in mounts)
    assert any(target == "/opt/vibesys-skypilot-evaluator.py" for _, target, _ in mounts)
    assert all(".ssh" not in source and ".sky" not in source for source, _, _ in mounts)
    assert captures["commands"] == {
        "accuracy": ("python", "checker.py", "./candidate.json"),
        "benchmark": ("python", "benchmark.py"),
    }
    assert captures["benchmark_output_argument"] == "--output-json"
    assert session.view.paths.accuracy_command is not None
    assert session.view.paths.accuracy_command.endswith(" accuracy")
    assert session.view.paths.benchmark_command is not None
    assert session.view.paths.benchmark_command.endswith(" benchmark")
    assert session.view.profile_execution == "remote"
    assert session.view.supports_parallel_candidate_evaluation is False

    session.close()
    session.close()
    backend.sandbox.stop.assert_called_once()
    assert isinstance(session, _SkyPilotRunEnvironmentSession)
    bridge = session.bridge
    assert isinstance(bridge, FakeBridge)
    assert bridge.closed == 1


def test_skypilot_environment_installs_evaluator_tools_in_remote_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profiles = tmp_path / "clusters.toml"
    profiles.write_text(
        """schema_version = 1
[profiles.gpu]
runner = "skypilot"
infra = "aws"
accelerator_backend = "cuda"
accelerator_type = "H100"
accelerators_per_node = 1
remote_artifact_root = "/remote/vibesys"
"""
    )
    captures: dict[str, object] = {}

    class FakeBridge:
        def __init__(self, *, socket_path: Path, **kwargs: object) -> None:
            captures.update(kwargs)
            captures["socket_path"] = socket_path
            self.socket_path = socket_path

        def start(self) -> None:
            self.socket_path.write_text("socket")

        def close(self) -> None:
            return

    monkeypatch.setattr("vs_runtime._skypilot_environment.SkyPilotBridge", FakeBridge)
    package = resolve_evaluator_package(
        EvaluatorPackageRequirement(
            name="vibesys-evaluator-request-factory",
            version="0.1.0",
        )
    )
    benchmark = shlex.join(
        package.command("request-factory-engine", "--trace", "trace.jsonl", "--dry-run")
    )
    backend = FakeBackend()
    environment = build_run_environment(
        make_run_environment_spec(
            use_skypilot=True,
            cluster_profile="gpu",
            cluster_profiles_file=profiles,
            resources=RunResourceRequest(
                nodes=1,
                accelerators_per_node=1,
                accelerator_backend="cuda",
            ),
        )
    )

    session = _open(
        environment,
        _request(
            tmp_path,
            backend,
            accuracy_command="true",
            benchmark_command=benchmark,
            evaluator_package_root=package.root,
            state_namespace=MagicMock(),
        ),
    )

    tool = package.metadata.tools["request-factory"]
    expected = (
        Path(".vibesys-evaluator-tools")
        / "request-factory"
        / tool_spec_digest(tool)
        / "bin"
        / "session_runner"
    )
    commands = captures["commands"]
    assert isinstance(commands, dict)
    assert commands["benchmark"][0] == str(expected)
    setup = captures["framework_setup_command"]
    assert isinstance(setup, str)
    assert "cargo" in setup
    assert ".vibesys-evaluator-tools" in setup
    assert "RUSTUP_HOME" in setup
    assert "CARGO_HOME" in setup
    assert "apt-get" not in setup
    assert "/root" not in setup
    assert setup.index("rm -rf") < setup.index("cargo install")
    for reserved in (".bin", ".pip", ".uv-cache"):
        assert reserved in setup.splitlines()[1]
    assert str(package.root) not in setup
    assert backend.calls[0][1]["lifecycle_hooks"] == []
    session.close()


def test_modal_environment_prompt_notes_cover_seeded_checkouts(tmp_path: Path) -> None:
    """Seeded starting-point checkouts live only in the editor container, so
    the runtime notes must tell the agent to bake them into the Modal image;
    unseeded runs must not mention checkouts at all."""

    backend = FakeBackend()
    env = build_run_environment(RunEnvironmentSpec("modal"))
    source = WorkspaceSource(
        name="vllm",
        repo="https://github.com/vllm-project/vllm",
        commit="d7de043d55d1dd629554467e23874097e1c48993",
        dest="vllm",
    )

    seeded = _open(
        env,
        _request(
            tmp_path,
            backend,
            agent_backend="cli",
            cli_provider="codex",
            seeded_workspace_paths=(source.dest,),
        ),
    )
    assert "seeded starting-point" not in seeded.view.prompt_notes.lower()
    notes = _modal_runtime_document(tmp_path)
    assert "`vllm/`" in notes
    assert "add_local_dir" in notes
    assert "copy=True" in notes

    unseeded_dir = tmp_path / "unseeded"
    unseeded_dir.mkdir()
    _open(env, _request(unseeded_dir, backend, agent_backend="cli", cli_provider="codex"))
    unseeded_notes = _modal_runtime_document(unseeded_dir)
    assert "add_local_dir('vllm'" not in unseeded_notes
    assert "seeded starting-point" not in unseeded_notes.lower()


def test_docker_modal_and_skypilot_build_the_same_kind_of_sandbox_from_one_resource_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Docker, Modal, and SkyPilot all put the agent in a ``SandboxKind.DOCKER``
    editor container built from the same resource list (#679): only GPU-bound
    work dispatches remotely (the candidate's own ``modal run`` entrypoint, or
    a SkyPilot job), the agent itself never runs in a ``ModalSandbox`` or any
    other remote sandbox kind.
    """
    home = tmp_path / "synthetic-home"
    auth_file = home / ".codex" / "auth.json"
    auth_file.parent.mkdir(parents=True)
    auth_file.write_text('{"synthetic": true}\n')
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))

    package = resolve_evaluator_package(
        EvaluatorPackageRequirement(name="vibesys-evaluator-queue", version="0.1.0")
    )

    views: dict[str, RunEnvironmentView] = {}

    def _open_environment_case(
        env_name: str, env: RunEnvironment, backend: FakeBackend, **overrides: object
    ) -> None:
        root = tmp_path / env_name
        root.mkdir()
        _add_linked_worktree(root / "project", root / "workspace")
        views[env_name] = _open(
            env,
            _request(
                root,
                backend,
                objective="Optimize the service.\n",
                evaluator_package_root=package.root,
                agent_backend="cli",
                cli_provider="codex",
                **overrides,
            ),
        ).view

    docker_backend = FakeBackend()
    _open_environment_case(
        "docker", build_run_environment(RunEnvironmentSpec("docker")), docker_backend
    )

    modal_backend = FakeBackend()
    _open_environment_case(
        "modal", build_run_environment(RunEnvironmentSpec("modal")), modal_backend
    )

    profiles = tmp_path / "clusters.toml"
    profiles.write_text(
        """schema_version = 1
[profiles.gpu]
runner = "skypilot"
infra = "slurm/example/gpu"
accelerator_backend = "rocm"
accelerator_type = "MI300A"
accelerators_per_node = 4
remote_artifact_root = "/remote/vibesys"
"""
    )

    class _FakeBridge:
        def __init__(self, *, socket_path: Path, **_kwargs: object) -> None:
            self.socket_path = socket_path

        def start(self) -> None:
            self.socket_path.write_text("socket")

        def close(self) -> None:
            pass

    monkeypatch.setattr("vs_runtime._skypilot_environment.SkyPilotBridge", _FakeBridge)
    skypilot_backend = FakeBackend()
    skypilot_env = build_run_environment(
        make_run_environment_spec(
            use_skypilot=True,
            cluster_profile="gpu",
            cluster_profiles_file=profiles,
            resources=RunResourceRequest(
                nodes=1, accelerators_per_node=4, accelerator_backend="rocm"
            ),
        )
    )
    _open_environment_case("skypilot", skypilot_env, skypilot_backend, state_namespace=MagicMock())

    backends = {"docker": docker_backend, "modal": modal_backend, "skypilot": skypilot_backend}

    # (a) One sandbox kind across all three environments.
    for env_name, backend in backends.items():
        assert backend.calls[0][0] is SandboxKind.DOCKER, env_name

    # (b) The common mount set declared by `container_mount_plan` — the
    # objective doc, the evaluator package, and the CLI auth/framework
    # mounts — carries identical access and agent_path everywhere.
    resources_by_env = {
        env_name: {r.agent_path: r for r in backend.calls[0][1]["resources"]}
        for env_name, backend in backends.items()
    }
    credential_path = "/home/agent/.codex/auth.json"
    # The login credential is the one common mount shared writable: a token
    # refresh in the container must reach the host login.
    common_access = {
        "/opt/vibesys-runtime/objective.md": HostResourceAccess.READ_ONLY,
        "/opt/vibesys-evaluator-package": HostResourceAccess.READ_ONLY,
        "/opt/vibesys": HostResourceAccess.READ_ONLY,
        credential_path: HostResourceAccess.READ_WRITE,
    }
    for agent_path, expected in common_access.items():
        by_env = {env_name: mounts[agent_path] for env_name, mounts in resources_by_env.items()}
        accesses = {resource.access for resource in by_env.values()}
        assert accesses == {expected}, (agent_path, by_env)

    # (d) The workspace is a linked Git worktree.
    _assert_worktree_git_is_read_only_at_its_host_path(tmp_path, backends)

    # What the agent is told follows what was mounted: every environment that mounts a
    # linked worktree's metadata read-only reports its Git as not writable.
    assert {name: view.agent_git_writable for name, view in views.items()} == dict.fromkeys(
        backends, False
    )

    # (c) Nothing outside the workspace-related mounts each plan legitimately
    # marks writable (SkyPilot's caller-state bridge, the shared login) is
    # READ_WRITE.
    legitimately_writable = {
        credential_path,
        "/opt/vibesys-skypilot/bridge.sock",
        "/opt/vibesys-skypilot/caller-state",
    }
    for env_name, mounts in resources_by_env.items():
        for agent_path, resource in mounts.items():
            if resource.access is HostResourceAccess.READ_WRITE:
                assert agent_path in legitimately_writable, (env_name, agent_path)


@pytest.mark.parametrize(
    "env",
    [
        pytest.param(unconfined_host_environment(), id="host"),
        pytest.param(build_run_environment(RunEnvironmentSpec("modal")), id="modal"),
    ],
)
def test_environments_without_a_sandbox_workspace_cannot_remove_children(
    tmp_path: Path, env: RunEnvironment
) -> None:

    assert env.remove_workspace_child(tmp_path, "child", backend=FakeBackend()) is False


def test_docker_repair_workspace_logs_launch_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = build_run_environment(RunEnvironmentSpec("docker"))
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))
    logs: list[str] = []

    env.repair_workspace(tmp_path, backend=FakeBackend(), log=logs.append)

    assert len(logs) == 1
    assert logs[0].startswith(f"[warn] chown failed for {tmp_path}:")
    assert "docker" in logs[0]


def test_skypilot_options_require_a_cluster_profile() -> None:
    for options in ({}, {"profile": ""}, {"profile": 5}):
        with pytest.raises(ValueError, match="non-empty cluster profile"):
            SkyPilotEnvironment.from_options(options)


def test_skypilot_open_requires_resources_and_a_state_namespace(tmp_path: Path) -> None:
    request = _request(tmp_path, FakeBackend())

    with pytest.raises(ValueError, match="requires portable run resources"):
        _open(SkyPilotEnvironment.from_options({"profile": "cluster"}), request)

    resources = RunResourceRequest(accelerators_per_node=1, accelerator_backend="cuda")
    with pytest.raises(ValueError, match="requires a machine-local state namespace"):
        _open(SkyPilotEnvironment.from_options({"profile": "cluster"}, resources), request)


def test_modal_open_requires_a_model_id_in_reference_metadata(tmp_path: Path) -> None:
    ref_dir = tmp_path / "ref"
    ref_dir.mkdir()
    (ref_dir / "meta.json").write_text(json.dumps({"revision": "main"}))
    env = build_run_environment(RunEnvironmentSpec("modal"))

    with pytest.raises(ValueError, match="missing required 'model_id' field"):
        _open(env, _request(tmp_path, FakeBackend(), ref_dir=ref_dir))


def test_modal_open_requires_a_model_id_in_draft_metadata(tmp_path: Path) -> None:
    ref_dir = tmp_path / "ref"
    ref_dir.mkdir()
    (ref_dir / "draft_meta.json").write_text("{}")
    env = build_run_environment(RunEnvironmentSpec("modal"))

    with pytest.raises(ValueError, match=r"draft_meta\.json at .* missing required 'model_id'"):
        _open(env, _request(tmp_path, FakeBackend(), ref_dir=ref_dir))


def test_remote_push_failure_names_the_backend_and_image() -> None:
    failing_push = MagicMock(side_effect=ImagePushError("registry refused"))

    with pytest.raises(
        ImagePushError,
        match=r"agent image sha256:abc in the registry for a Modal run: registry refused",
    ):
        _ensure_pushed_for_remote_backend(
            "sha256:abc", ensure_pushed=failing_push, backend_label="Modal"
        )
