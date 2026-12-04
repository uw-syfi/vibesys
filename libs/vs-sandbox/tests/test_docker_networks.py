"""The operator's Docker networks: the setting's syntax and what a started container joins.

Containers start on ``FakeDockerEngine``, which holds only the networks a test
creates and fails ``docker run --network`` for any other, as the daemon does.
"""

from collections.abc import Callable
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from vs_sandbox.api import (
    DOCKER_NETWORKS_ENV,
    DockerNetworkSettingError,
    DockerNetworkUnavailableError,
    DockerSandbox,
    MacAddress,
    NetworkAttachment,
    parse_network_attachments,
)
from vs_sandbox.api.testing import FakeDockerEngine
from vs_sim.api import DISCARD
from vs_sim.api.testing import FakePipedProcessLauncher, SimThreads

_LICENSED_MAC = "02:00:00:f9:a1:35"

_names = st.from_regex(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,20}", fullmatch=True)
# Unicast: the low bit of the first octet is clear.
_macs = st.builds(
    lambda first, rest: ":".join(f"{octet:02x}" for octet in (first & 0xFE, *rest)),
    st.integers(0, 255),
    st.lists(st.integers(0, 255), min_size=5, max_size=5),
)
_attachment_lists = st.lists(
    st.tuples(_names, st.none() | _macs), max_size=4, unique_by=lambda entry: entry[0]
)


@given(_attachment_lists, st.sampled_from([str.lower, str.upper]))
def test_a_setting_reads_back_as_the_attachments_it_names_in_order(
    entries: list[tuple[str, str | None]], letter_case: Callable[[str], str]
) -> None:
    text = ", ".join(name if mac is None else f"{name}@{letter_case(mac)}" for name, mac in entries)

    attachments = parse_network_attachments(text)

    assert attachments == tuple(
        NetworkAttachment(name, None if mac is None else MacAddress(mac)) for name, mac in entries
    )


@pytest.mark.parametrize("text", ["", "   "])
def test_an_empty_setting_attaches_nothing(text: str) -> None:
    assert parse_network_attachments(text) == ()


@pytest.mark.parametrize(
    ("text", "named"),
    [
        ("-egress", "'-egress'"),
        ("egress,", "''"),
        ("lic@02:00:00:f9:a1", "'lic@02:00:00:f9:a1'"),
        ("lic@02-00-00-f9-a1-35", "'lic@02-00-00-f9-a1-35'"),
        ("lic@01:00:5e:00:00:01", "multicast"),
        ("lic@", "'lic@'"),
        ("egress,egress", "'egress' is named twice"),
    ],
)
def test_a_malformed_setting_is_refused_naming_the_variable_and_the_entry(
    text: str, named: str
) -> None:
    with pytest.raises(DockerNetworkSettingError) as caught:
        parse_network_attachments(text)

    assert DOCKER_NETWORKS_ENV in str(caught.value)
    assert named in str(caught.value)


def _engine(tmp_path: Path) -> FakeDockerEngine:
    return FakeDockerEngine(tmp_path / "engine", launcher=FakePipedProcessLauncher())


def _sandbox(
    tmp_path: Path, engine: FakeDockerEngine, networks: tuple[NetworkAttachment, ...] | None
) -> DockerSandbox:
    return DockerSandbox(
        host_workspace=str(tmp_path / "workspace"),
        image="test-image",
        # The engine's agent already has these ids, so no remap runs.
        agent_uid=1000,
        agent_gid=1000,
        docker=engine,
        threads=SimThreads(),
        networks=networks,
    )


def test_a_container_joins_every_network_with_the_fixed_address_on_the_internal_one(
    tmp_path: Path,
) -> None:
    engine = _engine(tmp_path)
    engine.holds_network("egress", internal=False)
    engine.holds_network("license", internal=True)
    sandbox = _sandbox(
        tmp_path, engine, parse_network_attachments(f"egress,license@{_LICENSED_MAC}")
    )

    sandbox.start(output=DISCARD)
    try:
        (container,) = engine.containers()
        assert container.networks == {"egress": None, "license": _LICENSED_MAC}
    finally:
        sandbox.stop()


def test_containers_join_the_networks_the_operator_variable_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(tmp_path)
    engine.holds_network("egress", internal=False)
    engine.holds_network("license", internal=True)
    monkeypatch.setenv(DOCKER_NETWORKS_ENV, f"egress,license@{_LICENSED_MAC}")
    sandbox = _sandbox(tmp_path, engine, networks=None)

    sandbox.start(output=DISCARD)
    try:
        (container,) = engine.containers()
        assert container.networks == {"egress": None, "license": _LICENSED_MAC}
    finally:
        sandbox.stop()


def test_without_networks_a_container_joins_the_default_network_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _engine(tmp_path)
    monkeypatch.delenv(DOCKER_NETWORKS_ENV, raising=False)
    sandbox = _sandbox(tmp_path, engine, networks=None)

    sandbox.start(output=DISCARD)
    try:
        (container,) = engine.containers()
        assert container.networks == {}
        (run,) = [call for call in engine.calls if call[1] == "run"]
        assert "--network" not in run
    finally:
        sandbox.stop()


def test_a_fixed_address_on_a_network_that_carries_traffic_is_refused_before_any_container(
    tmp_path: Path,
) -> None:
    engine = _engine(tmp_path)
    engine.holds_network("egress", internal=False)
    sandbox = _sandbox(tmp_path, engine, parse_network_attachments(f"egress@{_LICENSED_MAC}"))

    with pytest.raises(DockerNetworkUnavailableError, match="not internal"):
        sandbox.start(output=DISCARD)

    assert engine.containers() == ()
    assert not any(call[1] == "run" for call in engine.calls)


def test_a_missing_network_is_refused_before_any_container_naming_it(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    engine.holds_network("license", internal=True)
    sandbox = _sandbox(tmp_path, engine, parse_network_attachments("egress,license"))

    with pytest.raises(DockerNetworkUnavailableError, match=r"'egress'.*not found"):
        sandbox.start(output=DISCARD)

    assert engine.containers() == ()


def test_a_malformed_operator_variable_fails_when_the_sandbox_is_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(DOCKER_NETWORKS_ENV, "license@not-a-mac")

    with pytest.raises(DockerNetworkSettingError, match="license@not-a-mac"):
        _sandbox(tmp_path, _engine(tmp_path), networks=None)
