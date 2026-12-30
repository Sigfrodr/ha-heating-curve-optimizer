"""ViCare muet, courbe vérifiée, retour prévu, fin du boost (v0.8.17)."""

import time

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import async_mock_service

from .conftest import CLIMATE
from .test_boost import Boiler, _room, _setup, _switch
from .test_heating_active import _register
from .test_integration import _pilot_entry

RETURN = "datetime.optimiseur_courbe_de_chauffe_retour_prevu"
DHW = "select.vicare_dhw_mode"
REF = "sensor.reference"


def _sensors(hass):
    """Températures rattachées à l'entrée ViCare, comme dans la vraie intégration."""
    registry = er.async_get(hass)
    vicare = hass.config_entries.async_get_entry(registry.async_get(CLIMATE).config_entry_id)
    for key, value in (("supply_temperature", "45"), ("dhw_storage_temperature", "48"), ("burner_modulation", "18")):
        registry.async_get_or_create("sensor", "vicare", key, suggested_object_id=f"vicare_{key}",
                                     translation_key=key, config_entry=vicare)
        hass.states.async_set(f"sensor.vicare_{key}", value)


@pytest.mark.parametrize(("state", "restarted", "quiet", "loud"), [
    ("auto", False, 85, 95), ("off", False, 170, 185), ("auto", True, 55, 65)])
async def test_vicare_silent(hass: HomeAssistant, vicare, state, restarted, quiet, loud):
    _sensors(hass)
    entry = await _pilot_entry(hass, rooms_demand=True)
    opt = entry.runtime_data
    _room(hass, 18.6, state=state)
    await opt._async_sample()
    start = opt.data["vicare_seen"]["t"]
    for minutes, alert in ((quiet, False), (loud, True)):
        opt.data["vicare_seen"]["t"] = start - minutes * 60
        if restarted:
            opt.data["boiler_restarts"] = [{"t": start - minutes * 60, "reason": "", "auto": True}]
        await opt._async_sample()
        assert ("vicare_silent" in opt.data["alerts"]) is alert
    if state == "auto":
        assert opt.status == "ViCare muet (mesure ignorée)"
    opt.data["samples"] = []
    hass.states.async_set("sensor.vicare_supply_temperature", "45.5")  # la passerelle répond de nouveau
    await opt._async_sample()
    assert "vicare_silent" not in opt.data["alerts"]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_silence_not_counted_while_ha_is_down(hass: HomeAssistant, vicare):
    _sensors(hass)
    entry = await _pilot_entry(hass, rooms_demand=True)
    opt = entry.runtime_data
    await opt._async_sample()
    opt.data["vicare_seen"]["t"] -= 5 * 3600
    opt.data["vicare_seen"]["at"] -= 5 * 3600
    await opt._async_sample()
    assert opt.vicare_silent_minutes == 0
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(("ref_after", "frozen"), [("21.0", False), ("20.0", True)])
async def test_frozen_room_needs_reference_move(hass: HomeAssistant, vicare, ref_after, frozen):
    """Pièce stable (référence stable aussi) : la sonde n'est pas figée, pas de coupure de courant."""
    entry = await _pilot_entry(hass, rooms_demand=True)
    opt = entry.runtime_data
    opt.cfg.update({"room_reference": REF, "room_reference_offset": 0.1})
    hass.states.async_set(REF, "20.9")
    _room(hass, 20.5)
    await opt._async_sample()
    opt.data["room_watch"]["since"] -= 4 * 3600
    hass.states.async_set("sensor.vicare_burner_starts", "15470")
    hass.states.async_set(REF, ref_after)
    await opt._async_sample()
    assert bool(opt.data.get("room_frozen")) is frozen
    await hass.config_entries.async_unload(entry.entry_id)


async def test_lost_curve_is_rewritten(hass: HomeAssistant, vicare):
    entry, opt, boiler = await _setup(hass, 20.5)
    boiler.online = False
    await opt.async_set_curve(0.2, 26, "réglage manuel")
    boiler.poll()
    await opt._async_sample()
    assert boiler.writes == [26]  # trop tôt pour conclure
    opt.data["curve_check"]["t"] -= 600
    boiler.online = True
    await opt._async_sample()
    boiler.poll()
    assert boiler.shift == 26 and boiler.writes == [26, 26]
    opt.data["curve_check"]["t"] -= 600
    await opt._async_sample()
    assert opt.data["curve_check"] is None and len(boiler.writes) == 2
    await hass.config_entries.async_unload(entry.entry_id)


async def test_curve_check_gives_up_or_respects_manual_change(hass: HomeAssistant, vicare):
    entry, opt, boiler = await _setup(hass, 20.5)
    boiler.online = False
    await opt.async_set_curve(0.2, 26, "réglage manuel")
    for _ in range(8):
        if opt.data["curve_check"]:
            opt.data["curve_check"]["t"] -= 600
        await opt._async_sample()
    assert opt.data["curve_check"] is None and len(boiler.writes) == 6
    boiler.online = True
    await opt.async_set_curve(0.2, 27, "réglage manuel")
    boiler.shift = 22.0  # changé dans ViCare entre-temps
    boiler.poll()
    opt.data["curve_check"]["t"] -= 600
    await opt._async_sample()
    assert opt.data["curve_check"] is None and boiler.shift == 22
    await hass.config_entries.async_unload(entry.entry_id)


async def test_failed_write_is_retried(hass: HomeAssistant, vicare):
    entry, opt, boiler = await _setup(hass, 20.5)

    async def fail(call):
        raise ValueError("ViCare")

    hass.services.async_register("number", "set_value", fail)
    with pytest.raises(ValueError):
        await opt.async_set_curve(0.2, 26, "réglage manuel")
    boiler = Boiler(hass)
    opt.data["curve_check"]["t"] -= 600
    await opt._async_sample()
    assert boiler.shift == 26
    await hass.config_entries.async_unload(entry.entry_id)


async def test_boost_during_pending_curve_restores_new_shift(hass: HomeAssistant, vicare):
    entry, opt, boiler = await _setup(hass)
    await opt.async_set_curve(0.2, 26, "réglage manuel")  # pas encore relu
    await _switch(hass, "turn_on")
    assert opt.boost["shift"] == 26 and boiler.shift == 36
    await hass.config_entries.async_unload(entry.entry_id)


async def test_boost_goes_on_at_night_and_estimates_end(hass: HomeAssistant, vicare):
    hass.states.async_set("number.vicare_comfort_temperature", "21")
    entry, opt, boiler = await _setup(hass, 17.0)
    await _switch(hass, "turn_on")
    boiler.poll()
    _room(hass, 18.7, target=19, program="reduced")
    await opt._async_sample()
    assert opt.boost and not opt.boost.get("ending")  # 18,5 suffisait avant : consigne de nuit
    opt.data["boost"]["points"] = [[time.time() - 1.9 * 3600, 17.37]]
    opt.data["boost"]["since"] -= 2 * 3600
    await opt._async_sample()
    hours = (opt.boost_eta - time.time()) / 3600
    assert hours == pytest.approx((20.5 - 18.7) / 0.7, abs=0.05)
    assert hass.states.get("switch.optimiseur_courbe_de_chauffe_boost_de_chauffage").attributes["fin_estimee"]
    _room(hass, 20.5)
    await opt._async_sample()
    assert boiler.shift == 25 and opt.data["reheat_rate"] == pytest.approx(1.65, abs=0.05)
    await hass.config_entries.async_unload(entry.entry_id)


async def _set_return(hass, hours):
    from homeassistant.util import dt as dt_util

    await hass.services.async_call("datetime", "set_value", {
        "entity_id": RETURN, "datetime": dt_util.utc_from_timestamp(time.time() + hours * 3600).isoformat()},
        blocking=True)


async def test_preheat_before_return(hass: HomeAssistant, vicare):
    hass.states.async_set("number.vicare_comfort_temperature", "21")
    _register(hass, DHW, "dhw_operating_mode", "off")
    hass.states.async_set(DHW, "off", {"options": ["efficient", "balanced", "off"]})
    entry, opt, _boiler = await _setup(hass, 20.0)
    modes = async_mock_service(hass, "climate", "set_hvac_mode")
    dhw = async_mock_service(hass, "select", "select_option")
    with pytest.raises(HomeAssistantError):
        await _set_return(hass, -1)
    await _set_return(hass, 200)  # saisi avant le départ, chauffage encore en service
    await opt._async_sample()
    assert opt.return_plan and hass.states.get(RETURN).state != "unknown"
    _room(hass, 15.0, program="standby", state="off")
    await opt._async_sample()
    assert not modes
    # 15 → 20,5 °C à 0,6 K/h : 9,2 h, plus 1 h de marge
    assert (opt.return_plan["at"] - opt.preheat_start) / 3600 == pytest.approx(5.5 / 0.6 + 1, abs=0.01)
    await _set_return(hass, 10)
    await opt._async_sample()
    await opt._async_sample()  # pas confirmé : ordre répété
    assert [c.data["hvac_mode"] for c in modes] == ["auto", "auto"]
    assert dhw[0].data["option"] == "balanced"
    _room(hass, 15.0)
    await opt._async_sample()
    assert opt.return_plan is None and len(modes) == 2
    assert hass.states.get(RETURN).state == "unknown"
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("fails", [False, True])
async def test_preheat_edges(hass: HomeAssistant, vicare, fails):
    entry, opt, _boiler = await _setup(hass, 15.0)
    calls = []

    async def mode(call):
        calls.append(call)
        if fails:
            raise ValueError("ViCare")

    hass.services.async_register("climate", "set_hvac_mode", mode)
    _room(hass, 15.0, program="standby", state="off")
    await opt._async_sample()
    assert not calls  # sans date de retour, rien n'est relancé
    await _set_return(hass, 2)
    await opt._async_sample()
    await opt._async_sample()
    assert len(calls) == 2
    opt.data["return_plan"]["at"] = time.time() - 13 * 3600
    await opt._async_sample()
    assert opt.return_plan is None and len(calls) == 2
    await hass.config_entries.async_unload(entry.entry_id)


