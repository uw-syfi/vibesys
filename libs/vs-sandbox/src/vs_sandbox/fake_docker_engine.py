"""In-process Docker daemon for running a real ``DockerSandbox`` without Docker."""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING

from vs_sandbox.container_runtime import (
    NESTED_DAEMON_LOG,
    NESTED_DAEMON_READY_SCRIPT,
    NESTED_DAEMON_START_SCRIPT,
)
from vs_sandbox.docker_cli import EXEC_MARKER_ENV, SIGNAL_EXEC_SCRIPT
from vs_sandbox.fake_docker_command import docker_result
from vs_sandbox.process_execution import shell_exit_status
from vs_sim.api import OutputStream

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from vs_sandbox.fake_docker_command import DockerResult
    from vs_sim.api import OutputSink, PipedProcess, PipedProcessLauncher

_FORMAT_LABEL = re.compile(r"\{\{\.Label \"([^\"]+)\"\}\}")

# The container program's parent, standing in for the ``docker exec`` client.
# It starts the program in a session of its own (the daemon's side), records
# the program's pid so a later signal request can find it, and relays its
# output. Killing this client leaves the program running, as killing the real
# ``docker exec`` client does; only a signal request through the daemon
# reaches the program.
_EXEC_CLIENT = r"""
import json, os, select, signal, subprocess, sys
spec = json.loads(sys.argv[1])
STOPS = {signal.SIGTERM, signal.SIGINT, signal.SIGHUP}

def register():
    signal.pthread_sigmask(signal.SIG_UNBLOCK, STOPS)
    # Runs in the new session before the program starts, so the program is findable
    # by a signal request from the moment it exists, as in the daemon.
    tmp = spec["pidfile"] + ".tmp"
    with open(tmp, "w") as handle:
        handle.write(str(os.getpid()))
    os.replace(tmp, spec["pidfile"])

# Starting the program is atomic with respect to a stop: the daemon never half-creates
# an exec, so a stop aimed at this client waits until the program exists and is findable.
signal.pthread_sigmask(signal.SIG_BLOCK, STOPS)
child = subprocess.Popen(
    spec["argv"], cwd=spec["cwd"], env=spec["env"], stdin=subprocess.DEVNULL,
    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    preexec_fn=register,
)

# One thread relays both streams, so a stop never finds a chunk half-relayed. A
# stop request wakes the loop through a pipe; the client then delivers whatever the
# program already wrote, as the daemon's side of a real exec has, and dies by the
# signal.
wake_read, wake_write = os.pipe()
os.set_blocking(wake_write, False)
signal.set_wakeup_fd(wake_write)
for number in STOPS:
    signal.signal(number, lambda *_: None)
signal.pthread_sigmask(signal.SIG_UNBLOCK, STOPS)

sources = {child.stdout.fileno(): sys.stdout.buffer, child.stderr.fileno(): sys.stderr.buffer}
for source in sources:
    os.set_blocking(source, False)

def relay(source):
    # True once the stream ended. Reads what is available now, never waits for more.
    while True:
        try:
            chunk = os.read(source, 65536)
        except BlockingIOError:
            return False
        if not chunk:
            return True
        sink = sources[source]
        sink.write(chunk)
        sink.flush()

open_sources = set(sources)
stopped = False
while open_sources and not stopped:
    ready, _, _ = select.select([*open_sources, wake_read], [], [])
    stopped = wake_read in ready
    for source in ready:
        if source != wake_read and relay(source):
            open_sources.discard(source)
if stopped:
    for source in open_sources:
        relay(source)
    number = os.read(wake_read, 1)[0]
    signal.signal(number, signal.SIG_DFL)
    os.kill(os.getpid(), number)
    signal.pause()
status = child.wait()
sys.exit(128 - status if status < 0 else status)
"""

# Counts the live (not yet exited) processes of session ``argv[1]``, after waiting up to
# ``argv[2]`` tenths of a second for its leader to exit: the stop script's count, for a
# program the fake runs on the host.
_COUNT_SESSION = r"""
import os, select, sys
group, tenths = int(sys.argv[1]), int(sys.argv[2])

def live():
    count = 0
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat") as handle:
                text = handle.read()
        except OSError:
            continue
        state, _parent, process_group = text[text.rindex(")") + 2 :].split()[:3]
        count += state != "Z" and int(process_group) == group
    return count

if tenths and live():
    try:
        leader = os.pidfd_open(group)
    except ProcessLookupError:
        pass
    else:
        select.select([leader], [], [], tenths / 10)
print(live())
"""
# Guards the count against a hang; the pass path ends as soon as the count prints.
_COUNT_BOUND_S = 30.0

_FLAGS_WITH_VALUE = frozenset({"-e", "-w", "-u", "--env", "--workdir", "--user"})
_FLAGS = frozenset({"-i", "-t", "-it", "-d"})
_AGENT_IDENTITY_SCRIPT = "id -u agent && id -g agent"
_DAEMON_ERROR_EXIT = 1
# How a client's status reads when SIGKILL ended it before it reported one.
_CLIENT_KILLED_EXIT = -9
_RUN_ERROR_EXIT = 125
_DEFAULT_RUNTIMES = ("runc",)


def _bind_mounts(arguments: Sequence[str]) -> tuple[dict[str, Path], frozenset[str]]:
    """Return the ``-v`` mounts of a ``docker run`` as ``container path -> host path``.

    The second result names the container paths mounted ``:ro``.
    """
    mounts: dict[str, Path] = {}
    read_only: set[str] = set()
    for index, argument in enumerate(arguments[:-1]):
        if argument == "-v":
            host, container, *options = arguments[index + 1].split(":")
            mounts[container] = Path(host)
            if "ro" in options:
                read_only.add(container)
    return mounts, frozenset(read_only)


@dataclass(frozen=True, slots=True)
class FakeContainer:
    """What ``docker ps -a`` shows of one container the daemon still holds."""

    container_id: str
    name: str
    labels: dict[str, str]
    running: bool
    mounts: Mapping[str, Path] = field(default_factory=dict)
    """Each bind mount as ``container path -> host path``."""
    read_only_mounts: frozenset[str] = frozenset()
    """The container paths of ``mounts`` that were mounted ``:ro``."""
    networks: Mapping[str, str | None] = field(default_factory=dict)
    """Each network the container joined, with the MAC address fixed on it, if any."""


@dataclass(slots=True)
class _Container:
    mounts: dict[str, Path]
    read_only_mounts: frozenset[str]
    workdir: str
    name: str = ""
    labels: dict[str, str] = field(default_factory=dict)
    runtime: str | None = None
    running: bool = True
    nested_daemon_started: bool = False
    markers: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    networks: dict[str, str | None] = field(default_factory=dict)


def _run_networks(arguments: tuple[str, ...]) -> dict[str, str | None]:
    """Return the ``--network name=N[,mac-address=M]`` attachments of a ``docker run``."""
    networks: dict[str, str | None] = {}
    for index, argument in enumerate(arguments[:-1]):
        if argument != "--network":
            continue
        options = dict(part.partition("=")[::2] for part in arguments[index + 1].split(","))
        networks[options["name"]] = options.get("mac-address")
    return networks


def _run_env(arguments: tuple[str, ...]) -> dict[str, str]:
    """Return the ``-e KEY=VALUE`` variables of a ``docker run``, which every exec inherits."""
    return {
        key: value
        for index, argument in enumerate(arguments[:-1])
        if argument == "-e"
        for key, _, value in [arguments[index + 1].partition("=")]
    }


@dataclass(frozen=True, slots=True)
class _Exec:
    container: str
    env: dict[str, str]
    workdir: str | None
    user: str | None
    program: tuple[str, ...]


def _parse_exec(argv: tuple[str, ...]) -> _Exec:
    env: dict[str, str] = {}
    workdir: str | None = None
    user: str | None = None
    index = 2
    while argv[index].startswith("-"):
        flag = argv[index]
        if flag in _FLAGS_WITH_VALUE:
            value = argv[index + 1]
            if flag in {"-e", "--env"}:
                name, _, text = value.partition("=")
                env[name] = text
            elif flag in {"-w", "--workdir"}:
                workdir = value
            elif flag in {"-u", "--user"}:
                user = value
            index += 2
        elif flag in _FLAGS:
            index += 1
        else:
            message = f"unsupported docker exec flag {flag!r}"
            raise AssertionError(message)
    return _Exec(argv[index], env, workdir, user, tuple(argv[index + 1 :]))


DEFAULT_MEMORY_TOTAL = 64 * 1024**3
"""The host memory a fake daemon reports unless told otherwise: 64 GiB."""


class FakeDockerEngine:
    """A :class:`~vs_sandbox.docker_cli.DockerCli` backed by local processes.

    Models the part of a Docker daemon that a sandbox's command execution
    depends on, with a container's filesystem being the host directories its
    ``-v`` mounts name:

    * ``docker run -d`` registers a container; ``stop`` and ``rm`` end it, and
      every later ``exec`` fails the way the daemon does (exit 1, the daemon
      error on stderr).
    * ``docker exec`` runs its program locally, with the container's own
      ``docker run -e`` variables and the exec's ``-e`` variables as
      environment and ``-w`` (a container path) resolved through the mounts.
      Its exit status is the program's, a signalled program reporting
      ``128 + N``.
    * A spawned ``exec`` runs its program in a session of its own behind a
      relay that stands in for the ``docker exec`` client: killing the client
      does *not* stop the program. Only the stop script
      (:data:`~vs_sandbox.docker_cli.SIGNAL_EXEC_SCRIPT`), the way a sandbox
      signals processes inside a real container, or ``docker stop``/``rm``
      does. A sandbox that stops only its client leaks the program here, as it
      does against Docker.

    Not modelled: container-absolute paths inside command text (only ``-w``
    and the relative paths of the working directory resolve), users, images,
    and process isolation (``exec -u root`` setup scripts are recorded, not run). The real-daemon variant of the sandbox contract
    (``VIBESYS_E2E_DOCKER=1``) is the check on these approximations.

    Runtimes and nested daemons are modelled at the level a sandbox observes:
    ``docker info`` lists the runtimes the daemon registers, ``docker run
    --runtime X`` fails the way the daemon does for an unregistered ``X``, and
    a container's inner daemon answers its readiness check exactly when the
    sandbox started it with the daemon-start script and the engine was built
    to let nested daemons start.
    """

    def __init__(
        self,
        state_dir: Path | None = None,
        *,
        agent_ids: tuple[int, int] = (1000, 1000),
        runtimes: Sequence[str] = _DEFAULT_RUNTIMES,
        nested_daemons_start: bool = True,
        launcher: PipedProcessLauncher,
    ) -> None:
        """Keep exec bookkeeping in *state_dir*; the ``agent`` user has *agent_ids*.

        *runtimes* are the names ``docker info`` reports; *nested_daemons_start*
        says whether a daemon started inside a container ever becomes ready.
        Without a *state_dir* the bookkeeping lives in a temporary directory
        that goes with the engine. *launcher* starts the host processes that
        stand in for spawned ``docker exec`` clients.
        """
        self.daemon_id = "fake-daemon"
        self._launcher = launcher
        self._scratch: tempfile.TemporaryDirectory[str] | None = None
        if state_dir is None:
            self._scratch = tempfile.TemporaryDirectory()
            state_dir = Path(self._scratch.name)
        self._state_dir = state_dir
        self._agent_ids = agent_ids
        self._runtimes = tuple(runtimes)
        self._networks: dict[str, bool] = {}
        self._memory_total: int | None = DEFAULT_MEMORY_TOTAL
        self._nested_daemons_start = nested_daemons_start
        self._containers: dict[str, _Container] = {}
        self.calls: list[tuple[str, ...]] = []
        self._signal_requests_finding_nothing = 0
        self._signal_requests_failing = 0
        self._signal_requests_unreadable = 0
        self._runs_lost_after_creating: list[bool] = []
        self._removals_lost = 0
        self._removing: set[str] = set()
        self._pull_progress = ""

    def containers(self) -> tuple[FakeContainer, ...]:
        """Every container the daemon still holds, stopped ones included."""
        return tuple(
            FakeContainer(
                identifier,
                container.name,
                dict(container.labels),
                container.running,
                dict(container.mounts),
                container.read_only_mounts,
                dict(container.networks),
            )
            for identifier, container in self._containers.items()
        )

    def runs_lost_after_creating(self, outcomes: Sequence[bool]) -> None:
        """Fault: each next ``docker run`` creates its container, then the client is lost.

        One entry per upcoming ``run``: ``False`` ends the client with an error
        and no container id on stdout (an interrupted or crashed client);
        ``True`` makes it raise ``subprocess.TimeoutExpired`` (a client that
        gave up waiting). The daemon has created the container either way.
        """
        self._runs_lost_after_creating = list(outcomes)

    def pulls_on_run(self, progress: str) -> None:
        """Make every later ``docker run`` print *progress* to stderr, as pulling its image does."""
        self._pull_progress = progress

    def removals_lost(self, count: int) -> None:
        """Fault: the next *count* ``docker rm`` clients die by ``SIGKILL`` before the daemon acts.

        Each answers exit ``-9`` with no output, and the container stays.
        """
        self._removals_lost = count

    def holds_network(self, name: str, *, internal: bool) -> None:
        """Create Docker network *name*, internal or not.

        ``docker run --network`` and ``docker network inspect`` fail for any
        network the daemon does not hold, as the daemon does.
        """
        self._networks[name] = internal

    def report_memory(self, total: int | None) -> None:
        """Have ``docker info`` report *total* bytes of host memory; ``None`` fails to report it."""
        self._memory_total = total

    def signal_requests_find_nothing(self, count: int) -> None:
        """Fault: the next *count* signal requests reach no process.

        This is what a request sees when the program has not started yet in the
        daemon when the request is handled.
        """
        self._signal_requests_finding_nothing = count

    def signal_requests_fail(self, count: int) -> None:
        """Fault: the next *count* signal requests fail before signalling anything.

        This is what a request sees when its own ``docker exec`` client dies or the
        daemon refuses it: exit 1, no count on stdout.
        """
        self._signal_requests_failing = count

    def signal_requests_meet_unreadable(self, count: int) -> None:
        """Fault: the next *count* signal requests meet a process they cannot read.

        Each signals the marked program as usual, but some process started
        after it (another user's, or a setuid program) has an environment the
        script cannot read, so it answers ``unknown`` instead of a count.
        """
        self._signal_requests_unreadable = count

    def run(
        self, argv: Sequence[str], *, timeout_seconds: float, output: OutputSink
    ) -> subprocess.CompletedProcess[str]:
        """Run one ``docker`` subcommand to completion, writing what it printed to *output*."""
        result = self._answer(tuple(argv), timeout_seconds)
        output.write(OutputStream.STDOUT, result.stdout.encode())
        output.write(OutputStream.STDERR, result.stderr.encode())
        return result

    def _answer(self, arguments: tuple[str, ...], timeout_seconds: float) -> DockerResult:
        self.calls.append(arguments)
        match arguments[1]:
            case "run":
                return self._create(arguments)
            case "exec":
                return self._exec(arguments, timeout_seconds)
            case "stop" | "rm":
                return self._end(arguments)
            case "ps":
                return self._list(arguments)
            case "info":
                return self._info(arguments)
            case "network":
                return self._network(arguments)
            case other:
                message = f"FakeDockerEngine does not model `docker {other}`"
                raise AssertionError(message)

    def _info(self, arguments: tuple[str, ...]) -> DockerResult:
        """Answer ``docker info``: the daemon's id, the host's memory, or its runtimes."""
        match arguments[2:]:
            case ("--format", "{{.ID}}"):
                return docker_result(stdout=self.daemon_id + "\n")
            case ("--format", "{{.MemTotal}}") if self._memory_total is None:
                return docker_result(returncode=1, stderr="template: no MemTotal\n")
            case ("--format", "{{.MemTotal}}"):
                return docker_result(stdout=f"{self._memory_total}\n")
            case _:
                runtimes = {name: {"path": name} for name in self._runtimes}
                return subprocess.CompletedProcess(arguments, 0, json.dumps(runtimes) + "\n", "")

    def _network(self, arguments: tuple[str, ...]) -> DockerResult:
        """Answer ``docker network inspect --format {{.Internal}} NAME``."""
        match arguments[2:]:
            case ("inspect", "--format", "{{.Internal}}", name) if name in self._networks:
                return docker_result(stdout=f"{str(self._networks[name]).lower()}\n")
            case ("inspect", "--format", "{{.Internal}}", name):
                return docker_result(
                    returncode=1, stderr=f"Error response from daemon: network {name} not found\n"
                )
            case _:
                message = f"FakeDockerEngine does not model `docker {' '.join(arguments[1:])}`"
                raise AssertionError(message)

    def spawn(self, argv: Sequence[str]) -> PipedProcess:
        """Start a ``docker exec`` whose program survives its client's death."""
        arguments = tuple(argv)
        self.calls.append(arguments)
        request = _parse_exec(arguments)
        container = self._containers.get(request.container)
        if container is None or not container.running:
            program: tuple[str, ...] = (
                "sh",
                "-c",
                f"echo 'Error response from daemon: No such container: {request.container}' >&2;"
                f" exit {_DAEMON_ERROR_EXIT}",
            )
            pidfile = self._state_dir / "unused.pid"
        else:
            # As in `_exec`, root setup is recorded in `calls`, never run on the host.
            program = ("true",) if request.user == "root" else request.program
            marker = request.env.get(EXEC_MARKER_ENV, f"anonymous-{uuid.uuid4().hex}")
            pidfile = self._pidfile(marker)
            container.markers.append(marker)
        spec = {
            "argv": list(program),
            "cwd": str(self._host_path(container, request.workdir)),
            "env": {**os.environ, **(container.env if container else {}), **request.env},
            "pidfile": str(pidfile),
        }
        return self._launcher.start((sys.executable, "-c", _EXEC_CLIENT, json.dumps(spec)))

    def _pidfile(self, marker: str) -> Path:
        return self._state_dir / f"{marker}.pid"

    def _host_path(self, container: _Container | None, workdir: str | None) -> Path:
        if container is None:
            return self._state_dir
        target = workdir or container.workdir
        best = max(
            (prefix for prefix in container.mounts if target.startswith(prefix)),
            key=len,
            default=None,
        )
        if best is None:
            return self._state_dir
        return container.mounts[best] / target[len(best) :].lstrip("/")

    def _create(self, arguments: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        mounts, read_only = _bind_mounts(arguments)
        labels: dict[str, str] = {}
        workdir = "/"
        runtime: str | None = None
        name = ""
        env = _run_env(arguments)
        for index, argument in enumerate(arguments):
            if argument == "--name":
                name = arguments[index + 1]
            elif argument == "--label":
                key, _, value = arguments[index + 1].partition("=")
                labels[key] = value
            elif argument == "--workdir":
                workdir = arguments[index + 1]
            elif argument == "--runtime":
                runtime = arguments[index + 1]
        networks = _run_networks(arguments)
        missing = [network for network in networks if network not in self._networks]
        if missing:
            stderr = (
                "docker: Error response from daemon: failed to set up container networking:"
                f" network {missing[0]} not found\n"
            )
            return docker_result(returncode=_RUN_ERROR_EXIT, stderr=stderr)
        if runtime is not None and runtime not in self._runtimes:
            stderr = (
                f"docker: Error response from daemon: unknown or invalid runtime name: {runtime}.\n"
            )
            return subprocess.CompletedProcess(arguments, _RUN_ERROR_EXIT, "", stderr)
        identifier = uuid.uuid4().hex + uuid.uuid4().hex
        self._containers[identifier] = _Container(
            mounts, read_only, workdir, name, labels, runtime, env=env, networks=networks
        )
        if self._runs_lost_after_creating:
            if self._runs_lost_after_creating.pop(0):
                raise subprocess.TimeoutExpired(arguments, 0)
            return subprocess.CompletedProcess(arguments, 130, "", "")
        return subprocess.CompletedProcess(arguments, 0, f"{identifier}\n", self._pull_progress)

    def hold_removal(self, container_id: str) -> None:
        """Leave a container in the daemon's removal-in-progress state until completed."""
        if container_id not in self._containers:
            raise KeyError(container_id)
        self._removing.add(container_id)

    def finish_removal(self, container_id: str) -> None:
        """Complete a held removal, including all processes in that domain."""
        self._removing.remove(container_id)
        self._end(("docker", "rm", "-f", container_id))

    def _end(self, arguments: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        if arguments[1] == "rm" and self._removals_lost:
            self._removals_lost -= 1
            status, stdout = _CLIENT_KILLED_EXIT, ""
        else:
            reference = arguments[-1]
            identifier = next(
                (
                    known
                    for known, candidate in self._containers.items()
                    if reference in {known, candidate.name}
                ),
                reference,
            )
            container = self._containers.get(identifier)
            if identifier in self._removing:
                return docker_result(
                    returncode=1,
                    stderr=f"Error response from daemon: removal of container {identifier} is already in progress",
                )
            if container is None:
                return self._no_such_container(arguments, reference)
            for marker in container.markers:
                self._signal_marker(marker, signal.SIGKILL, 0)
            container.running = False
            if arguments[1] == "rm":
                del self._containers[identifier]
            status, stdout = 0, f"{identifier}\n"
        return subprocess.CompletedProcess(arguments, status, stdout, "")

    def _list(self, arguments: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        """``docker ps [-a] -q [--filter label=K=V]...``: the matching container ids."""
        everything = any(
            a.startswith("-") and not a.startswith("--") and "a" in a for a in arguments
        )
        wanted: dict[str, str | None] = {}
        for flag, value in pairwise(arguments):
            if flag == "--filter" and value.startswith("label="):
                key, has_value, label = value.removeprefix("label=").partition("=")
                wanted[key] = label if has_value else None
        found = [
            (identifier, container)
            for identifier, container in self._containers.items()
            if (everything or container.running)
            and all(
                key in container.labels if label is None else container.labels.get(key) == label
                for key, label in wanted.items()
            )
        ]
        labelled = _FORMAT_LABEL.search(" ".join(arguments))
        rows = [
            identifier
            if labelled is None
            else f"{identifier} {container.labels.get(labelled[1], '')}"
            for identifier, container in found
        ]
        return subprocess.CompletedProcess(arguments, 0, "".join(f"{row}\n" for row in rows), "")

    def _exec(
        self, arguments: tuple[str, ...], timeout_seconds: float
    ) -> subprocess.CompletedProcess[str]:
        request = _parse_exec(arguments)
        container = self._containers.get(request.container)
        if container is None or not container.running:
            return self._no_such_container(arguments, request.container)
        nested = self._scripted_exec(container, request, arguments)
        if nested is not None:
            return nested
        if request.user == "root":
            # Image user administration (usermod, chown) is recorded in
            # `calls` but not run: this fake has no users.
            return subprocess.CompletedProcess(arguments, 0, "", "")
        if request.program == ("sh", "-c", _AGENT_IDENTITY_SCRIPT):
            uid, gid = self._agent_ids
            return subprocess.CompletedProcess(arguments, 0, f"{uid}\n{gid}\n", "")
        completed = subprocess.run(  # noqa: S603  # lint-waiver: LW-731012 [S603]; the fake daemon runs the exec argv a sandbox assembled, without a shell.
            request.program,
            cwd=self._host_path(container, request.workdir),
            env={**os.environ, **container.env, **request.env},
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_seconds,
        )
        return subprocess.CompletedProcess(
            arguments, shell_exit_status(completed.returncode), completed.stdout, completed.stderr
        )

    def _scripted_exec(
        self, container: _Container, request: _Exec, arguments: tuple[str, ...]
    ) -> subprocess.CompletedProcess[str] | None:
        """Answer the stop script and the nested-daemon scripts, else ``None``.

        The stop script runs as the command's user, root included.
        """
        if request.program[:3] == ("sh", "-c", SIGNAL_EXEC_SCRIPT):
            return subprocess.CompletedProcess(
                arguments, *self._signal_request(request.program[4:9])
            )
        if request.user != "root" or request.program[:2] != ("sh", "-c"):
            return None
        if request.program[2:] == (NESTED_DAEMON_START_SCRIPT,):
            container.nested_daemon_started = self._nested_daemons_start
            return subprocess.CompletedProcess(arguments, 0, "", "")
        if request.program[2:3] == (NESTED_DAEMON_READY_SCRIPT,):
            if container.nested_daemon_started:
                return subprocess.CompletedProcess(arguments, 0, "", "")
            stderr = (
                f"nested Docker daemon not ready after {request.program[4]}s\n"
                f"(see {NESTED_DAEMON_LOG})\n"
            )
            return subprocess.CompletedProcess(arguments, _DAEMON_ERROR_EXIT, "", stderr)
        return None

    def _signal_request(self, operands: tuple[str, ...]) -> tuple[int, str, str]:
        """Answer the stop script with its status, stdout and stderr.

        It signals the marked program, then prints how many of its processes remain.
        """
        marker, number, tenths, _sessions, _since = operands
        if self._signal_requests_failing > 0:
            self._signal_requests_failing -= 1
            return 1, "", "signal request failed\n"
        survivors = 0
        if self._signal_requests_finding_nothing > 0:
            self._signal_requests_finding_nothing -= 1
        else:
            survivors = self._signal_marker(
                marker.partition("=")[2], signal.Signals(int(number)), int(tenths)
            )
        if self._signal_requests_unreadable > 0:
            self._signal_requests_unreadable -= 1
            return 0, "unknown -\n", ""
        # The fake tracks a program by its host session, not by container
        # session ids, so it reports no evidence for later requests to carry.
        return 0, f"{survivors} -\n", ""

    def _signal_marker(self, marker: str, number: signal.Signals, settle_tenths: int) -> int:
        """Signal the program's session as the stop script does, and count what is left."""
        pidfile = self._pidfile(marker)
        if not pidfile.exists():
            return 0
        group = int(pidfile.read_text())
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(group, number)
        counter = self._launcher.start(
            (sys.executable, "-c", _COUNT_SESSION, str(group), str(settle_tenths))
        )
        survivors = counter.stdout.read()
        counter.wait(settle_tenths / 10 + _COUNT_BOUND_S)
        return int(survivors)

    def runtime_of(self, container_id: str) -> str | None:
        """Return the ``--runtime`` *container_id* was created with, if any."""
        return self._containers[container_id].runtime

    def nested_daemon_running(self, container_id: str) -> bool:
        """Report whether a daemon started inside *container_id* is up."""
        container = self._containers.get(container_id)
        return container is not None and container.running and container.nested_daemon_started

    @staticmethod
    def _no_such_container(
        arguments: tuple[str, ...], identifier: str
    ) -> subprocess.CompletedProcess[str]:
        stderr = f"Error response from daemon: No such container: {identifier}\n"
        return subprocess.CompletedProcess(arguments, _DAEMON_ERROR_EXIT, "", stderr)
