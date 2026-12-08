"""Ajustement automatique : une correction n'est appliquée que si elle sort deux nuits de suite."""

import time
from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant

from custom_components.heating_curve_optimizer.optimizer import confirmed_proposal

from .conftest import SHIFT, SLOPE
from .test_integration import _pilot_entry


def test_confirmed_proposal():
    p = {"slope": 0.7, "shift": 12.0, "new_slope": 0.6, "new_shift": 14.0}
    now = 100 * 3600
    assert confirmed_proposal({"t": now - 24 * 3600, **p}, p, 0, now)
    assert not confirmed_proposal(None, p, 0, now)
    assert not confirmed_proposal({"t": now - 24 * 3600, **p, "new_shift": 13.0}, p, 0, now)  # autre correction
    assert not confirmed_proposal({"t": now - 24 * 3600, **p}, p, now - 3600, now)  # faite avec l'ancienne courbe
    assert not confirmed_proposal({"t": now - 600, **p}, p, 0, now)  # deux clics sur « Évaluer »


async def test_auto_applies_only_on_second_night(hass: HomeAssistant, vicare):
    entry = await _pilot_entry(hass, rooms_demand=True)
    optimizer = entry.runtime_data
    optimizer.data["auto"] = True
    optimizer.data["last_change"] = 0
    hass.states.async_set(SLOPE, "1.4")
    hass.states.async_set(SHIFT, "0")
    now = time.time()
    # pièce nettement trop froide partout : le décalage doit monter
    optimizer.data["samples"] = [
        {"t": now - i * 600, "outside": 5 + (i % 3) * 0.3, "room": 19.0, "target": 20.0} for i in range(60)
    ]
    optimizer._async_apply = AsyncMock()
    await optimizer.async_evaluate()
    assert optimizer.status == "proposition à confirmer la nuit prochaine"
    optimizer._async_apply.assert_not_called()
    optimizer.data["last_proposal"]["t"] -= 24 * 3600  # la nuit suivante, même correction
    await optimizer.async_evaluate()
    optimizer._async_apply.assert_called_once()
    await hass.config_entries.async_unload(entry.entry_id)
