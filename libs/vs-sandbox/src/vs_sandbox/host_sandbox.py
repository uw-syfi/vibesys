"""Host-level filesystem confinement for agent CLI subprocesses.

VibeSys launches coding-agent CLIs (codex, claude, ...) with the provider's own
approval/sandbox bypass flags (``--dangerously-bypass-approvals-and-sandbox``,
``--dangerously-skip-permissions``) so they can run autonomously. On the host
execution path that leaves the spawned agent process able to read and write
anywhere the VibeSys user can, so a misbehaving agent can step outside the
canonical project root and reach sibling projects, unrelated repositories, or
host secrets. Prompt-only containment is not a security boundary (issue #149).

This module wraps the agent command in an OS confinement layer that exposes only:

* a read-only view of system/toolchain directories and the Python/agent
  runtimes needed to launch,
* resources supplied as typed :class:`~vs_sandbox.host_resources.HostResource`
  declarations (agent state, toolchains, model caches, MCP server code),
* read-write access to the canonical project root and a private ``/tmp``.

Everything else, including the project's *parent* and sibling projects, is
denied, so absolute-path traversal outside the project fails. Network is left
open so the agent can still reach its model provider.

Three host backends implement the same ``wrap(argv) -> argv`` contract,
selected by platform and, on Linux, by operator choice:

* **Linux, default** — :class:`HostSandbox`, a `bubblewrap <https://github.com/
  containers/bubblewrap>`_ (``bwrap``) mount namespace. Denied paths are simply
  absent from the namespace, so traversal fails with ``ENOENT``. This is the
  only backend that enforces the full :class:`ProjectPathPolicy`.
* **Linux, opt-in** — :class:`LandlockSandbox`, for hosts where bubblewrap
  cannot run because unprivileged user namespaces are blocked. It enforces the
  outer project boundary but not the nested read-only and hidden tiers, so it
  is never selected automatically.
* **macOS** — :class:`SeatbeltSandbox`, a Seatbelt (``sandbox-exec``) profile
  with ``(deny default)`` and an explicit read/write allowlist.

The confinement is enforced by default on supported hosts. It is a *host*-path
concern only: the Docker and Modal executors already run the agent inside an
externally managed sandbox, so those paths never build a sandbox here.

Operator controls (read from the agent's environment):

``VIBESYS_AGENT_SANDBOX``
    ``0``/``false``/``off``/``no`` request no host confinement. They take
    effect only when the caller does not set ``require_enforcement``; VibeSys
    runs on the host always do, so there they raise
    :class:`SandboxUnavailableError`. Disabling is logged loudly. On Linux the
    variable also selects the mechanism: ``auto`` (default) and ``bwrap``
    require bubblewrap, while ``landlock`` opts in to the weaker
    :class:`LandlockSandbox`. An unrecognized value is rejected rather than
    treated as the default.

Resource discovery and policy are deliberately outside this module. The caller
passes declarations through the public resource SDK; this consumer only
validates them and implements their requested access.
"""

from __future__ import annotations

import enum
import os
import posixpath
import shutil
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, ClassVar

from vs_sandbox import landlock
from vs_sandbox.host_resource_importer import prepare_host_resource_imports
from vs_sandbox.linked_worktree import linked_worktree_git_paths
from vs_sandbox.operator_root import exposed_grant, exposure_message, operator_root
from vs_sandbox.project_paths import ProjectPathPolicy
from vs_sim.api import SubprocessProbe

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from vs_sandbox.host_resources import HostResource
    from vs_sim.api import CommandProbe
DISABLE_ENV = "VIBESYS_AGENT_SANDBOX"
#: Set to ``none`` in the environment a sandbox is built with to withhold the
#: host's accelerator device nodes, as when GPU work runs only in Slurm jobs.
GPU_DEVICES_ENV = "VIBESYS_AGENT_SANDBOX_GPUS"

_DISABLED_VALUES = frozenset({"0", "false", "off", "no"})


class LinuxBackend(enum.StrEnum):
    """Which Linux confinement mechanism ``VIBESYS_AGENT_SANDBOX`` selects.

    The same variable that disables confinement also chooses the mechanism, so
    operators have one knob rather than two that can disagree.
    """

    #: Default. Bubblewrap only; fail closed if it is missing or unusable.
    AUTO = "auto"
    #: Bubblewrap, stated explicitly. Identical to :attr:`AUTO` today, but says
    #: so, and keeps saying so if the default ever changes.
    BWRAP = "bwrap"
    #: Landlock. Opt-in because it cannot enforce the nested project policy;
    #: see :class:`LandlockSandbox` for exactly what it drops.
    LANDLOCK = "landlock"


class SandboxUnavailableError(RuntimeError):
    """Raised when a caller requires host confinement but none is available."""


@dataclass(frozen=True)
class _BuildOptions:
    """Validated shared inputs passed to an OS-specific sandbox builder."""

    env: dict[str, str]
    resources: tuple[HostResource, ...]
    log: Callable[[str], None]
    project_path_policy: ProjectPathPolicy
    require_enforcement: bool
    probe: CommandProbe


# Read-only system/toolchain roots exposed inside the Linux namespace. Bound
# with ``--ro-bind-try`` so a root that does not exist on a given host is
# skipped rather than aborting the launch.
_SYSTEM_READ_ROOTS: tuple[str, ...] = (
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/lib32",
    "/etc",
    "/opt",
    "/run/systemd/resolve",  # DNS via systemd-resolved
    # Accelerator runtimes discover devices through sysfs before they ever
    # touch the device node: without it the AWS Neuron runtime aborts in
    # ``nrt_init`` and ``neuron-ls`` exits fatal, and CUDA's device query
    # fails the same way. Read-only, so it exposes topology, not control.
    "/sys",
)

# Writable scratch and device roots for the Landlock backend. Bubblewrap gets
# these for free from ``--dev``/``--tmpfs``; Landlock cannot mount, so they are
# granted in place and the host's ``/tmp`` is shared rather than private.
# Discretionary permissions still apply on top, so granting ``/proc`` and
# ``/dev`` does not hand the agent anything its uid could not already reach.
_LINUX_SCRATCH_WRITE_ROOTS: tuple[str, ...] = (
    "/dev",
    "/proc",
    "/tmp",  # noqa: S108  # lint-waiver: LW-010105 [S108]; the Landlock backend must grant the host scratch tree because it cannot provide a private tmp mount.
    "/var/tmp",  # noqa: S108  # lint-waiver: LW-010106 [S108]; the Landlock backend must grant the host scratch tree because it cannot provide a private tmp mount.
)


# Read-only system roots the macOS dynamic linker and command-line tools need to
# launch anything at all. Kept deliberately broad on the *system* side (dyld,
# frameworks, config) while the project's parent and siblings stay denied
# by ``(deny default)``.
_MACOS_SYSTEM_READ_ROOTS: tuple[str, ...] = (
    "/usr",
    "/bin",
    "/sbin",
    "/System",
    # The dyld shared cache lives under the Preboot Cryptexes tree on
    # Apple Silicon; without read access here every dynamically linked binary
    # (including /bin/sh) aborts during dyld startup under (deny default).
    "/System/Volumes/Preboot/Cryptexes",
    "/Library",
    "/private/var/db",  # dyld cache, timezone, and other launch-time state
    "/private/etc",
    "/etc",
    "/dev",
    "/Applications",  # some agent CLIs ship here
)


_PRIVATE_TMP = "/tmp"  # noqa: S108  # lint-waiver: LW-010107 [S108]; bubblewrap creates this private namespace tmpfs for the sandbox.
_TEMP_ENV_NAMES = ("TMPDIR", "TMP", "TEMP")


def system_read_roots() -> tuple[str, ...]:
    """Return the system directories a confined job sees on this host, read-only."""
    return _MACOS_SYSTEM_READ_ROOTS if sys.platform == "darwin" else _SYSTEM_READ_ROOTS


def _is_disabled(env: dict[str, str]) -> bool:
    return env.get(DISABLE_ENV, "").strip().lower() in _DISABLED_VALUES


@dataclass(frozen=True)
class WorkspaceSandbox(ABC):
    """A host confinement policy for a single canonical project.

    Every backend is built by :func:`build` from the same inputs: the project
    plus the read/write allowlists computed from resource declarations. They
    expose the same ``wrap(argv) -> argv`` contract consumed at the process
    launch chokepoint, and differ in the OS mechanism they emit:
    :class:`HostSandbox` a bubblewrap namespace, :class:`SeatbeltSandbox` a
    ``sandbox-exec`` profile, :class:`LandlockSandbox` a Landlock ruleset.

    The mechanisms are not equally strong. Only :class:`HostSandbox` enforces
    every tier of :attr:`project_path_policy`; the others document what they
    cannot express, so callers must not assume the contract is fully enforced
    just because a sandbox was returned.
    """

    workspace: Path
    read_paths: tuple[Path, ...] = ()
    write_paths: tuple[Path, ...] = ()
    project_path_policy: ProjectPathPolicy = field(default_factory=ProjectPathPolicy)
    #: The environment :func:`build` was called with, or ``None`` when the
    #: sandbox was constructed directly. Named apart from the public ``env``
    #: property below so the two do not collide on a frozen dataclass.
    build_env: Mapping[str, str] | None = None
    #: The operator's runtime root (:mod:`vs_sandbox.operator_root`), which the agent
    #: must never reach: it holds the key to the run's control socket. A backend that
    #: can only grant refuses to construct a view that overlaps it; Seatbelt denies it.
    operator_root: Path = field(default_factory=operator_root, kw_only=True)
    #: Whether this confinement keeps the agent from the operator's pathname sockets, the
    #: runtime root and the operator key, and no more than that: the agent can neither read
    #: the runtime root (where the key and every run's control socket live) nor connect to
    #: a pathname Unix socket outside its view, such as the run's control socket, the
    #: user's D-Bus (``$XDG_RUNTIME_DIR/bus``, which runs any command through
    #: ``systemd-run --user``) or the Docker daemon (``/var/run/docker.sock``). Bubblewrap
    #: and Docker build a view without those paths, so they claim it. Landlock has no right
    #: covering ``connect`` on a pathname socket and Seatbelt's profile allows
    #: ``network*``, so neither does.
    #:
    #: It does not cover the network namespace. Bubblewrap shares the host's, so abstract
    #: Unix sockets (such as a ``dbus-launch`` bus at ``unix:abstract=``) and services on
    #: host loopback TCP (such as a Docker daemon on ``127.0.0.1:2375``) stay reachable
    #: under it; a Docker container has its own network namespace, so neither is.
    #: The backend declarations and runtime-root grant checks are covered by
    #: ``libs/vs-sandbox/tests/test_operator_root.py``; network reachability is
    #: not exercised by those deterministic tests.
    claims_operator_control_boundary: ClassVar[bool]

    def _refuse_operator_root(self, backend: str, granted: Iterable[Path | str]) -> None:
        """Raise ``SandboxUnavailableError`` if any of ``granted`` reaches the operator root."""
        grant = exposed_grant(self.operator_root, granted)
        if grant is not None:
            raise SandboxUnavailableError(exposure_message(backend, self.operator_root, grant))

    @abstractmethod
    def wrap(self, argv: list[str], cwd: Path | str | None = None) -> list[str]:
        """Return *argv* rewritten to run confined to :attr:`workspace`.

        *cwd* is accepted for parity with a container sandbox, whose single
        instance serves every workspace's turns and so needs telling which
        one a given command belongs to. A host sandbox confines to exactly
        one workspace already (:attr:`workspace`) and ignores the argument.
        """

    def agent_path(self, host_path: Path | str) -> str:
        """Return the path the confined process sees for *host_path*.

        Host backends run the agent directly against the host filesystem, so
        the confined process sees exactly the path the host does; there is no
        remapping table to consult. Only a container backend (Docker) presents
        a resource at a different path than its host location, and overrides
        this method to look it up. The result is a normalised string: distinct
        separators collapse and redundant ``.`` segments drop, but the path is
        not resolved or made absolute.
        """
        return str(Path(host_path))

    @property
    def env(self) -> Mapping[str, str]:
        """Return the environment variables the confined process runs with.

        This is :attr:`build_env`, the environment :func:`build` was given,
        falling back to the current process's own environment when the
        sandbox was constructed directly. Either way, HOME and PATH are
        guaranteed to be present: whichever of the two is missing from the
        chosen source is filled in from ``os.environ``, so a launched agent
        CLI can always resolve its own binaries and home-relative config.
        """
        base = self.build_env if self.build_env is not None else os.environ
        if "HOME" in base and "PATH" in base:
            return base
        return {**os.environ, **base}


@dataclass(frozen=True)
class HostSandbox(WorkspaceSandbox):
    """A bubblewrap confinement policy for a single canonical project."""

    bwrap_path: str = field(kw_only=True)
    system_read_roots: tuple[str, ...] = _SYSTEM_READ_ROOTS
    gpu_device_nodes: tuple[Path, ...] = field(default_factory=tuple)
    #: Absolute scratch directories the host's own startup files point
    #: ``TMPDIR``/``TMP``/``TEMP`` at (see :func:`_host_temp_dirs`). Each gets a
    #: private writable tmpfs in the namespace, next to ``/tmp``.
    temp_dirs: tuple[str, ...] = ()

    #: The namespace binds neither the runtime root nor a pathname socket outside the
    #: view. It shares the host's network namespace, so abstract sockets and loopback
    #: TCP stay reachable (see :attr:`WorkspaceSandbox.claims_operator_control_boundary`).
    claims_operator_control_boundary: ClassVar[bool] = True

    def __post_init__(self) -> None:
        """Refuse a namespace that would bind the operator's runtime root."""
        self._refuse_exposed_root()

    def _refuse_exposed_root(self) -> None:
        """Raise ``SandboxUnavailableError`` if any bind would reach the operator's root.

        Run when the sandbox is built and again by every :meth:`wrap`, which binds the
        paths as they resolve then: a granted symlink retargeted into the root since
        construction is caught there.
        """
        self._refuse_operator_root(
            "bubblewrap",
            (
                *self.system_read_roots,
                *self.read_paths,
                *self.write_paths,
                *self.gpu_device_nodes,
                self.workspace,
            ),
        )

    def _temp_dir_mounts(self) -> list[str]:
        """Return the ``--tmpfs`` arguments for the host's scratch paths.

        A login shell inside the job re-runs the host's startup files, which may
        reset TMPDIR to a host scratch path (``/raid/tmp``) after the ``--setenv``
        below. Whatever the shell picks must be writable, so every such path is
        also a private tmpfs; the variables then work whoever sets them.
        """
        mounts: list[str] = []
        for temp_dir in self.temp_dirs:
            if temp_dir != _PRIVATE_TMP:
                mounts += ["--tmpfs", temp_dir]
        return mounts

    def _resource_mount_points(self) -> tuple[list[Path], list[Path]]:
        """Return where the read and write resources are bound, in bind order.

        Each resource's mount point is chosen against the trees bound before it
        (the system roots, then the earlier resources), the order :meth:`wrap`
        emits them in.
        """
        mounts = [Path(root) for root in self.system_read_roots]
        read_points: list[Path] = []
        write_points: list[Path] = []
        for paths, points in ((self.read_paths, read_points), (self.write_paths, write_points)):
            for path in paths:
                points.append(_mount_point(path, mounts))
                mounts.append(points[-1])
        return read_points, write_points

    def wrap(self, argv: list[str], cwd: Path | str | None = None) -> list[str]:
        """Return *argv* wrapped so it runs inside the confinement namespace.

        *cwd* is part of the shared ``wrap`` signature but unused: this
        backend always confines to :attr:`workspace`.
        """
        del cwd
        self._refuse_exposed_root()
        ws = str(self.workspace.resolve())
        project_paths = self.project_path_policy.resolve(self.workspace)
        cmd: list[str] = [
            self.bwrap_path,
            "--die-with-parent",
            "--unshare-user",
            "--unshare-ipc",
            "--unshare-pid",
            "--unshare-uts",
            "--unshare-cgroup-try",
            # Network is intentionally shared: the agent must reach its model
            # provider. Filesystem confinement is what blocks the escape.
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            _PRIVATE_TMP,
        ]
        cmd += self._temp_dir_mounts()
        # The inherited TMPDIR names a host path (a node-local scratch disk, say)
        # that does not exist in the namespace, so tools that need scratch space
        # (Nsight Compute, compilers) fail. Point every convention at the
        # private tmpfs; it vanishes with the namespace when the job ends.
        for name in _TEMP_ENV_NAMES:
            cmd += ["--setenv", name, _PRIVATE_TMP]
        read_points, write_points = self._resource_mount_points()
        # Leaf config mounts such as ~/.codex/auth.json need their destination
        # parents to exist in bubblewrap's otherwise-empty /home tree. These
        # directories are ephemeral inside the namespace; only the explicitly
        # bound files below are sourced from the host.
        parent_dirs = {
            parent
            for path in (*read_points, *write_points)
            if not path.is_dir()
            for parent in path.parents
            if parent != Path("/")
        }
        for parent in sorted(parent_dirs, key=lambda path: len(path.parts)):
            cmd += ["--dir", str(parent)]
        for root in self.system_read_roots:
            cmd += ["--ro-bind-try", root, root]
        for path in read_points:
            cmd += ["--ro-bind-try", str(path), str(path)]
        for node in self.gpu_device_nodes:
            cmd += ["--dev-bind-try", str(node), str(node)]
        for path in write_points:
            cmd += ["--bind-try", str(path), str(path)]
        # The project bind wins over imported host resources. Nested project
        # restrictions are then overlaid in increasing strength: read-only
        # paths first, hidden masks last.
        cmd += ["--bind", ws, ws]
        for path in project_paths.read_only_paths:
            cmd += ["--ro-bind", str(path.path), str(path.path)]
        for path in project_paths.hidden_paths:
            if path.is_directory:
                cmd += ["--tmpfs", str(path.path)]
            else:
                cmd += ["--ro-bind", "/dev/null", str(path.path)]
        cmd += ["--chdir", ws, "--"]
        cmd += argv
        return cmd


def _mount_point(path: Path, mounts: Iterable[Path]) -> Path:
    """Return where bubblewrap can bind *path*: at *path*, or where it resolves.

    Bubblewrap creates a bind's mount point by walking its destination inside the
    new root, where every tree bound earlier (*mounts*) shows the host's entries,
    symlinks included. It resolves a symlink met there against its setup root, not
    the new root, so an absolute target (``/usr/local/cuda-12 ->
    /etc/alternatives/cuda-12``) does not resolve and the launch fails with
    ``Can't mkdir``. A path whose walk meets a symlink inside an earlier mount is
    bound at its resolved path instead, which holds no symlink; its own name
    reaches that mount through the links wherever the namespace shows each of
    them, as it shows ``/etc/alternatives``. Any other path is bound under its own
    name, so a path that is itself a symlink outside every mount still shows there
    as what it points to.
    """
    for mount in mounts:
        if mount not in path.parents:
            continue
        current = mount
        for part in path.relative_to(mount).parts:
            current /= part
            if current.is_symlink():
                return path.resolve()
    return path


def _gpu_device_nodes() -> list[Path]:
    """Accelerator character devices to pass through.

    ``--dev`` mounts a minimal devtmpfs that omits every accelerator node, so
    anything the agent must reach to exercise its own code has to be bound back
    explicitly. That covers NVIDIA GPUs, DRI render nodes, AWS Neuron devices
    for the Trainium backend's local (non-Docker) path, and Cloud TPU chips
    (``accel*``, and the ``vfio`` directory on v6e and later) for the TPU
    backend's.
    """
    dev = Path("/dev")
    if not dev.exists():
        return []
    nodes: list[Path] = []
    for pattern in ("nvidia*", "nvidia-uvm*", "nvidia-caps", "neuron*", "accel*", "vfio"):
        nodes.extend(sorted(dev.glob(pattern)))
    # ``/dev/dri`` (render nodes) for non-NVIDIA / integrated GPUs.
    dri = dev / "dri"
    if dri.exists():
        nodes.append(dri)
    return nodes


@dataclass(frozen=True)
class LandlockSandbox(WorkspaceSandbox):
    """A Linux Landlock policy for a canonical project, for hosts without bwrap.

    Landlock needs neither root nor an unprivileged user namespace, so it is
    the only host confinement left when ``CLONE_NEWUSER`` is denied (Ubuntu's
    ``kernel.apparmor_restrict_unprivileged_userns``, most commonly). It is
    strictly weaker than :class:`HostSandbox` and is never selected
    automatically; the operator opts in with ``VIBESYS_AGENT_SANDBOX=landlock``.

    **Enforced.** The outer boundary, which is the escape from issue #149: the
    project is read-write, declared host resources get their declared access,
    system roots are read-only, and every other host path is denied for both
    read and write. The project's parent and siblings are unreachable.

    **Not enforced**, because Landlock rules only ever add rights and so cannot
    carve a restriction out of a granted tree (see :mod:`vs_sandbox.landlock`):

    * ``ProjectPathPolicy.read_only_paths`` — the agent may modify ``.git``,
      ``.vibesys``, and task inputs. VibeSys's accuracy gate independently
      diffs those paths against a trusted baseline and fails the round, so this
      is downgraded from prevention to detection rather than lost outright.
    * ``ProjectPathPolicy.hidden_paths`` — the agent may read ``agent.toml``,
      root ``.env*``, ``.vibesys/state/local``, and the run's record below
      ``.vibesys/state/runs``, which it may also change. Keep provider credentials
      out of the project directory on such a host, and do not rely on role
      separation there.

    Residual channels, all verified by probing a live ruleset:

    * ``/tmp`` and ``/var/tmp`` are the host's rather than a private tmpfs, so
      scratch files are visible to other users of a shared machine.
    * No PID namespace is unshared, so ``/proc/<pid>/cmdline`` of other
      processes owned by the same user stays readable. Their ``environ``,
      ``cwd``, and ``fd`` targets do not: those need ptrace-level access, and
      reads through the ``/proc`` magic links resolve to the real path and are
      denied by the rules.
    * Network is open, as it is under bubblewrap, so anything readable is also
      exfiltratable and cloud instance-metadata endpoints are reachable.

    On ABI 6 and later, signals and abstract unix sockets are scoped, which
    closes two routes to making an unconfined process act on the agent's
    behalf. Bubblewrap blocks the first with ``--unshare-pid`` and leaves the
    second open, so scoping puts this backend slightly ahead there.
    """

    system_read_roots: tuple[str, ...] = _SYSTEM_READ_ROOTS
    scratch_write_roots: tuple[str, ...] = _LINUX_SCRATCH_WRITE_ROOTS

    claims_operator_control_boundary: ClassVar[bool] = False

    def __post_init__(self) -> None:
        """Refuse a ruleset that would grant the operator's runtime root."""
        self._refuse_exposed_root()

    def _refuse_exposed_root(self) -> None:
        """Raise ``SandboxUnavailableError`` if any grant would reach the operator's root.

        Landlock rules only add rights, so a granted tree that contains the root (``/tmp``
        does, when ``XDG_RUNTIME_DIR`` is unset and the root falls back to
        ``/tmp/vibesys-<uid>``) cannot be narrowed to leave it out. Run when the sandbox
        is built and again by every :meth:`policy`, which grants the paths as they resolve
        then: a granted symlink retargeted into the root since construction is caught
        there.
        """
        self._refuse_operator_root(
            "Landlock",
            (
                *self.system_read_roots,
                *self.read_paths,
                *self.scratch_write_roots,
                *self.write_paths,
                self.workspace,
            ),
        )

    def unenforced_policy(self) -> tuple[str, ...]:
        """Return human-readable policy tiers this backend cannot enforce."""
        policy = self.project_path_policy
        unenforced: list[str] = []
        if policy.read_only_paths:
            unenforced.append(
                "read-only paths remain writable: "
                + ", ".join(str(path) for path in policy.read_only_paths)
            )
        if policy.hidden_paths:
            unenforced.append(
                "hidden paths remain readable: "
                + ", ".join(str(path) for path in policy.hidden_paths)
            )
        return tuple(unenforced)

    def policy(self) -> landlock.LandlockPolicy:
        """Return the Landlock ruleset this policy compiles to.

        Raises:
            SandboxUnavailableError: If a tree that must be granted write
                access contains the project. Because rules only add rights,
                such a grant reaches the project too and there is no way to
                take it back, so the run must not proceed believing itself
                confined.
        """
        self._refuse_exposed_root()
        workspace = self.workspace.resolve()
        write_roots = (
            *(Path(root) for root in self.scratch_write_roots),
            *self.write_paths,
        )
        for root in write_roots:
            resolved = root.resolve()
            if resolved == workspace or resolved in workspace.parents:
                message = (
                    f"project {workspace} sits inside {resolved}, which the Landlock "
                    "backend must grant write access to. Landlock rules cannot subtract, "
                    "so the project would be effectively unconfined. Move the project "
                    "outside that tree, or use bubblewrap or the default Docker environment."
                )
                raise SandboxUnavailableError(message)
        return landlock.policy_for(
            read_paths=(
                *(Path(root) for root in self.system_read_roots),
                *self.read_paths,
            ),
            # The project is granted last for readability only; Landlock unions
            # overlapping grants, so order carries no meaning.
            write_paths=(*write_roots, workspace),
            chdir=workspace,
        )

    def wrap(self, argv: list[str], cwd: Path | str | None = None) -> list[str]:
        """Return *argv* wrapped so it runs under this Landlock ruleset.

        *cwd* is part of the shared ``wrap`` signature but unused: this
        backend always confines to :attr:`workspace`.
        """
        del cwd
        return [
            sys.executable,
            "-m",
            landlock.__name__,
            "--policy",
            self.policy().model_dump_json(),
            "--",
            *argv,
        ]


def _sbpl_string(value: str) -> str:
    """Quote *value* as a Seatbelt Profile Language (SBPL) string literal.

    SBPL string literals are double-quoted with backslash escaping, so a path
    containing a quote, backslash, or other special character is embedded safely
    rather than breaking the profile (or letting an attacker-controlled path
    inject profile syntax).
    """
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


@dataclass(frozen=True)
class SeatbeltSandbox(WorkspaceSandbox):
    """A macOS Seatbelt (``sandbox-exec``) policy for a canonical project.

    macOS confinement follows the model that Codex's own Seatbelt sandbox uses,
    because it is the one that reliably launches Apple-Silicon toolchains:
    **reads are allowed broadly** (a ``(deny default)`` read policy makes dyld
    and code-signing abort every dynamically linked binary), while **writes are
    denied by default** and permitted only on the project, the agent's config
    dirs, and ``/tmp``. On top of that, the project's nearest ancestor trees are
    explicitly denied for both read and write, with the project itself carved
    back out. That blocks the concrete escape from issue #149 (discovering or
    using a sibling project) and all writes outside the project.

    This is a weaker guarantee than the Linux bubblewrap backend, which hides the
    entire host outside the project: on macOS, reads of unrelated host files
    outside the denied ancestor trees are still permitted. Use the default Docker run environment on macOS
    if full read-confinement is required.
    """

    sandbox_exec_path: str = field(kw_only=True)
    system_read_roots: tuple[str, ...] = _MACOS_SYSTEM_READ_ROOTS

    #: The profile allows ``network*``, so a pathname socket outside the view (Docker
    #: Desktop's, say) stays reachable. By analogy with Landlock; not probed on macOS.
    claims_operator_control_boundary: ClassVar[bool] = False

    def blind_roots(self) -> list[Path]:
        """Project ancestor directories to deny for sibling isolation.

        Returns the project's parent and grandparent, skipping the filesystem
        root and system locations so the deny can never blind the toolchain.
        """
        roots: list[Path] = []
        for anc in list(self.workspace.parents)[:2]:
            if anc == anc.parent:  # filesystem root
                continue
            s = str(anc)
            if any(s == r or s.startswith(r + "/") for r in self.system_read_roots):
                continue
            roots.append(anc)
        return roots

    def profile(self) -> str:
        """Render the SBPL profile text for this policy."""
        workspace = self.workspace.resolve()
        project_paths = self.project_path_policy.resolve(workspace)
        ws = _sbpl_string(str(workspace))
        lines = [
            "(version 1)",
            "(deny default)",
            # Launching, threading, and the basic services a CLI needs.
            "(allow process-exec*)",
            "(allow process-fork)",
            # Map code-signed executable pages — without this, Apple-Silicon code
            # signing aborts every dynamically linked binary (dyld) at startup.
            "(allow file-map-executable)",
            "(allow signal (target self))",
            "(allow sysctl-read)",
            "(allow mach-lookup)",
            "(allow mach-per-user-lookup)",
            "(allow ipc-posix-shm)",
            "(allow system-socket)",
            "(allow iokit-open)",  # Metal / GPU access for benchmarks
            # Network stays open so the agent can reach its model provider.
            "(allow network*)",
            # Reads are allowed broadly so dyld/code-signing/toolchain work.
            "(allow file-read*)",
        ]

        # Writes are denied by default; permit them only on the project, the
        # agent's own config/auth dirs, scratch tmp, and device nodes (a process
        # must be able to write /dev/null, /dev/stdout, /dev/tty, ...).
        write_roots = [str(self.workspace)] + [str(p) for p in self.write_paths]
        write_roots += ["/private/tmp", "/private/var/tmp", "/dev"]
        lines.append("(allow file-write*")
        lines += [f"    (subpath {_sbpl_string(w)})" for w in write_roots]
        lines.append(")")

        # Blind nearby sibling projects by denying the project's ancestor
        # trees, then carve the project back out. The most-specific (last)
        # matching rule wins in SBPL, so project access survives the deny.
        blind = self.blind_roots()
        if blind:
            lines.append("(deny file-read* file-write*")
            lines += [f"    (subpath {_sbpl_string(str(r))})" for r in blind]
            lines.append(")")
            lines.append(f"(allow file-read* file-write* (subpath {ws}))")

        # The operator's runtime root holds the control socket's key; deny it after
        # every allow, so the last matching rule keeps it out of reach.
        lines.append(
            _seatbelt_path_rule(
                "deny file-read* file-write*", self.operator_root.resolve(), is_directory=True
            )
        )

        # Project restrictions come after every project allow. Hidden paths
        # deny both visibility and mutation; read-only paths deny mutation.
        for path in project_paths.read_only_paths:
            lines.append(
                _seatbelt_path_rule("deny file-write*", path.path, is_directory=path.is_directory)
            )
        for path in project_paths.hidden_paths:
            lines.append(
                _seatbelt_path_rule(
                    "deny file-read* file-write*",
                    path.path,
                    is_directory=path.is_directory,
                )
            )

        return "\n".join(lines) + "\n"

    def wrap(self, argv: list[str], cwd: Path | str | None = None) -> list[str]:
        """Return *argv* wrapped so it runs inside the Seatbelt profile.

        *cwd* is part of the shared ``wrap`` signature but unused: this
        backend always confines to :attr:`workspace`.
        """
        del cwd
        # ``-p`` takes the profile inline, keeping ``wrap`` pure (no temp files).
        # ``sandbox-exec`` runs the command from the caller's cwd, which the CLI
        # runner already sets to the workspace.
        return [self.sandbox_exec_path, "-p", self.profile(), *argv]


def _seatbelt_path_rule(
    operation: str,
    path: Path,
    *,
    is_directory: bool,
) -> str:
    """Render a path-specific deny for a resolved project path."""
    predicate = "subpath" if is_directory else "literal"
    value = _sbpl_string(str(path))
    return f"({operation} ({predicate} {value}))"


def _resource_paths(
    workspace: Path,
    log: Callable[[str], None],
    resources: Iterable[HostResource],
) -> tuple[list[Path], list[Path]]:
    """Prepare SDK declarations for an OS-specific import backend."""
    imports = prepare_host_resource_imports(workspace, resources, log=log)
    read_paths = [*imports.read_paths, *linked_worktree_git_paths(workspace)]
    return read_paths, list(imports.write_paths)


def _reject_agent_path_remap(resources: Iterable[HostResource]) -> None:
    """Fail fast when a declaration asks for a remap no host backend can do.

    Bubblewrap could remap a bind mount to a different destination inside the
    namespace, but Landlock and Seatbelt confine the process's own view of the
    filesystem and cannot remap anything at all, so the three host backends
    must agree: none of them honor :attr:`HostResource.agent_path`. Only a
    container backend (Docker) may present a resource at a path other than its
    host path.
    """
    for resource in resources:
        if resource.agent_path is None:
            continue
        host_path = str(resource.path)
        if resource.agent_path != host_path:
            message = (
                f"resource {resource.purpose!r} at {host_path} declares "
                f"agent_path={resource.agent_path!r}, but host backends "
                "(bubblewrap, Landlock, Seatbelt) cannot remap paths; set "
                "agent_path to the host path or leave it unset."
            )
            raise ValueError(message)


def build(  # noqa: PLR0913  # lint-waiver: LW-010194 [PLR0913]; Preserve build's named-argument contract because callers pass these independent settings directly.
    workspace: Path | str,
    *,
    env: dict[str, str],
    resources: Iterable[HostResource] = (),
    log: Callable[[str], None] | None = None,
    project_path_policy: ProjectPathPolicy | None = None,
    require_enforcement: bool = False,
    docker: WorkspaceSandbox | None = None,
    probe: CommandProbe | None = None,
) -> WorkspaceSandbox | None:
    """Build a host confinement policy for *workspace*, or ``None`` if not enforced.

    Dispatches to the Linux (bubblewrap) or macOS (Seatbelt) backend by platform.
    Returns ``None`` (and logs why) when confinement is disabled by the operator,
    when the host OS has no supported backend, or when the backend's tool
    (``bwrap`` / ``sandbox-exec``) is unavailable. In those cases the caller runs
    the agent unconfined, exactly as before this change — the sandbox can never
    *break* a run that used to work, it only ever adds a boundary. Set
    ``require_enforcement`` to fail closed with :class:`SandboxUnavailableError`
    instead. Omitting both new policy arguments preserves the legacy behavior.

    Pass *probe* to replace the real dry run that checks ``bwrap`` can create a
    namespace on this host.

    Pass *docker* — an already constructed
    :class:`~vs_sandbox.docker_sandbox.DockerSandbox` — to select container
    confinement outright instead of a host backend. Every other argument is
    then ignored and the host dispatch below never runs. This module never
    imports :mod:`vs_sandbox.docker_sandbox` itself, at module load or here,
    so a host-only caller never pays for Docker's heavier dependencies: the
    caller builds the Docker sandbox and hands it in like any other
    :class:`WorkspaceSandbox`.
    """
    if docker is not None:
        return docker

    def _log(msg: str) -> None:
        if log is not None:
            log(msg)

    workspace = Path(workspace).resolve()
    # Materialize before validating: a generator would otherwise be consumed
    # here and again by ``_resource_paths`` below, silently dropping it there.
    resources = tuple(resources)
    _reject_agent_path_remap(resources)
    policy = project_path_policy or ProjectPathPolicy()
    policy.validate(workspace)
    options = _BuildOptions(
        env=env,
        resources=resources,
        log=_log,
        project_path_policy=policy,
        require_enforcement=require_enforcement,
        probe=probe or SubprocessProbe(),
    )

    if _is_disabled(env):
        message = (
            f"[hostsandbox] DISABLED via {DISABLE_ENV}; agent runs with full host "
            "filesystem access. Sibling runs and host files are reachable."
        )
        return _unavailable(message, require_enforcement=require_enforcement, log=_log)

    sandbox: WorkspaceSandbox | None = None
    if sys.platform.startswith("linux"):
        sandbox = _build_linux(workspace, options)
    elif sys.platform == "darwin":
        sandbox = _build_macos(workspace, options)
    else:
        return _unavailable(
            _no_backend_message(), require_enforcement=require_enforcement, log=_log
        )
    if sandbox is not None and not sandbox.claims_operator_control_boundary:
        _log(
            f"[hostsandbox] NOT A BOUNDARY against operator control or the host: "
            f"{type(sandbox).__name__} cannot stop the agent connecting to a pathname Unix "
            "socket, so the user's D-Bus ($XDG_RUNTIME_DIR/bus) or the Docker socket "
            "(/var/run/docker.sock) would let it run any command as you, outside the "
            "confinement. Use bubblewrap or the default Docker run environment where that "
            "matters."
        )
    elif isinstance(sandbox, HostSandbox):
        _log(
            "[hostsandbox] bubblewrap shares the host network namespace: abstract Unix "
            "sockets and services on host loopback TCP stay reachable. A D-Bus or Docker "
            "daemon listening there would let the agent run commands as you; the default "
            "Docker run environment has its own network namespace."
        )
    return sandbox


def _no_backend_message() -> str:
    return (
        f"[hostsandbox] no host confinement backend for {sys.platform!r}; agent "
        "runs unconfined. Use the default Docker run environment for an externally sandboxed run."
    )


def build_remote_job_prefix(
    workspace: Path | str,
    *,
    env: dict[str, str],
    resources: Iterable[HostResource] = (),
    project_path_policy: ProjectPathPolicy | None = None,
) -> list[str]:
    """Build the host-confinement prefix for a job launched on another machine.

    Backend selection, enforcement, and remote compatibility stay together here:
    callers cannot accidentally build a local-only backend and serialize its
    submit-host executable path into a remote job.  Off switches retain
    :func:`build`'s fail-closed diagnostic.  Linux backend parsing therefore runs
    only after those switches have been consumed.
    """
    if (
        sys.platform.startswith("linux")
        and not _is_disabled(env)
        and _requested_linux_backend(env) is LinuxBackend.LANDLOCK
    ):
        _refuse_remote_landlock()

    sandbox = build(
        workspace,
        env=env,
        resources=resources,
        project_path_policy=project_path_policy,
        require_enforcement=True,
    )
    if sandbox is None:  # require_enforcement raises instead
        message = "brokered jobs require host confinement"
        raise RuntimeError(message)
    return remote_job_prefix(sandbox)


def remote_job_prefix(sandbox: WorkspaceSandbox) -> list[str]:
    """Return *sandbox*'s confinement prefix with node-resolved executables.

    Bubblewrap and Seatbelt carry all policy data inline in their argv.  Naming
    their launcher by basename is therefore sufficient for the compute node to
    resolve its own installed copy through ``PATH``.  Landlock instead re-execs
    this installation's Python module, so its submit-host entry point is not a
    portable remote contract and is refused.  Unknown implementations fail
    closed until they declare an explicit remote-job contract here.
    """
    if isinstance(sandbox, HostSandbox):
        sandbox = replace(sandbox, bwrap_path=PurePath(sandbox.bwrap_path).name)
    elif isinstance(sandbox, SeatbeltSandbox):
        sandbox = replace(
            sandbox,
            sandbox_exec_path=PurePath(sandbox.sandbox_exec_path).name,
        )
    elif isinstance(sandbox, LandlockSandbox):
        _refuse_remote_landlock()
    else:
        message = (
            f"host confinement backend {type(sandbox).__name__} has no remote-job "
            "compatibility contract; refusing brokered job"
        )
        raise SandboxUnavailableError(message)

    # Everything before the placeholder argv is the confinement prefix.
    return sandbox.wrap([])


def _refuse_remote_landlock() -> None:
    message = (
        f"{DISABLE_ENV}={LinuxBackend.LANDLOCK} cannot confine a brokered job on a "
        "compute node: its Python entry point is resolved on the submit host and may "
        "not exist on the node; use bubblewrap confinement for remote jobs"
    )
    raise SandboxUnavailableError(message)


def _unavailable(
    message: str,
    *,
    require_enforcement: bool,
    log: Callable[[str], None],
) -> None:
    log(message)
    if require_enforcement:
        raise SandboxUnavailableError(message)


def _requested_linux_backend(env: dict[str, str]) -> LinuxBackend:
    """Return the operator's ``VIBESYS_AGENT_SANDBOX`` backend choice."""
    raw = env.get(DISABLE_ENV, "").strip().lower()
    if not raw:
        return LinuxBackend.AUTO
    try:
        return LinuxBackend(raw)
    except ValueError:
        # ``_is_disabled`` already consumed the off switches, so anything left
        # over is a typo. Naming it beats silently confining with the default.
        raise SandboxUnavailableError(
            f"unknown {DISABLE_ENV} value {raw!r}; expected one of "
            + ", ".join(sorted(member.value for member in LinuxBackend))
            + ", or an off switch ("
            + ", ".join(sorted(_DISABLED_VALUES))
            + ")"
        ) from None


def _absolute_temp_dirs(values: Iterable[str]) -> list[str]:
    """Return the normalised absolute, non-root paths among *values*, in order."""
    dirs: list[str] = []
    for value in values:
        path = posixpath.normpath(value.strip()) if value.strip() else ""
        if path.startswith("/") and path != "/" and path not in dirs:
            dirs.append(path)
    return dirs


def _host_temp_dirs(env: Mapping[str, str], probe: CommandProbe) -> tuple[str, ...]:
    """Return the scratch directories this host's shells will name in ``TMPDIR`` and kin.

    Two sources: the environment :func:`build` was given, and a login shell's,
    because site files such as ``/etc/profile.d/*.sh`` set these only for login
    shells and a job's ``bash -lc`` re-runs them. The login probe is one short
    ``bash`` start; if it cannot run, the environment's values still apply.
    """
    values = [env.get(name, "") for name in _TEMP_ENV_NAMES]
    result = probe.run(
        ["bash", "-lc", "printf '%s\\n' " + " ".join(f'"${name}"' for name in _TEMP_ENV_NAMES)],
        timeout_seconds=10,
    )
    if result is not None and result.returncode == 0:
        values += result.stdout.splitlines()[-len(_TEMP_ENV_NAMES) :]
    return tuple(_absolute_temp_dirs(values))


def _bwrap_confines(bwrap: str, probe: CommandProbe) -> bool:
    """Return whether *bwrap* can actually create a namespace on this host.

    A present-but-blocked ``bwrap`` is a real configuration: Ubuntu's
    ``kernel.apparmor_restrict_unprivileged_userns`` denies the uid-map write
    unless the binary is the distro's own ``/usr/bin/bwrap``, so a copy
    unpacked elsewhere exits non-zero at launch. Probing here turns that into
    one clear startup error instead of an agent that dies every round.
    """
    result = probe.run(
        [bwrap, "--ro-bind", "/", "/", "--unshare-user", "--", "/bin/true"], timeout_seconds=10
    )
    return result is not None and result.returncode == 0


def _build_linux(
    workspace: Path,
    options: _BuildOptions,
) -> WorkspaceSandbox | None:
    requested = _requested_linux_backend(options.env)
    read_paths, write_paths = _resource_paths(workspace, options.log, options.resources)

    if requested is not LinuxBackend.LANDLOCK:
        bwrap = shutil.which("bwrap", path=options.env.get("PATH")) or shutil.which("bwrap")
        if bwrap and _bwrap_confines(bwrap, options.probe):
            return HostSandbox(
                bwrap_path=bwrap,
                workspace=workspace,
                read_paths=tuple(read_paths),
                write_paths=tuple(write_paths),
                project_path_policy=options.project_path_policy,
                gpu_device_nodes=(
                    () if options.env.get(GPU_DEVICES_ENV) == "none" else tuple(_gpu_device_nodes())
                ),
                temp_dirs=_host_temp_dirs(options.env, options.probe),
                build_env=options.env,
            )
        reason = (
            f"'bwrap' at {bwrap} cannot create a user namespace"
            if bwrap
            else "'bwrap' not found on PATH"
        )
        message = (
            f"[hostsandbox] {reason}; agent runs unconfined. Install bubblewrap, "
            f"use the default Docker run environment for an externally sandboxed run, or set "
            f"{DISABLE_ENV}={LinuxBackend.LANDLOCK} to accept the weaker "
            f"Landlock backend (it cannot enforce read-only or hidden project paths)."
        )
        return _unavailable(
            message,
            require_enforcement=options.require_enforcement,
            log=options.log,
        )

    if landlock.abi_version() is None:
        message = (
            f"[hostsandbox] {DISABLE_ENV}={LinuxBackend.LANDLOCK} requested but this "
            "kernel does not support Landlock; agent runs unconfined."
        )
        return _unavailable(
            message,
            require_enforcement=options.require_enforcement,
            log=options.log,
        )

    sandbox = LandlockSandbox(
        workspace=workspace,
        read_paths=tuple(read_paths),
        write_paths=tuple(write_paths),
        project_path_policy=options.project_path_policy,
        scratch_write_roots=_LINUX_SCRATCH_WRITE_ROOTS,
        build_env=options.env,
    )
    # Compile eagerly so an unconfinable project layout is one clear error at
    # startup rather than a surprise on the first agent turn.
    sandbox.policy()
    options.log(
        f"[hostsandbox] Landlock backend (ABI {landlock.abi_version()}); the project "
        "is writable and the rest of the host is denied."
    )
    for gap in sandbox.unenforced_policy():
        options.log(f"[hostsandbox] NOT ENFORCED by Landlock: {gap}")
    return sandbox


def _build_macos(
    workspace: Path,
    options: _BuildOptions,
) -> SeatbeltSandbox | None:
    sandbox_exec = shutil.which("sandbox-exec", path=options.env.get("PATH")) or shutil.which(
        "sandbox-exec"
    )
    if not sandbox_exec:
        message = (
            "[hostsandbox] 'sandbox-exec' not found; agent runs unconfined. "
            "Use the default Docker run environment for an externally sandboxed run."
        )
        return _unavailable(
            message,
            require_enforcement=options.require_enforcement,
            log=options.log,
        )

    read_paths, write_paths = _resource_paths(workspace, options.log, options.resources)
    return SeatbeltSandbox(
        sandbox_exec_path=sandbox_exec,
        workspace=workspace,
        read_paths=tuple(read_paths),
        write_paths=tuple(write_paths),
        project_path_policy=options.project_path_policy,
        build_env=options.env,
    )
