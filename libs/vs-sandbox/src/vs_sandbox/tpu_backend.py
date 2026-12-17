"""TPU backend: Google Cloud TPU chips and a vLLM TPU container.

A Cloud TPU VM is neither CUDA nor Trainium:

* Each chip is exposed to userspace as a character device: ``/dev/accel<N>``
  on TPU v4, v5e and v5p, and a VFIO group ``/dev/vfio/<N>`` (plus the
  ``/dev/vfio/vfio`` container node) on v6e and later. They are forwarded
  into the container with ``docker --device``, not the NVIDIA-only ``--gpus``.
* The runtime is ``libtpu``, driven from JAX (and Pallas / Mosaic for custom
  kernels) or from PyTorch through vLLM's TPU platform. The default image is
  vLLM's published TPU release image, which carries vLLM, JAX, Pallas and
  ``libtpu``. Override it with ``--docker-image``.
* Profiling uses XProf traces captured from JAX or vLLM; nsys and NCU do not
  apply.

There is no per-chip auto-selection: libtpu claims every chip it can see, and
a workload narrows that with ``TPU_VISIBLE_CHIPS`` and the related
``TPU_*_BOUNDS`` variables if it wants fewer. We forward every chip the host
exposes and leave the choice to the workload, so ``selected_device`` stays
``None`` and ``reselect_device`` is a no-op (parity with Trainium).
"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING

from vs_sandbox.compute_backends import (
    ComputeBackend,
    ContentionMonitor,
    SandboxKind,
    make_local_shell_sandbox,
)
from vs_sandbox.container_memory import ContainerMemoryCap

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from vs_sandbox.accelerator_discovery import AcceleratorDiscovery
    from vs_sandbox.docker_cli import DockerCli
    from vs_sandbox.execution import CommandRunner
    from vs_sandbox.host_resources import HostResource
    from vs_sandbox.lifecycle import SandboxLifecycleHooks
    from vs_sim.api import Clock, PipedProcessLauncher, Threads

# vLLM's TPU release image: vLLM with its TPU platform, JAX, Pallas and libtpu.
# Pinned to a release tag, not ``latest`` or a nightly, so a run is repeatable.
DEFAULT_IMAGE = "vllm/vllm-tpu:v0.35.0"

# libtpu and XLA stage buffers through shared memory, and Docker's default
# 64 MB /dev/shm runs out compiling a real model. TPU VM hosts have ample RAM.
_DEFAULT_SHM_SIZE = "16g"

# Persistent XLA compile caches, bind-mounted from the host so compiles (often
# minutes for a served model's shape buckets) survive container restarts and
# carry across rounds, kept outside the /workspace project mount so the
# Git-tracked project does not grow with compiled executables.
_CACHE_CONTAINER_PATH = "/opt/tpu-compile-cache"
# Compiler temp/workdir (TMPDIR), host-mounted so intermediates stay off the
# container overlay.
_TMP_CONTAINER_PATH = "/opt/tpu-tmp"


class TpuBackend:
    """Google Cloud TPU backend (local or Docker; no Modal)."""

    name = ComputeBackend.TPU

    # lint-waiver: LW-731501 [PLR0913]; the registry's shared construction keywords plus discovery.
    # > Grouping them would only rename the keywords create_compute_backend passes every
    # > registered backend; dropping clock would make the registry branch on a backend.
    def __init__(  # noqa: PLR0913
        self,
        log_dir: Path,
        *,
        log: Callable[[str], None] | None = None,
        image: str | None = None,
        accelerator_discovery: AcceleratorDiscovery,
        docker: DockerCli,
        threads: Threads,
        launcher: PipedProcessLauncher,
        clock: Clock,
        events: object | None = None,
    ) -> None:
        """Configure TPU execution with its log directory and image override."""
        del clock  # nothing this backend records carries a timestamp
        del events  # TPU contention monitoring is not implemented yet
        self.log_dir = Path(log_dir)
        self._lprint = log or print
        self.image = image or DEFAULT_IMAGE
        self._docker = docker
        self._memory = ContainerMemoryCap(docker)
        self._threads = threads
        self._launcher = launcher
        # No per-chip selection; kept for protocol parity (read by run
        # resources for logging/pinning).
        self.selected_device = None
        self._devices = accelerator_discovery.discover_tpu().device_nodes
        if self._devices:
            self._lprint(
                f"[tpu] Forwarding {len(self._devices)} device(s): {', '.join(self._devices)}"
            )
        else:
            self._lprint(
                "[tpu] No /dev/accel* or /dev/vfio/* devices found on host — the "
                "container will start without an accelerator."
            )

    # -- ComputeBackendImpl protocol ---------------------------------------

    def make_sandbox(  # noqa: PLR0913  # lint-waiver: LW-011201 [PLR0913]; RunEnvironment dispatches this structural ComputeBackendImpl method with shared named sandbox options; changing it would break backend parity.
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
        """Create a local or TPU-enabled Docker sandbox."""
        # Deferred: importing DockerSandbox registers process-wide signal and
        # atexit handlers. Registration must stay side-effect free.
        docker_sandbox = import_module("vs_sandbox.api").DockerSandbox

        bind_mounts = list(bind_mounts or [])
        extra_env = dict(extra_env or {})
        lifecycle_hooks = lifecycle_hooks or []
        del ephemeral

        host_cache = self.log_dir / "tpu-compile-cache"
        host_tmp = self.log_dir / "tpu-tmp"

        if kind is SandboxKind.LOCAL:
            # The container cache and temp paths exist only because the Docker
            # branch bind-mounts them; /opt is read-only inside the agent
            # sandbox. Point both under the run's writable log directory.
            host_cache.mkdir(parents=True, exist_ok=True)
            host_tmp.mkdir(parents=True, exist_ok=True)
            local_env = _cache_env(cache_root=host_cache, tmp_root=host_tmp)
            local_env.update(extra_env)
            return make_local_shell_sandbox(
                host_workspace=host_workspace,
                env=local_env,
                lifecycle_hooks=lifecycle_hooks,
                threads=self._threads,
                launcher=self._launcher,
            )

        if kind is SandboxKind.DOCKER:
            host_cache.mkdir(parents=True, exist_ok=True)
            bind_mounts.append((str(host_cache), _CACHE_CONTAINER_PATH, False))
            host_tmp.mkdir(parents=True, exist_ok=True)
            bind_mounts.append((str(host_tmp), _TMP_CONTAINER_PATH, False))
            env = _cache_env(
                cache_root=Path(_CACHE_CONTAINER_PATH), tmp_root=Path(_TMP_CONTAINER_PATH)
            )
            env.update(extra_env)

            return docker_sandbox(
                # A runaway process dies inside its container, not the host.
                memory_limit=self._memory.limit(),
                host_workspace=host_workspace,
                image=container_image or self.image,
                gpus=None,  # TPU chips use --device, not --gpus
                devices=list(self._devices) if attach_accelerator else [],
                # vLLM's image ENTRYPOINT launches a model server; clear it so
                # the sandbox container idles and agent commands exec into it.
                entrypoint="",
                shm_size=_DEFAULT_SHM_SIZE,
                # Reclaim the overlay (compiled artifacts) whenever it stops.
                auto_remove=True,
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

        message = f"Unknown sandbox kind: {kind!r}"
        raise ValueError(message)

    def ensure_accelerator_available(self) -> None:
        """No-op: a host without TPU device nodes is logged at construction, not raised.

        As with Trainium, a TPU sandbox without device nodes still starts
        (CPU-only); see the constructor's warning.
        """
        return

    def make_monitor(self, log_dir: Path) -> ContentionMonitor | None:
        """Return no monitor until TPU contention handling is available."""
        del log_dir
        return None

    def reselect_device(self) -> None:
        """Do nothing because TPU chip reselection is not implemented."""
        return


def _cache_env(*, cache_root: Path, tmp_root: Path) -> dict[str, str]:
    """XLA compile-cache and temp locations under the persistent roots.

    JAX and vLLM's TPU platform each keep a persistent compilation cache that
    defaults to a path that dies with the container, so each is pointed under
    ``cache_root``.
    """
    return {
        # JAX's persistent compilation cache (Pallas kernels included).
        "JAX_COMPILATION_CACHE_DIR": str(cache_root / "jax"),
        # vLLM's TPU platform cache of compiled XLA graphs.
        "VLLM_XLA_CACHE_PATH": str(cache_root / "vllm-xla"),
        # Keep compiler temp files on the host mount, not the container overlay.
        "TMPDIR": str(tmp_root),
    }
