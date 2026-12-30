"""Date de retour prévue : la chaudière à l'arrêt est relancée assez tôt pour une maison chaude à l'arrivée."""

from __future__ import annotations

from datetime import UTC, datetime

from homeassistant.components.datetime import DateTimeEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import OptimizerConfigEntry
from .entity import OptimizerEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: OptimizerConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([ReturnDateTime(entry.runtime_data)])


class ReturnDateTime(OptimizerEntity, DateTimeEntity):
    _attr_icon = "mdi:home-clock"

    def __init__(self, optimizer) -> None:
        super().__init__(optimizer, "return_at")

    @property
    def native_value(self) -> datetime | None:
        plan = self.optimizer.return_plan
        return datetime.fromtimestamp(plan["at"], UTC) if plan else None

    @property
    def extra_state_attributes(self) -> dict:
        start = self.optimizer.preheat_start
        return {"relance_estimee": datetime.fromtimestamp(start, UTC).isoformat() if start else None}

    async def async_set_value(self, value: datetime) -> None:
        try:
            await self.optimizer.async_set_return(value.timestamp())
        except ValueError as err:
            raise HomeAssistantError(self.optimizer.tr(str(err))) from err
