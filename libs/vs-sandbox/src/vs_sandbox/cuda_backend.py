"""CUDA backend: NVIDIA GPU and nvcr.io PyTorch container."""

from __future__ import annotations

import json
import os
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, assert_never, cast

from vs_sandbox.compute_backends import (
    ComputeBackend,
    ContentionMonitor,
    SandboxKind,
    make_local_shell_sandbox,
)
from vs_sandbox.container_memory import ContainerMemoryCap
from vs_sandbox.gpu_monitor import (
    GpuContentionMonitor,
    GpuInfo,
    GpuTelemetry,
    NvidiaSmiTelemetry,
    pick_gpu,
)
from vs_sim.api import Threads, utc_datetime

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from vs_sandbox.docker_cli import DockerCli
    from vs_sandbox.docker_sandbox import DockerSandbox as DockerSandboxType
    from vs_sandbox.execution import CommandRunner
    from vs_sandbox.gpu_monitor import GpuContentionEvents
    from vs_sandbox.host_resources import HostResource
    from vs_sandbox.lifecycle import SandboxLifecycleHooks
    from vs_sandbox.local_shell import LocalShellRunner
    from vs_sim.api import Clock, CommandProbe, PipedProcessLauncher

# Default container image for the cuda backend.  Carries CUDA toolkit + PyTorch.
DEFAULT_IMAGE = "nvcr.io/nvidia/pytorch:25.04-py3"


class CudaAcceleratorUnavailableError(RuntimeError):
    """No NVIDIA GPU is usable on this host for the ``cuda`` backend.

    Raised before any image build or container start: nothing falls back to
    running the container without its accelerator.
    """

    @classmethod
    def no_gpu_detected(cls) -> CudaAcceleratorUnavailableError:
        """Describe a host where ``nvidia-smi`` reports no GPU, or is not installed."""
        return cls(
            "The 'cuda' backend needs an NVIDIA GPU and the NVIDIA Container Toolkit's "
            "Docker runtime, but `nvidia-smi` reports no GPU on this host."
        )


class CudaBackend:
    """CUDA / NVIDIA backend.

    Picks the least-loaded GPU via ``nvidia-smi``, pins it for the run, and
    bakes the right env (CUDA_VISIBLE_DEVICES + a CUDA-driver-matched PyTorch
    wheel index) into every sandbox it constructs.
    """

    name = ComputeBackend.CUDA

    def __init__(  # noqa: PLR0913  # lint-waiver: LW-692102 [PLR0913]; the backend's six collaborators (GPU telemetry, threads, process launcher, Docker CLI, command probe, contention events) are keyword-only seams on top of its three settings; bundling them in a holder object would only rename the same parameters.
        self,
        log_dir: Path,
        *,
        log: Callable[[str], None] | None = None,
        image: str | None = None,
        gpu_telemetry: GpuTelemetry | None = None,
        threads: Threads,
        launcher: PipedProcessLauncher,
        docker: DockerCli,
        probe: CommandProbe,
        clock: Clock,
        events: GpuContentionEvents | None = None,
        container_memory_cap: bool = True,
    ) -> None:
        """Configure CUDA execution with its log directory, image override and GPU telemetry.

        ``clock`` counts seconds since the epoch; it stamps each GPU selection in ``gpu.json``.
        """
        self._clock = clock
        self._probe = probe
        self._telemetry: GpuTelemetry = gpu_telemetry or NvidiaSmiTelemetry(probe=self._probe)
        self._threads = threads
        self._launcher = launcher
        self._docker = docker
        self._memory = ContainerMemoryCap(docker, enabled=container_memory_cap)
        self._events = events
        self.log_dir = Path(log_dir)
        self._lprint = log or print
        self.image = image or DEFAULT_IMAGE
        self.selected_device: GpuInfo | None = None
        self._monitor: GpuContentionMonitor | None = None
        # Sandboxes built so far, so maybe_rebalance can find them without
        # the caller having to thread them back in.
        # (kind, sandbox) tuples — kind is recorded at registration time so
        # ``reselect_device`` dispatches on the requested kind rather than on
        # the concrete sandbox class.
        self._sandboxes: list[tuple[SandboxKind, CommandRunner]] = []

    # -- ComputeBackendImpl protocol ---------------------------------------------

    def make_sandbox(  # noqa: PLR0913  # lint-waiver: LW-009056 [PLR0913]; the method must preserve the established ComputeBackendImpl construction contract.
        self,
        kind: SandboxKind,
        *,
        host_workspace: str,
        log_path: Path | str | None,
        bind_mounts: list[tuple[str, str, bool]] | None = None,
        extra_env: dict[str, str] | None = None,
        lifecycle_hooks: list[SandboxLifecycleHooks] | None = None,
        attach_accelerator: bool = True,
        ephemeral: bool = False,
        container_image: str | None = None,
        auth_files: list[tuple[str, str]] | None = None,
        resources: Sequence[HostResource] = (),
        docker_in_docker: bool = False,
        same_path_workspace: bool = False,
        run_id: str | None = None,
    ) -> CommandRunner:
        """Construct a sandbox configured for CUDA execution."""
        sandbox_api = import_module("vs_sandbox.api")
        docker_sandbox_class = sandbox_api.DockerSandbox

        bind_mounts = bind_mounts or []
        extra_env = extra_env or {}
        lifecycle_hooks = lifecycle_hooks or []

        # Pick a GPU lazily on first sandbox creation.
        if attach_accelerator and self.selected_device is None:
            self.selected_device = self._pick_device()

        env = self._build_env(
            extra_env,
            kind,
            attach_accelerator=attach_accelerator,
        )

        if kind is SandboxKind.LOCAL:
            sandbox = make_local_shell_sandbox(
                host_workspace=host_workspace,
                env=env,
                lifecycle_hooks=lifecycle_hooks,
                threads=self._threads,
                launcher=self._launcher,
            )
        elif kind is SandboxKind.DOCKER:
            sandbox = docker_sandbox_class(
                # A runaway process dies inside its container, not the host.
                memory_limit=self._memory.limit(),
                host_workspace=host_workspace,
                image=container_image or self.image,
                gpus=self._docker_gpu_spec() if attach_accelerator else None,
                bind_mounts=bind_mounts,
                resources=resources,
                env=env,
                log_path=log_path,
                auth_files=auth_files,
                lifecycle_hooks=lifecycle_hooks,
                docker=self._docker,
                threads=self._threads,
                docker_in_docker=docker_in_docker,
                same_path_workspace=same_path_workspace,
                run_id=run_id,
            )
        else:
            message = f"Unknown sandbox kind: {kind!r}"
            raise ValueError(message)

        if not ephemeral:
            self._sandboxes.append((kind, sandbox))
        return sandbox

    def ensure_accelerator_available(self) -> None:
        """Raise :class:`CudaAcceleratorUnavailableError` when no GPU is usable here.

        A pinned ``CUDA_VISIBLE_DEVICES`` is trusted, matching :meth:`_pick_device`'s own
        "user pinned GPU" exception; otherwise this reads the same ``nvidia-smi``
        telemetry :meth:`_pick_device` later selects a device from, so a host with no
        GPU fails here -- before any image build -- instead of at the first
        ``docker run --gpus`` call.
        """
        if not _gpu_usable(self._telemetry):
            raise CudaAcceleratorUnavailableError.no_gpu_detected()

    def make_monitor(self, log_dir: Path) -> ContentionMonitor | None:
        """Create a contention monitor when a CUDA device is selected."""
        if self.selected_device is None:
            return None
        self._monitor = GpuContentionMonitor(
            log_dir=log_dir,
            gpu_uuid=self.selected_device.uuid,
            telemetry=self._telemetry,
            threads=self._threads,
            clock=self._clock,
            events=self._events,
        )
        return self._monitor

    def reselect_device(self) -> None:
        """Re-pick the least-loaded GPU; restart any docker sandboxes affected.

        Each restarted sandbox re-runs its lifecycle hooks automatically as
        part of ``start()`` — callers don't need to replay anything.
        """
        if os.environ.get("CUDA_VISIBLE_DEVICES"):
            return  # user pinned GPU — respect it

        new_gpu = pick_gpu(self._telemetry.gpus())
        if new_gpu is None:
            return
        if self.selected_device and new_gpu.index == self.selected_device.index:
            return

        old_index = self.selected_device.index if self.selected_device else None
        self.selected_device = new_gpu
        self._lprint(
            f"[gpu] Re-selected GPU {new_gpu.index} ({new_gpu.name}): "
            f"{new_gpu.memory_free_mib} MiB free (was GPU {old_index})"
        )
        self._save_gpu_metadata(new_gpu)

        # Dispatch from the kind recorded when each backend-owned sandbox was
        # registered. Assertions preserve the concrete registration invariant
        # before the casts make the branch-specific operations type-check.
        for kind, sb in self._sandboxes:
            if kind is SandboxKind.DOCKER:
                sandbox_api = import_module("vs_sandbox.api")
                docker_sandbox_type = cast("type[DockerSandboxType]", sandbox_api.DockerSandbox)
                if not isinstance(sb, docker_sandbox_type):
                    raise AssertionError
                sb.restart_with_gpus(self._docker_gpu_spec())
            elif kind is SandboxKind.LOCAL:
                sandbox_api = import_module("vs_sandbox.api")
                local_sandbox_type = cast("type[LocalShellRunner]", sandbox_api.LocalShellRunner)
                if not isinstance(sb, local_sandbox_type):
                    raise AssertionError
                sb.env["CUDA_VISIBLE_DEVICES"] = str(new_gpu.index)
            else:
                assert_never(kind)

        # Restart the contention monitor on the new device.
        if self._monitor is not None:
            self._monitor.stop()
        self._monitor = GpuContentionMonitor(
            log_dir=self.log_dir,
            gpu_uuid=new_gpu.uuid,
            telemetry=self._telemetry,
            threads=self._threads,
            clock=self._clock,
            events=self._events,
        )
        self._monitor.start()

    # -- internal ----------------------------------------------------------

    def _pick_device(self) -> GpuInfo | None:
        cuda_visible = os.environ.get("CUDA_VISIBLE_DEVICES")
        if cuda_visible:
            self._lprint(f"[gpu] CUDA_VISIBLE_DEVICES={cuda_visible} set — skipping auto-selection")
            return None
        gpu = pick_gpu(self._telemetry.gpus())
        if gpu is None:
            self._lprint("[gpu] No GPUs detected — skipping GPU selection")
            return None
        self._lprint(
            f"[gpu] Selected GPU {gpu.index} ({gpu.name}): "
            f"{gpu.memory_free_mib} MiB free / {gpu.memory_total_mib} MiB total, "
            f"{gpu.utilization_pct}% utilisation"
        )
        self._save_gpu_metadata(gpu)
        return gpu

    def _build_env(
        self,
        extra: dict[str, str],
        kind: SandboxKind,
        *,
        attach_accelerator: bool = True,
    ) -> dict[str, str]:
        """Build env vars to set inside the sandbox.

        Composition order (last write wins):
          1. PyTorch wheel index, matched to the host's CUDA driver.
          2. ``CUDA_VISIBLE_DEVICES`` — the physical index for local sandboxes,
             but ``"0"`` for docker (where ``--gpus device=N`` already exposes
             the chosen GPU as device 0 inside the container).
          3. Caller's extras.
        """
        env: dict[str, str] = self._pytorch_index_env()
        if attach_accelerator and self.selected_device is not None:
            if kind is SandboxKind.DOCKER:
                env["CUDA_VISIBLE_DEVICES"] = "0"
            else:
                env["CUDA_VISIBLE_DEVICES"] = str(self.selected_device.index)
        env.update(extra)
        return env

    def _docker_gpu_spec(self) -> str:
        """Translate the selected device into a Docker --gpus spec."""
        if self.selected_device is None:
            return "all"
        return f"device={self.selected_device.index}"

    def _pytorch_index_env(self) -> dict[str, str]:
        """Return ``UV_EXTRA_INDEX_URL`` matched to the host's CUDA driver.

        ``uv add torch`` will pick a wheel from this index instead of the
        default PyPI one (which may target a newer CUDA than the driver).
        Empty dict if nvidia-smi is missing or the driver version is unknown.
        """
        result = self._probe.run(
            ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],
            timeout_seconds=10,
        )
        if result is None or result.returncode != 0:
            return {}

        driver_ver = result.stdout.strip().split("\n")[0]
        major = int(driver_ver.split(".")[0])
        cuda_tag_by_driver = {
            570: "cu128",
            565: "cu126",
            560: "cu124",
            555: "cu124",
            550: "cu121",
            545: "cu121",
            535: "cu121",
            525: "cu118",
        }
        cuda_tag = cuda_tag_by_driver.get(major)
        if cuda_tag is None:
            return {}
        return {"UV_EXTRA_INDEX_URL": f"https://download.pytorch.org/whl/{cuda_tag}"}

    def _save_gpu_metadata(self, gpu: GpuInfo) -> None:
        """Write GPU selection info to ``log_dir/gpu.json``."""
        all_gpus = self._telemetry.gpus()
        data = {
            "selected_gpu": _gpu_to_dict(gpu),
            "all_gpus_at_selection": [_gpu_to_dict(g) for g in all_gpus],
            "selected_at": utc_datetime(self._clock).isoformat(),
            "contention_detected": False,
            "contention_events": 0,
        }
        (self.log_dir / "gpu.json").write_text(json.dumps(data, indent=2))


def _gpu_to_dict(g: GpuInfo) -> dict[str, int | str]:
    return {
        "index": g.index,
        "uuid": g.uuid,
        "name": g.name,
        "memory_used_mib": g.memory_used_mib,
        "memory_total_mib": g.memory_total_mib,
        "memory_free_mib": g.memory_free_mib,
        "utilization_pct": g.utilization_pct,
    }


def cuda_accelerator_unavailable(probe: CommandProbe) -> str | None:
    """Why the ``cuda`` backend cannot run on this host, read through *probe*, or ``None``.

    The same decision :meth:`CudaBackend.ensure_accelerator_available` makes before a
    run builds its image, so startup validation agrees with the run.
    """
    if _gpu_usable(NvidiaSmiTelemetry(probe=probe)):
        return None
    return str(CudaAcceleratorUnavailableError.no_gpu_detected())


def _gpu_usable(telemetry: GpuTelemetry) -> bool:
    """A pinned ``CUDA_VISIBLE_DEVICES`` is trusted; otherwise ``nvidia-smi`` must list a GPU."""
    return bool(os.environ.get("CUDA_VISIBLE_DEVICES")) or bool(telemetry.gpus())
