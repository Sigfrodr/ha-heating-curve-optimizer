"""Interrupteur ajustement automatique (éteint = simulation)."""

from __future__ import annotations

from datetime import UTC, datetime

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import OptimizerConfigEntry
from .entity import OptimizerEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: OptimizerConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([
        AutoAdjustSwitch(entry.runtime_data), LegionellaSwitch(entry.runtime_data), BoostSwitch(entry.runtime_data),
    ])


class AutoAdjustSwitch(OptimizerEntity, SwitchEntity):
    _attr_icon = "mdi:auto-fix"

    def __init__(self, optimizer) -> None:
        super().__init__(optimizer, "auto")

    @property
    def is_on(self) -> bool:
        return self.optimizer.auto

    async def async_turn_on(self, **kwargs) -> None:
        await self.optimizer.async_set_auto(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.optimizer.async_set_auto(False)


class LegionellaSwitch(OptimizerEntity, SwitchEntity):
    _attr_icon = "mdi:water-thermometer"

    def __init__(self, optimizer) -> None:
        super().__init__(optimizer, "legionella")

    @property
    def is_on(self) -> bool:
        return self.optimizer.legionella

    async def async_turn_on(self, **kwargs) -> None:
        await self.optimizer.async_set_legionella(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.optimizer.async_set_legionella(False)


class BoostSwitch(OptimizerEntity, SwitchEntity):
    """Relève la courbe le temps de réchauffer la maison ; s'éteint seul."""

    _attr_icon = "mdi:rocket-launch"

    def __init__(self, optimizer) -> None:
        super().__init__(optimizer, "boost")

    @property
    def is_on(self) -> bool:
        boost = self.optimizer.boost
        return bool(boost and not boost.get("ending"))

    @property
    def extra_state_attributes(self) -> dict:
        boost, eta = self.optimizer.boost or {}, self.optimizer.boost_eta
        return {
            "decalage_origine": boost.get("shift"),
            "decalage_boost": boost.get("boosted"),
            "fin_estimee": datetime.fromtimestamp(eta, UTC).isoformat() if eta else None,
        }

    async def async_turn_on(self, **kwargs) -> None:
        try:
            await self.optimizer.async_start_boost("demandé")
        except ValueError as err:
            raise HomeAssistantError(self.optimizer.tr(str(err))) from err

    async def async_turn_off(self, **kwargs) -> None:
        await self.optimizer.async_stop_boost("arrêt demandé")
