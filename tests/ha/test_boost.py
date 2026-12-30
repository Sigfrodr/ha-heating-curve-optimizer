"""Boost : décalage relevé le temps que la maison se réchauffe, puis rendu quoi qu'il arrive."""

import time

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .conftest import CLIMATE, SHIFT
from .test_integration import _pilot_entry

SWITCH = "switch.optimiseur_courbe_de_chauffe_boost_de_chauffage"


class Boiler:
    """ViCare simulé : le décalage écrit n'est visible qu'au relevé suivant, et se perd hors ligne."""

    def __init__(self, hass):
        self.hass, self.online, self.shift, self.writes = hass, True, 25.0, []

        async def set_value(call):
            self.writes.append(call.data["value"])
            if self.online and call.data["entity_id"] == SHIFT:
                self.shift = call.data["value"]

        hass.services.async_register("number", "set_value", set_value)

    def poll(self):
        self.hass.states.async_set(SHIFT, str(self.shift))


def _room(hass, room, target=21, program="comfort", state="auto"):
    st = hass.states.get(CLIMATE)
    hass.states.async_set(CLIMATE, state, {
        **st.attributes, "room_temperature": room, "temperature": target, "active_vicare_program": program})


async def _setup(hass, room=15.5):
    entry = await _pilot_entry(hass, rooms_demand=True)
    boiler = Boiler(hass)
    _room(hass, room)
    await entry.runtime_data._async_sample()
    return entry, entry.runtime_data, boiler


async def _switch(hass, service):
    await hass.services.async_call("switch", service, {"entity_id": SWITCH}, blocking=True)


async def test_boost_until_room_is_warm(hass: HomeAssistant, vicare):
    entry, opt, boiler = await _setup(hass)
    opt.data["samples"] = kept = [{"t": time.time(), "outside": 5, "room": 20.7, "target": 21}]
    await _switch(hass, "turn_on")
    assert boiler.shift == 35 and hass.states.get(SWITCH).state == "on"
    boiler.poll()
    await opt._async_sample()
    assert opt.status == "boost en cours (mesure ignorée)" and opt.data["samples"] == kept
    await opt.async_evaluate()  # nuit : ne propose rien à partir du décalage relevé
    assert opt.data["last_proposal"] is None and opt.computed_curve() is None
    _room(hass, 20.5)
    await opt._async_sample()
    assert boiler.shift == 25 and hass.states.get(SWITCH).state == "off"
    boiler.poll()
    await opt._async_sample()
    assert opt.boost is None and boiler.writes == [35, 25]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_boost_retries_when_vicare_is_offline(hass: HomeAssistant, vicare):
    entry, opt, boiler = await _setup(hass)
    boiler.online = False
    await _switch(hass, "turn_on")
    boiler.poll()
    boiler.online = True
    await opt._async_sample()
    boiler.poll()
    assert boiler.shift == 35
    boiler.online = False  # ordre de retour perdu : répété
    await _switch(hass, "turn_off")
    boiler.poll()
    await opt._async_sample()
    assert boiler.shift == 35 and opt.boost["ending"]
    boiler.online = True
    await opt._async_sample()
    boiler.poll()
    await opt._async_sample()
    assert boiler.shift == 25 and opt.boost is None
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("case", ["durée", "arrêt", "manuel", "courbe"])
async def test_boost_other_endings(hass: HomeAssistant, vicare, case):
    entry, opt, boiler = await _setup(hass)
    await _switch(hass, "turn_on")
    boiler.poll()
    expected = 25
    if case == "durée":
        opt.data["boost"]["since"] -= 25 * 3600
    elif case == "arrêt":
        _room(hass, 15.5, program="standby", state="off")
    elif case == "manuel":  # décalage changé dans ViCare pendant le boost : respecté
        boiler.shift = expected = 28
        boiler.poll()
        await _switch(hass, "turn_off")
    else:  # courbe choisie dans le panneau : elle remplace le boost
        expected = 27
        await opt.async_set_curve(0.2, 27, "réglage manuel")
    await opt._async_sample()
    boiler.poll()
    await opt._async_sample()
    assert boiler.shift == expected and opt.boost is None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_boost_refused_and_capped(hass: HomeAssistant, vicare):
    entry, opt, boiler = await _setup(hass)
    _room(hass, 15.5, program="standby", state="off")
    with pytest.raises(HomeAssistantError):
        await _switch(hass, "turn_on")
    assert boiler.writes == [] and opt.boost is None
    _room(hass, 15.5)
    opt.cfg["shift_max"] = 30.0
    await _switch(hass, "turn_on")
    assert boiler.writes == [30]
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(("option", "room", "boosted"), [(True, 15.5, True), (True, 19.5, False), (False, 15.5, False)])
async def test_boost_on_return(hass: HomeAssistant, vicare, option, room, boosted):
    """Vacances puis veille : une seule absence, même si la veille est récente (29/12/2026)."""
    entry, opt, boiler = await _setup(hass, 20.5)
    opt.cfg["boost_on_return"] = option
    _room(hass, 18.6, 19, "holiday", "off")
    await opt._async_sample()
    opt.data["regime_since"] -= 60 * 3600
    _room(hass, 18.6, None, "standby", "off")
    _room(hass, 18.6, 19, "standby", "off")
    await opt._async_sample()
    opt.data["regime_since"] -= 2 * 3600
    _room(hass, room)
    await opt._async_sample()
    assert opt.data.get("recovery_since") and not opt.data.get("away_since")
    assert bool(opt.boost) is boosted and boiler.writes == ([35] if boosted else [])
    await hass.config_entries.async_unload(entry.entry_id)
