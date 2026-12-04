"""Docker networks the operator attaches every agent container to.

Some tools inside an agent container are licensed to a machine by a network
interface's hardware (MAC) address: AMD Vitis's node-locked licenses are the
case this exists for. Docker gives every container a fresh random MAC, so such
a license never matches. The operator therefore names, in
:data:`NETWORKS_ENV`, the Docker networks every agent container joins, and
may fix the container's MAC address on any of them:

    VIBESYS_DOCKER_NETWORKS=vibesys-egress,vibesys-license@02:00:00:f9:a1:35

Every container of a run, and of every run on the machine, then carries the
same MAC. Two interfaces with one MAC on one network confuse the network's
bridge, which may deliver one container's traffic to the other, so a network
that carries a fixed MAC must be ``--internal`` (no traffic leaves it, and the
tools only read the address). :func:`require_attachable` checks that, and that
every network exists, before a container is created. The container reaches the
outside through the other networks, whose addresses Docker assigns.

The networks are the operator's: VibeSys never creates or removes them. With
the variable unset, a container joins Docker's default network, as before.
This module is the single owner of the setting's syntax and of the
``docker run`` arguments it becomes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from vs_sim.api import DISCARD, ProcessTimeoutError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from vs_sandbox.docker_cli import DockerCli

#: The operator variable naming the networks every agent container joins.
NETWORKS_ENV = "VIBESYS_DOCKER_NETWORKS"

_ENTRY_SEPARATOR = ","
_MAC_SEPARATOR = "@"
_NETWORK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_MAC_ADDRESS = re.compile(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}")
_MULTICAST_BIT = 0x01
_INSPECT_TIMEOUT_S = 30


class DockerNetworkSettingError(ValueError):
    """The operator's :data:`NETWORKS_ENV` value is malformed; the message names the entry."""


class DockerNetworkUnavailableError(RuntimeError):
    """A network the operator named cannot be attached; raised before any container exists."""


@dataclass(frozen=True)
class MacAddress:
    """A unicast Ethernet address, six lowercase hex pairs joined by colons."""

    value: str

    @classmethod
    def parse(cls, text: str) -> MacAddress:
        """Read *text* (any case); raise ``ValueError`` unless it is a unicast MAC address."""
        value = text.strip().lower()
        if _MAC_ADDRESS.fullmatch(value) is None:
            message = f"{text!r} is not a MAC address of six hex pairs such as 02:00:00:00:00:01"
            raise ValueError(message)
        if int(value[:2], 16) & _MULTICAST_BIT:
            message = f"{text!r} is a multicast address; an interface needs a unicast one"
            raise ValueError(message)
        return cls(value)


@dataclass(frozen=True)
class NetworkAttachment:
    """One Docker network an agent container joins, optionally with a fixed MAC address."""

    network: str
    mac_address: MacAddress | None = None

    def run_arguments(self) -> tuple[str, ...]:
        """The ``docker run`` flag and value that attach a container to this network."""
        spec = f"name={self.network}"
        if self.mac_address is not None:
            spec += f",mac-address={self.mac_address.value}"
        return ("--network", spec)


def parse_network_attachments(text: str) -> tuple[NetworkAttachment, ...]:
    """Read a :data:`NETWORKS_ENV` value: ``NAME[@MAC]`` entries separated by commas.

    An empty or blank value attaches nothing. Raises
    :class:`DockerNetworkSettingError` naming the variable and the bad entry for
    an invalid network name, an invalid MAC address, a network named twice, or
    more than one fixed MAC (an interface the license reads is one address).
    """
    if not text.strip():
        return ()
    attachments: list[NetworkAttachment] = []
    for raw in text.split(_ENTRY_SEPARATOR):
        entry = raw.strip()
        network, separator, mac_text = entry.partition(_MAC_SEPARATOR)
        if _NETWORK_NAME.fullmatch(network) is None:
            message = (
                f"{NETWORKS_ENV}: entry {entry!r} does not start with a Docker network name"
                " (letters, digits, '_', '.', '-')"
            )
            raise DockerNetworkSettingError(message)
        mac_address = None
        if separator:
            try:
                mac_address = MacAddress.parse(mac_text)
            except ValueError as error:
                message = f"{NETWORKS_ENV}: entry {entry!r}: {error}"
                raise DockerNetworkSettingError(message) from error
        if any(attachment.network == network for attachment in attachments):
            message = f"{NETWORKS_ENV}: network {network!r} is named twice"
            raise DockerNetworkSettingError(message)
        attachments.append(NetworkAttachment(network, mac_address))
    return tuple(attachments)


def operator_network_attachments(environ: Mapping[str, str]) -> tuple[NetworkAttachment, ...]:
    """The attachments *environ*'s :data:`NETWORKS_ENV` names; none when it is unset."""
    return parse_network_attachments(environ.get(NETWORKS_ENV, ""))


def network_run_arguments(attachments: Sequence[NetworkAttachment]) -> list[str]:
    """The ``docker run`` arguments that attach a container to every network in *attachments*."""
    return [argument for attachment in attachments for argument in attachment.run_arguments()]


def require_attachable(docker: DockerCli, attachments: Sequence[NetworkAttachment]) -> None:
    """Raise :class:`DockerNetworkUnavailableError` unless every network can take its container.

    Every named network must exist, and one that carries a fixed MAC address
    must be internal (see the module docstring). Pure observation: nothing is
    created, so a caller runs this before ``docker run``.
    """
    for attachment in attachments:
        internal = _inspect_internal(docker, attachment.network)
        if attachment.mac_address is not None and not internal:
            message = (
                f"{NETWORKS_ENV} fixes MAC address {attachment.mac_address.value} on Docker"
                f" network {attachment.network!r}, which is not internal. Every agent container"
                " carries that address, and containers sharing one address on a network that"
                " carries traffic disrupt each other. Create the network with"
                f" `docker network create --internal {attachment.network}`, and reach the"
                f" outside through another network in {NETWORKS_ENV}."
            )
            raise DockerNetworkUnavailableError(message)


def _inspect_internal(docker: DockerCli, network: str) -> bool:
    """Whether Docker network *network* is internal; raise if it cannot be read."""
    command = ["docker", "network", "inspect", "--format", "{{.Internal}}", network]
    try:
        result = docker.run(command, timeout_seconds=_INSPECT_TIMEOUT_S, output=DISCARD)
    except (OSError, ProcessTimeoutError) as error:
        message = f"could not inspect Docker network {network!r} named in {NETWORKS_ENV}: {error}"
        raise DockerNetworkUnavailableError(message) from error
    answer = result.stdout.strip()
    if result.returncode != 0 or answer not in {"true", "false"}:
        detail = (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
        message = (
            f"Docker network {network!r} named in {NETWORKS_ENV} is not available: {detail}."
            f" Create it with `docker network create {network}` (add `--internal` for the"
            " network that carries a fixed MAC address)."
        )
        raise DockerNetworkUnavailableError(message)
    return answer == "true"
