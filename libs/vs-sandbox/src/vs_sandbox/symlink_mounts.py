"""External-symlink mount discovery and sandbox lifecycle preparation."""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import TYPE_CHECKING

from vs_sandbox.lifecycle import BeforeReadyContext, SandboxLifecycleHooks, execute_as_root

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from vs_sandbox.execution import CommandResult
from vs_sim.api import DISCARD


@dataclass(frozen=True)
class _SymlinkLifecycleHooks(SandboxLifecycleHooks):
    commands: tuple[str, ...]
    root_commands: tuple[str, ...]

    def before_ready(self, context: BeforeReadyContext) -> None:
        for command in self.commands:
            result = context.sandbox.execute(command, output=DISCARD)
            _require_linked(command, result)
        for command in self.root_commands:
            result = execute_as_root(context.sandbox, command, output=DISCARD)
            _require_linked(command, result)
        save_symlink_commands = getattr(context.sandbox, "save_symlink_commands", None)
        if callable(save_symlink_commands):
            save_symlink_commands([*self.commands, *self.root_commands])


def _require_linked(command: str, result: CommandResult) -> None:
    if result.exit_code != 0:
        message = f"failed to create sandbox symlink with {command!r}: {result.output}"
        raise RuntimeError(message)


def symlink_lifecycle_hooks(
    symlinks: list[tuple[str, str]],
    *,
    root_symlinks: Sequence[tuple[str, str]] = (),
) -> list[SandboxLifecycleHooks]:
    """Create idempotent startup hooks for container-visible symlinks.

    *symlinks* are created as the sandbox's own user. *root_symlinks* are
    created as root, for links where that user cannot write, such as ``/model``;
    one whose path is already a directory fails instead of linking inside it.
    """
    if not symlinks and not root_symlinks:
        return []
    commands = tuple(
        f"ln -sfn {shlex.quote(target)} {shlex.quote(link)}" for link, target in symlinks
    )
    root_commands = tuple(
        f"ln -sfnT {shlex.quote(target)} {shlex.quote(link)}" for link, target in root_symlinks
    )
    return [_SymlinkLifecycleHooks(commands, root_commands)]


@dataclass(frozen=True, slots=True)
class SymlinkMountScope:
    """Where symlink mounts land and which links to leave alone.

    *workspace_root* is where the sandbox mounts the workspace; ancestor
    mounts that preserve nested links live under its ``_mounts`` directory.
    *skip* names links an environment mount already provides.
    """

    workspace_root: str = "/workspace"
    skip: frozenset[str] = frozenset()


def collect_symlink_mounts(
    scan_dir: Path,
    container_prefix: str,
    *,
    bind_mounts: list[tuple[str, str, bool]],
    symlinks: list[tuple[str, str]],
    scope: SymlinkMountScope | None = None,
) -> None:
    """Append mounts and links required for external symlinks in a directory."""
    scope = scope or SymlinkMountScope()
    for child in scan_dir.iterdir():
        if not child.is_symlink():
            continue
        if child.name in scope.skip:
            continue
        target = child.resolve()
        try:
            target.relative_to(scan_dir.resolve())
        except ValueError:
            pass
        else:
            continue

        host_path = find_mount_root(target)
        if host_path == target:
            bind_mounts.append((str(host_path), f"{container_prefix}/{child.name}", True))
        else:
            rel = target.relative_to(host_path)
            ancestor_mount = f"{scope.workspace_root}/_mounts/{child.name}"
            bind_mounts.append((str(host_path), ancestor_mount, True))
            symlinks.append((f"{container_prefix}/{child.name}", f"{ancestor_mount}/{rel}"))


def find_mount_root(target: Path) -> Path:
    """Return the shallowest host root needed to preserve nested external links."""
    if not target.is_dir():
        return target
    needs_ancestor = False
    for path in target.rglob("*"):
        if path.is_symlink():
            link_target = path.parent / path.readlink()
            try:
                link_target.resolve().relative_to(target.resolve())
            except ValueError:
                needs_ancestor = True
                break
    if not needs_ancestor:
        return target
    root = target
    for path in target.rglob("*"):
        if path.is_symlink():
            resolved = (path.parent / path.readlink()).resolve()
            while not str(resolved).startswith(str(root)):
                root = root.parent
    return root


__all__ = [
    "SymlinkMountScope",
    "collect_symlink_mounts",
    "find_mount_root",
    "symlink_lifecycle_hooks",
]
