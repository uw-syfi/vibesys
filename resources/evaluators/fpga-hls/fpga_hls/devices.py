"""Target devices and their capacity per resource class.

Public API: ``ResourceClass``, ``Device``, ``device``, ``DEVICES``.

The table is the evaluator's one source of truth for capacity. Reports also print
an available-resources block, but a verdict never reads it, so a tool that
misreports capacity cannot move the feasibility line.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping


class ResourceClass(StrEnum):
    """A kind of on-chip resource that a design consumes and a device bounds."""

    LUT = "lut"
    FF = "ff"
    DSP = "dsp"
    BRAM_18K = "bram_18k"
    URAM = "uram"


# Hard blocks: synthesis binds them exactly, so their estimate is what implementation
# uses. Fabric (LUT, FF) estimates are routinely pessimistic and only implementation
# settles them.
HARD_BLOCKS = frozenset({ResourceClass.DSP, ResourceClass.BRAM_18K, ResourceClass.URAM})


@dataclass(frozen=True)
class Device:
    """One FPGA part and its capacity per resource class."""

    part: str
    description: str
    capacity: Mapping[ResourceClass, int]

    def __post_init__(self) -> None:
        """Refuse a device that leaves any resource class without a capacity."""
        missing = set(ResourceClass) - set(self.capacity)
        if missing:
            names = ", ".join(sorted(missing))
            message = f"device {self.part} has no capacity for {names}"
            raise ValueError(message)


def _device(part: str, description: str, **capacity: int) -> Device:
    return Device(
        part=part,
        description=description,
        capacity=MappingProxyType({ResourceClass(k): v for k, v in capacity.items()}),
    )


DEVICES: Mapping[str, Device] = MappingProxyType(
    {
        d.part: d
        for d in (
            _device(
                "xc7a35tcpg236-1",
                "Artix-7 35T (Digilent Basys 3)",
                lut=20800,
                ff=41600,
                dsp=90,
                bram_18k=100,
                uram=0,
            ),
            _device(
                "xck26-sfvc784-2LV-c",
                "Zynq UltraScale+ K26 (Kria KV260)",
                lut=117120,
                ff=234240,
                dsp=1248,
                bram_18k=288,
                uram=64,
            ),
        )
    }
)


class UnknownDeviceError(ValueError):
    """The requested part is not in the device table."""


def device(part: str) -> Device:
    """Return the table entry for ``part``, refusing any part the table does not list."""
    try:
        return DEVICES[part]
    except KeyError:
        known = ", ".join(sorted(DEVICES))
        message = f"part {part!r} is not in the device table; known parts: {known}"
        raise UnknownDeviceError(message) from None
