"""Vanne thermostatique bloquée ouverte : détection pendant la chauffe, allers-retours, consigne rendue."""

import time

from homeassistant.core import HomeAssistant

from custom_components.heating_curve_optimizer import optimizer as opt

from .test_integration import _pilot_entry


async def test_stuck_valve_is_exercised_and_target_restored(hass: HomeAssistant, vicare, monkeypatch):
    monkeypatch.setattr(opt, "UNSTICK_STEP_S", 0)
    calls = []

    def set_temperature(call):
        calls.append(call.data["temperature"])
        st = hass.states.get(call.data["entity_id"])
        hass.states.async_set(call.data["entity_id"], st.state, {**st.attributes, "temperature": call.data["temperature"]})

    hass.services.async_register("climate", "set_temperature", set_temperature)
    entry = await _pilot_entry(hass, rooms_demand=False)
    optimizer = entry.runtime_data
    attrs = {"current_temperature": 23.9, "temperature": 17, "hvac_action": "idle", "min_temp": 5, "max_temp": 30,
             "friendly_name": "Chambre"}
    hass.states.async_set("climate.chambre", "heat", attrs)
    now = time.time()
    optimizer._room_points["climate.chambre"] = [(now - (9 - i) * 600, 22.8 + 0.12 * i, 17.0) for i in range(9)]
    await optimizer._async_watch_valves()
    assert optimizer.data["unstick"]["entity"] == "climate.chambre"
    await optimizer._unstick_task
    await hass.async_block_till_done()
    assert calls == [30, 5, 30, 5, 30, 5, 17]
    assert hass.states.get("climate.chambre").attributes["temperature"] == 17
    assert not optimizer.data.get("unstick") and optimizer.data["unstick_check"]["entity"] == "climate.chambre"

    # une manœuvre par jour au plus
    optimizer._room_points["climate.chambre"] = [(now - (9 - i) * 600, 22.8 + 0.12 * i, 17.0) for i in range(9)]
    await optimizer._async_watch_valves()
    assert not optimizer.data.get("unstick")

    # une heure après, la pièce redescend : vanne débloquée
    optimizer.data["unstick_check"]["t"] -= 3700
    hass.states.async_set("climate.chambre", "heat", {**attrs, "current_temperature": 22.0})
    await optimizer._async_watch_valves()
    assert "unstick_check" not in optimizer.data
    await hass.config_entries.async_unload(entry.entry_id)


async def test_target_set_by_schedule_during_strokes_is_kept(hass: HomeAssistant, vicare, monkeypatch):
    monkeypatch.setattr(opt, "UNSTICK_STEP_S", 0)
    entry = await _pilot_entry(hass, rooms_demand=False)
    optimizer = entry.runtime_data
    hass.states.async_set("climate.chambre", "heat", {"current_temperature": 24, "temperature": 17})
    optimizer.data["unstick"] = {"entity": "climate.chambre", "orig": 17, "t": time.time(), "strokes": [30, 5]}
    from homeassistant.helpers.event import async_track_state_change_event

    unsub = async_track_state_change_event(hass, ["climate.chambre"], optimizer._on_unstick_target)
    hass.states.async_set("climate.chambre", "heat", {"current_temperature": 24, "temperature": 19})  # planning
    await hass.async_block_till_done()
    unsub()
    assert optimizer.data["unstick"]["orig"] == 19
    optimizer.data.pop("unstick")
    await hass.config_entries.async_unload(entry.entry_id)


async def test_no_manoeuvre_in_sun_or_without_vicare(hass: HomeAssistant, vicare, monkeypatch):
    from .conftest import OUTSIDE

    monkeypatch.setattr(opt, "UNSTICK_STEP_S", 0)
    entry = await _pilot_entry(hass, rooms_demand=False)
    optimizer = entry.runtime_data
    hass.states.async_set("climate.chambre", "heat", {"current_temperature": 21.1, "temperature": 17,
                                                       "hvac_action": "idle", "friendly_name": "Chambre"})
    now = time.time()

    def rising():
        optimizer._room_points["climate.chambre"] = [(now - (9 - i) * 600, 19.5 + 0.2 * i, 17.0) for i in range(9)]

    # de jour, couverture inconnue (12/12/2026) : rien
    hass.states.async_set("sun.sun", "above_horizon", {"elevation": 20})
    rising()
    await optimizer._async_watch_valves()
    assert not optimizer.data.get("unstick")
    # nuit, mais ViCare déconnecté (température extérieure indisponible) : rien
    hass.states.async_set("sun.sun", "below_horizon", {"elevation": -10})
    hass.states.async_set(OUTSIDE, "unavailable")
    rising()
    await optimizer._async_watch_valves()
    assert not optimizer.data.get("unstick")
    # contrôle : la nuit, ViCare connecté, la même montée déclenche la manœuvre
    hass.states.async_set(OUTSIDE, "3.0")
    rising()
    await optimizer._async_watch_valves()
    assert optimizer.data.get("unstick")
    await optimizer._unstick_task
    await hass.config_entries.async_unload(entry.entry_id)
