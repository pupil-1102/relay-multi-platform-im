"""Driver registry.

Adding a real driver is intentionally a two-step change:

1. Implement :class:`bridge.app.drivers.base.Driver` in a new module.
2. Add it to :data:`DRIVER_FACTORIES` below.

Then set ``BRIDGE_DRIVER=<name>``. No contract, route or service code changes.
"""
from __future__ import annotations

from typing import Callable

from ..config import ConfigError, Settings
from .base import (
    Driver,
    DriverCapabilities,
    DriverContact,
    DriverConversation,
    DriverHealth,
    DriverMember,
    DriverMessage,
    DriverMessagePage,
    DriverResource,
    DriverResourceBytes,
    DriverResourceStream,
    DriverSelf,
    DriverSendFileResult,
    DriverSendResult,
)
from .mock import MockDriver
from .windows_ocr import WindowsOcrDriver

DriverFactory = Callable[[Settings], Driver]

#: name -> factory. The key is what ``BRIDGE_DRIVER`` selects.
DRIVER_FACTORIES: dict[str, DriverFactory] = {
    "mock": MockDriver.from_settings,
    "windows-ocr": WindowsOcrDriver.from_settings,
}


def register_driver(name: str, factory: DriverFactory) -> None:
    """Register a driver factory at import time (used by real drivers)."""
    key = name.strip().lower()
    if not key:
        raise ConfigError("driver 名称不能为空")
    DRIVER_FACTORIES[key] = factory


def available_drivers() -> tuple[str, ...]:
    return tuple(sorted(DRIVER_FACTORIES))


def create_driver(settings: Settings) -> Driver:
    """Instantiate the driver named by ``BRIDGE_DRIVER``; unknown names abort."""
    name = settings.driver_name
    factory = DRIVER_FACTORIES.get(name)
    if factory is None:
        raise ConfigError(
            f"未知 BRIDGE_DRIVER={name!r}；已注册: {', '.join(available_drivers()) or '(无)'}"
        )
    return factory(settings)


__all__ = [
    "DRIVER_FACTORIES",
    "Driver",
    "DriverCapabilities",
    "DriverContact",
    "DriverConversation",
    "DriverFactory",
    "DriverHealth",
    "DriverMember",
    "DriverMessage",
    "DriverMessagePage",
    "DriverResource",
    "DriverResourceBytes",
    "DriverResourceStream",
    "DriverSelf",
    "DriverSendFileResult",
    "DriverSendResult",
    "MockDriver",
    "WindowsOcrDriver",
    "available_drivers",
    "create_driver",
    "register_driver",
]
