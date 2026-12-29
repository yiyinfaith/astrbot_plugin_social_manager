"""AstrBot 支持的几种沙盒，各有一个驱动。"""

from .base import Driver
from .cua import CuaDriver
from .neo import NeoDriver
from .shipyard import ShipyardDriver

DRIVERS: dict[str, type[Driver]] = {
    x.kind: x for x in (CuaDriver, NeoDriver, ShipyardDriver)
}

__all__ = ["DRIVERS", "Driver"]
