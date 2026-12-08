"""Registry of trading systems: order-based :class:`TradingSystem` instances and legacy (system-1) adapters."""

from __future__ import annotations

import threading

from ..logging_setup import get_logger, is_dev_mode
from .base import TradingSystem
from .legacy import LegacyStrategySystem

logger = get_logger(__name__)

AnySystem = TradingSystem | LegacyStrategySystem


class UnknownSystemError(KeyError):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name

    def __str__(self) -> str:
        return f"unknown trading system: {self.name!r}"


class SystemRegistry:
    def __init__(self) -> None:
        self._systems: dict[str, AnySystem] = {}
        self._lock = threading.Lock()

    def register(self, system: AnySystem) -> AnySystem:
        if isinstance(system, TradingSystem):
            type(system).check_definition()
        elif not isinstance(system, LegacyStrategySystem):
            raise TypeError(f"{system!r} is not a TradingSystem or LegacyStrategySystem")
        with self._lock:
            existing = self._systems.get(system.name)
            if existing is not None and existing is not system and type(existing) is not type(system):
                raise ValueError(f"trading system name {system.name!r} already registered")
            self._systems[system.name] = system
        if is_dev_mode():
            logger.debug("trading system registered: %s v%d (%s)", system.name, system.version, system.kind)
        return system

    def get(self, name: str) -> AnySystem:
        try:
            return self._systems[name]
        except KeyError:
            raise UnknownSystemError(name) from None

    def all(self) -> list[AnySystem]:
        return list(self._systems.values())

    def names(self) -> list[str]:
        return list(self._systems)

    def __contains__(self, name: object) -> bool:
        return name in self._systems


default_registry = SystemRegistry()


def register(system: AnySystem) -> AnySystem:
    return default_registry.register(system)


def get(name: str) -> AnySystem:
    return default_registry.get(name)


def all() -> list[AnySystem]:  # noqa: A001
    return default_registry.all()


def _register_builtins() -> None:
    from .legacy import stddev_channel_system
    from .price_blocks import PriceBlocksSystem

    default_registry.register(stddev_channel_system())
    default_registry.register(PriceBlocksSystem())


_register_builtins()

__all__ = ["AnySystem", "SystemRegistry", "UnknownSystemError", "all", "default_registry", "get", "register"]
