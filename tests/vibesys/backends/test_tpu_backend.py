"""Tests for the TPU (Google Cloud TPU) backend."""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

from tests.support.docker import capture_docker_start_argv, recording_docker_cli

from entrypoints.cli import _add_common_args
from vs_sandbox.api import (
    AcceleratorInventory,
    ComputeBackend,
    DockerCli,
    DockerSandbox,
    LocalShellRunner,
    SandboxKind,
    TpuBackend,
    backend_default_image,
    create_compute_backend,
)
from vs_sandbox.api.testing import FakeAcceleratorDiscovery, ScriptedDockerCli
from vs_sim.api.testing import FakePipedProcessLauncher, ManualClock, ScriptedProbe, SimThreads

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path


def _make_backend(
    tmp_path: Path,
    devices: Iterable[str] = ("/dev/accel0",),
    *,
    docker: DockerCli | None = None,
) -> TpuBackend:
    return TpuBackend(
        tmp_path / "logs",
        accelerator_discovery=FakeAcceleratorDiscovery(tpu=AcceleratorInventory(tuple(devices))),
        docker=ScriptedDockerCli() if docker is None else docker,
        clock=ManualClock(),
        threads=SimThreads(),
        launcher=FakePipedProcessLauncher(),
    )


def _flag_values(argv: list[str], flag: str) -> list[str]:
    return [argv[index + 1] for index, item in enumerate(argv[:-1]) if item == flag]


class TestTpuRegistry:
    def test_tpu_in_registry(self, tmp_path: Path) -> None:
        impl = create_compute_backend(
            ComputeBackend.TPU,
            log_dir=tmp_path,
            clock=ManualClock(),
            docker=ScriptedDockerCli(),
            threads=SimThreads(),
            launcher=FakePipedProcessLauncher(),
            probe=ScriptedProbe(lambda _argv: None),
        )
        assert isinstance(impl, TpuBackend)
        assert impl.name is ComputeBackend.TPU

    def test_tpu_declares_a_pinned_default_image(self) -> None:
        image = backend_default_image(ComputeBackend.TPU)
        assert image is not None
        assert not image.endswith((":latest", ":nightly"))


class TestTpuSandbox:
    def test_local_keeps_every_compile_cache_under_the_run_log_dir(self, tmp_path: Path) -> None:
        impl = _make_backend(tmp_path)
        workspace = tmp_path / "ws"
        workspace.mkdir()

        sb = impl.make_sandbox(
            SandboxKind.LOCAL,
            host_workspace=str(workspace),
            log_path=None,
            extra_env={"FOO": "bar"},
        )

        assert isinstance(sb, LocalShellRunner)
        cache = tmp_path / "logs" / "tpu-compile-cache"
        tmp = tmp_path / "logs" / "tpu-tmp"
        assert sb.env["JAX_COMPILATION_CACHE_DIR"] == str(cache / "jax")
        assert sb.env["VLLM_XLA_CACHE_PATH"] == str(cache / "vllm-xla")
        assert sb.env["TMPDIR"] == str(tmp)
        assert sb.env["FOO"] == "bar"

    def test_caller_env_overrides_the_backend_defaults(self, tmp_path: Path) -> None:
        impl = _make_backend(tmp_path)
        workspace = tmp_path / "ws"
        workspace.mkdir()

        sb = impl.make_sandbox(
            SandboxKind.LOCAL,
            host_workspace=str(workspace),
            log_path=None,
            extra_env={"TMPDIR": "/scratch"},
        )

        assert isinstance(sb, LocalShellRunner)
        assert sb.env["TMPDIR"] == "/scratch"

    def test_docker_forwards_tpu_devices_and_no_gpus(self, tmp_path: Path) -> None:
        docker = recording_docker_cli()
        devices = ["/dev/vfio/0", "/dev/vfio/1", "/dev/vfio/vfio"]
        impl = _make_backend(tmp_path, devices=devices, docker=docker)
        workspace = tmp_path / "ws"
        workspace.mkdir()

        sb = impl.make_sandbox(SandboxKind.DOCKER, host_workspace=str(workspace), log_path=None)

        assert isinstance(sb, DockerSandbox)
        argv = capture_docker_start_argv(sb, docker)
        mounts = _flag_values(argv, "-v")
        env = _flag_values(argv, "-e")
        assert _flag_values(argv, "--device") == devices
        assert "--gpus" not in argv
        assert "--rm" in argv
        assert argv[argv.index("--entrypoint") + 1] == ""
        assert argv[argv.index("--shm-size") + 1] == "16g"
        assert any(mount.endswith(":/opt/tpu-compile-cache") for mount in mounts)
        assert any(mount.endswith(":/opt/tpu-tmp") for mount in mounts)
        assert "JAX_COMPILATION_CACHE_DIR=/opt/tpu-compile-cache/jax" in env
        assert "VLLM_XLA_CACHE_PATH=/opt/tpu-compile-cache/vllm-xla" in env
        assert "TMPDIR=/opt/tpu-tmp" in env

    def test_control_plane_sandbox_attaches_no_chip(self, tmp_path: Path) -> None:
        docker = recording_docker_cli()
        impl = _make_backend(tmp_path, devices=["/dev/accel0"], docker=docker)
        workspace = tmp_path / "ws"
        workspace.mkdir()

        sb = impl.make_sandbox(
            SandboxKind.DOCKER,
            host_workspace=str(workspace),
            log_path=None,
            attach_accelerator=False,
        )

        assert isinstance(sb, DockerSandbox)
        assert _flag_values(capture_docker_start_argv(sb, docker), "--device") == []


class TestTpuDevice:
    def test_no_monitor(self, tmp_path: Path) -> None:
        assert _make_backend(tmp_path).make_monitor(tmp_path) is None

    def test_reselect_is_noop(self, tmp_path: Path) -> None:
        impl = _make_backend(tmp_path)
        impl.reselect_device()
        assert impl.selected_device is None


class TestTpuCli:
    def test_argparse_accepts_tpu(self) -> None:
        parser = argparse.ArgumentParser()
        _add_common_args(parser)
        ns = parser.parse_args(["--backend", "tpu"])
        assert ns.backend is ComputeBackend.TPU
