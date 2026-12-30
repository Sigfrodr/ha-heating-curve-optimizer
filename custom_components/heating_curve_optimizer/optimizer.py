"""Collecte des mesures, évaluation et application de la courbe de chauffe."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import timedelta

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CLIMATE,
    CONF_EVALUATE_AT,
    CONF_HEATING_LIMIT,
    CONF_MAX_AGE_DAYS,
    CONF_LEGIONELLA_MINUTES,
    CONF_LEGIONELLA_TEMP,
    CONF_LEGIONELLA_TIME,
    CONF_LEGIONELLA_WEEKDAY,
    CONF_MIN_PRESSURE,
    CONF_MIN_SAMPLES,
    CONF_NOTIFY,
    CONF_OUTSIDE,
    CONF_PROGRAMS,
    CONF_AUTO_RESTART,
    CONF_BOOST_HOURS,
    CONF_BOOST_ON_RETURN,
    CONF_BOOST_SHIFT,
    CONF_TRV_UNSTICK,
    CONF_BOILER_ENERGY,
    CONF_BOILER_POWER,
    CONF_BOILER_SWITCH,
    CONF_ROOM,
    CONF_ROOM_REFERENCE,
    CONF_ROOM_REFERENCE_OFFSET,
    CONF_STANDBY_TEMP,
    CONF_ROOMS,
    CONF_SAMPLE_MINUTES,
    CONF_SETTLE_MINUTES,
    CONF_SHIFT,
    CONF_SHORT_CYCLE_MINUTES,
    CONF_SLOPE,
    CONF_SOLAR_CLOUD_MAX,
    CONF_SOLAR_FILTER,
    CONF_SOLAR_MIN_ELEVATION,
    CONF_WEATHER,
    DEFAULT_OPTIONS,
    CONF_GAS_PRICE,
    CONF_KWH_PER_M3,
    CONF_REPORT_TIME,
    CONF_REPORT_WEEKDAY,
    CONF_WEEKLY_REPORT,
    CONF_DAILY_CHECK_TIME,
    CONF_MAINTENANCE_MONTHS,
    CONF_OVERCONSUMPTION_RATIO,
    NOTIFY_ACTION_APPLY,
    NOTIFY_ACTION_IGNORE,
    NOTIFY_ACTION_RESTART,
    DOMAIN,
    TUNING_KEYS,
)
from .analysis import (
    AlertInputs,
    BurnerStats,
    RoomReading,
    burner_stats,
    catch_up_since,
    effective_error,
    DIVERGENCE_K,
    DIVERGENCE_MINUTES,
    drop_frozen_samples,
    BOOST_MARGIN_K,
    BOOST_RETURN_MIN_K,
    preheat_hours,
    reheat_rate,
    vicare_silence,
    boost_end_reason,
    long_setback,
    recovery_over,
    drop_warmup_samples,
    warming_up,
    trv_still_stuck,
    valve_check_margin,
    trv_stuck_open,
    evaluate_alerts,
    failsafe_action,
    room_frozen,
    find_recoveries,
    recovery_advice,
)
from .control import balance_rooms, dhw_schedule, gas_cost, thermal_balance, vicare_schedule, weekly_report
from .heating_curve import Proposal, Sample, Settings, bin_samples, compute_proposal, decision_settled
from .messages import translate
from .linky import LinkyError, LinkyImporter
from .settings_spec import EMPTY, FIELDS, SECRETS, SECTIONS, validate
from .insights import (
    bill_forecast,
    calibration_ratio,
    gazpar_monthly,
    kwh_since_monthly,
    expected_gas_kwh,
    heating_limit,
    maintenance_status,
    overconsumption,
    physical_curve,
    pressure_trend,
    slow_leak,
)
from .pilot import HeatingPilot

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
UNSTICK_CYCLES = 3  # allers-retours complets de la vanne (ouverture puis fermeture)
UNSTICK_STEP_S = 120  # le moteur d'une tête Tuya TV02 fait sa course en moins d'une minute
UNSTICK_INTERVAL = 24 * 3600  # une manœuvre par pièce et par jour au plus
UNSTICK_CHECK = 3600  # vérification une heure après
# Jours de chauffe pour se fier au bilan thermique d'une saison : en début de saison (19 à 22 jours
# en novembre 2026), la droite bougeait d'un jour à l'autre ; en dessous, la saison précédente sert.
MODEL_MIN_DAYS = 30
SHIFT_RETRY_SECONDS = 300
HEATING_FILTER_VERSION = 2
DHW_RISE_K = 1.0  # le ballon monte pendant que la pompe tourne : c'est l'eau chaude, pas le chauffage
HEATING_RECENT_SECONDS = 3600
AUTO_CONFIRM_MIN_GAP = 12 * 3600  # deux évaluations nocturnes distinctes, pas deux clics sur « Évaluer »
EARLY_MIN_SAMPLES = 24  # avant le minimum réglé, on évalue dès que l'écart est stable, mais pas sous 4 h de mesures
RESTART_OFF_SECONDS = 30  # coupure de l'alimentation : la chaudière et le Vitotrol (alimenté par le bus) repartent
CURVE_CHECK_SECONDS = 540  # délai avant de contrôler qu'une courbe écrite est bien relue
CURVE_MAX_TRIES = 6
RETURN_GRACE = 12 * 3600  # la date de retour est oubliée 12 h après, si la chaudière n'est jamais repartie
VICARE_LIVE_KEYS = (  # valeurs qui bougent sans cesse quand la passerelle répond
    "supply_temperature", "boiler_supply_temperature", "outside_temperature", "burner_modulation", "burner_starts",
    "dhw_storage_temperature", "hotwater_out_temperature", "hot_water_out_temperature",
)
BOOST_MAX_TRIES = 6  # écritures du décalage relevé, si ViCare ne le confirme pas
AUTO_RESTART_INTERVAL = 86400  # au plus un redémarrage automatique par jour
RESTART_BURNER_WAIT = 1800  # attendre la fin d'un cycle brûleur, 30 min au plus
VICARE_RELOAD_INTERVAL = 900  # rechargement de ViCare sans entités : toutes les 15 min au plus
REFERENCE_MAX_AGE = 3 * 3600  # un détecteur de fumée ne publie parfois sa température que toutes les 3 h
# radiateur électrique à fil pilote : modes qui chauffent, mis en arrêt pendant que le chauffage gaz tourne
ELECTRIC_HOLD_MODES = ("comfort", "comfort_-1", "comfort_-2", "eco")
DRYING_HUMIDITY = 80.0  # au-dessus : séchage après douche, l'électrique garde la main
HEATING_GAS_WINDOW = 3 * 3600  # ViCare ne met à jour ses compteurs de gaz que toutes les ~2 h  # une mesure ne compte que si le chauffage a tourné dans l'heure
SHIFT_MAX_ATTEMPTS = 6


def _sample_error(sample: dict) -> float:
    """Écart retenu : pièce limitante en multi-pièces, sinon sonde de la chaudière."""
    if "eff" in sample:
        return sample["eff"]
    return sample["room"] - sample["target"]


def _ts(value) -> float:
    """Horodatage (s) d'une ligne de statistiques, quel que soit son format."""
    return value if isinstance(value, (int, float)) else value.timestamp()


def confirmed_proposal(previous: dict | None, current: dict, last_change: float, now: float) -> bool:
    """La proposition de cette nuit est-elle la même que celle d'une évaluation précédente, faite avec la
    courbe actuelle et au moins 12 h plus tôt ?"""
    if not previous or float(previous.get("t") or 0) <= last_change or now - float(previous["t"]) < AUTO_CONFIRM_MIN_GAP:
        return False
    return all(abs(float(previous.get(k, -999)) - float(current[k])) < 1e-6 for k in ("slope", "shift", "new_slope", "new_shift"))


def _float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class HeatingCurveOptimizer:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.cfg = {**DEFAULT_OPTIONS, **entry.data, **entry.options}
        self.settings = Settings(**{k: float(self.cfg[k]) for k in TUNING_KEYS})
        self.status = "démarrage"
        self.data: dict = {
            "samples": [],
            "last_change": 0,
            "history": [],
            "last_proposal": None,
            "auto": False,
            "burner": [],
            "alerts": {},
            "legionella": False,
            "legionella_restore": None,
            "legionella_last": None,
            "daily_alerts": {},
            "pressure_days": {},
            "maintenance": None,
            "overconsumption_log": [],
        }
        self._unavailable_since: float | None = None
        self._outside_missing_since: float | None = None
        self._vicare_reload_at = 0.0
        self.pilot = HeatingPilot(self)
        self._store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._pending = None
        self._unsubs: list[Callable[[], None]] = []
        self._listeners: list[Callable[[], None]] = []
        self._own_contexts: list[str] = []
        self._electric_held: dict[str, bool] = {}
        self._room_seen: dict[str, tuple[float, float | None]] = {}  # pièce → (consigne, début du rattrapage)
        self._room_points: dict[str, list[tuple[float, float, float]]] = {}  # pièce → [(t, ambiance, consigne)]
        self._unstick_task: asyncio.Task | None = None

    # ---------------------------------------------------------- cycle de vie

    async def async_start(self) -> None:
        if stored := await self._store.async_load():
            self.data.update(stored)
        if (regime := self.data.get("regime")) and len(regime) == 3:
            regime[1] = str(regime[1]).removesuffix("EnergySaving")  # format v0.7.3, sans relancer la stabilisation
        if self.data.get("heating_filter") != HEATING_FILTER_VERSION:
            # Mesures collectées avec un filtre plus ancien : chaudière à l'arrêt (temps doux), ou
            # pompe allumée pour l'eau chaude seule (la pompe interne sert aussi au ballon)
            self.data["samples"] = []
            self.data.pop("heating_active_at", None)
            self.data["heating_filter"] = HEATING_FILTER_VERSION
            self._save()
        if not self.data.get("frozen_cleanup"):
            # Vitotrol figé le 22/10/2026 : mesures collectées avant l'existence de la détection
            self.data["samples"] = drop_frozen_samples(self.data["samples"])
            self.data["frozen_cleanup"] = True
            self._save()
        if self.data.get("unstick"):
            # HA arrêté pendant une manœuvre de vanne : rendre la consigne de la pièce
            self.hass.async_create_task(self._async_end_unstick())
        if not self.data.get("recovery_cleanup"):
            # Retour du mode vacances le 29/11/2026 à 18:19 : mesures du salon encore sous sa consigne,
            # collectées avant l'existence de la détection de remontée
            back, band = 1795971600, self.settings.deadband
            self.data["samples"] = [
                s for s in self.data["samples"] if s["t"] < back or s["room"] - s["target"] >= -band
            ]
            self.data["recovery_since"] = back  # remontée encore en cours au déploiement : finie à la consigne
            self.data["recovery_cleanup"] = True
            self._save()
        if not self.data.get("warmup_cleanup"):
            # Mesures de relance du matin collectées avant l'existence de la détection (v0.8.14)
            self.data["samples"] = drop_warmup_samples(self.data["samples"], self.settings.deadband)
            self.data["warmup_cleanup"] = True
            self._save()
        if sources := self._heating_activity_entities():
            self._unsubs.append(
                async_track_state_change_event(self.hass, sources, self._on_heating_activity)
            )
        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._async_sample, timedelta(minutes=int(self.cfg[CONF_SAMPLE_MINUTES]))
            )
        )
        hour, minute, second = (int(x) for x in str(self.cfg[CONF_EVALUATE_AT]).split(":"))
        self._unsubs.append(
            async_track_time_change(
                self.hass, self._async_scheduled_evaluate, hour=hour, minute=minute, second=second
            )
        )
        self._unsubs.append(async_call_later(self.hass, 120, self._async_sample))
        hour, minute, second = (int(x) for x in str(self.cfg[CONF_LEGIONELLA_TIME]).split(":"))
        self._unsubs.append(
            async_track_time_change(
                self.hass, self._async_legionella_tick, hour=hour, minute=minute, second=second
            )
        )
        # Montée anti-légionelle interrompue par un redémarrage : remettre la consigne
        self._schedule_legionella_restore()
        hour, minute, second = (int(x) for x in str(self.cfg[CONF_REPORT_TIME]).split(":"))
        self._unsubs.append(
            async_track_time_change(
                self.hass, self._async_report_tick, hour=hour, minute=minute, second=second
            )
        )
        hour, minute, second = (int(x) for x in str(self.cfg[CONF_DAILY_CHECK_TIME]).split(":"))
        self._unsubs.append(
            async_track_time_change(
                self.hass, self._async_daily_checks, hour=hour, minute=minute, second=second
            )
        )
        self._unsubs.append(
            self.hass.bus.async_listen("mobile_app_notification_action", self._async_on_notify_action)
        )
        await self.pilot.async_start()
        self._unsubs.append(async_call_later(self.hass, 300, self.async_update_calibration))
        self._setup_vicare_refresh()
        self._unsubs.append(self.hass.bus.async_listen(EVENT_CALL_SERVICE, self._on_pilot_call))
        self._unsubs.append(async_track_time_interval(self.hass, self._async_electric_priority, timedelta(minutes=2)))
        if token := self.cfg.get("linky_token"):
            self._linky = LinkyImporter(self.hass, DOMAIN, token)
            self._unsubs.append(async_call_later(self.hass, 90, self._async_linky_update))
            # Enedis publie la veille dans la matinée
            self._unsubs.append(async_track_time_change(self.hass, self._async_linky_update, hour=10, minute=30, second=0))
            # nouvelles tentatives si Conso API a refusé (quota Enedis) ou si la veille n'était pas encore publiée
            for hour in (14, 18):
                self._unsubs.append(
                    async_track_time_change(self.hass, self._async_linky_retry, hour=hour, minute=30, second=0)
                )

    async def async_stop(self) -> None:
        if self._unstick_task and not self._unstick_task.done():
            self._unstick_task.cancel()  # la manœuvre rend la consigne de la pièce en s'arrêtant
            try:
                await asyncio.wait_for(self._unstick_task, 15)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):  # noqa: BLE001
                pass
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        await self._store.async_save(self.data)

    def _save(self) -> None:
        self._store.async_delay_save(lambda: self.data, 30)

    # -------------------------------------------------------------- entités

    def tr(self, text: str) -> str:
        """Message traduit dans la langue de Home Assistant."""
        return translate(text, self.hass.config.language)

    @property
    def auto(self) -> bool:
        return bool(self.data["auto"])

    async def async_set_auto(self, value: bool) -> None:
        self.data["auto"] = value
        self._save()
        self._set_status(self.status)

    @callback
    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    @callback
    def _set_status(self, status: str) -> None:
        self.status = status
        for listener in list(self._listeners):
            listener()

    @property
    def mean_error(self) -> float | None:
        errors = [_sample_error(s) for s in self.data["samples"]]
        return round(sum(errors) / len(errors), 2) if errors else None

    # -------------------------------------------------------------- collecte

    async def _async_sample(self, _now=None) -> None:
        state = self.hass.states.get(self.cfg[CONF_CLIMATE])
        room = self._room_temperature(state)
        self._track_vicare(state)
        if not self.vicare_silent_minutes:  # valeurs figées par ViCare : la sonde n'y est pour rien
            self._watch_room(room)
        await self._async_auto_restart()
        await self._async_power_watchdog()
        await self._async_failsafe(state)
        await self._async_monitor(state)
        if not self.vicare_silent_minutes:  # état du brûleur figé
            await self._async_watch_valves()
        if state is None or state.state == "unavailable":
            self._set_status("climate indisponible")
            return
        attrs = state.attributes
        program = str(attrs.get("active_vicare_program", ""))
        target = _float(attrs.get("temperature"))
        if target is None:
            target = self._program_temperature(program)
        outside_state = self.hass.states.get(self.cfg[CONF_OUTSIDE])
        outside = _float(outside_state.state) if outside_state else None
        if self.data.get("failsafe"):
            target = self.data["failsafe"]["target"]  # consigne réelle, pas la consigne abaissée
        source = None
        if self.room_faulty and (ref := self._reference_room()) is not None:
            room, source = ref, "ref"  # sonde d'ambiance défaillante : la référence prend le relais

        now = time.time()
        await self._async_return_tick(state, room)
        await self._async_boost_tick(state, room, target)
        await self._async_check_curve()
        # Régime mémorisé : un redémarrage de HA ou un rechargement ne relance pas la stabilisation.
        # « comfort » et « comfortEnergySaving » alternent selon la demande de chaleur, à consigne égale :
        # même régime. Un programme momentanément absent (rechargement de ViCare) ne compte pas.
        regime = [state.state, program.removesuffix("EnergySaving"), target]
        programs = {p.lower() for p in self.cfg[CONF_PROGRAMS]}
        if program and target is not None and regime != self.data.get("regime"):
            old, old_since = self.data.get("regime"), self.data.get("regime_since")
            if old and old_since:
                old_monitored = old[0] != "off" and str(old[1]).lower() in programs
                if old_monitored:
                    self.data.pop("away_since", None)
                else:
                    # vacances puis veille (29/12/2026, 23:57) : une seule et même absence
                    self.data.setdefault("away_since", float(old_since))
                if state.state != "off" and program.lower() in programs:
                    away = float(self.data.pop("away_since", None) or old_since)
                    if long_setback(old_monitored, (now - away) / 3600):
                        self.data["recovery_since"] = now  # retour d'absence : la remontée ne dit rien de la courbe
                        if (self.cfg.get(CONF_BOOST_ON_RETURN) and not self.boost and room is not None
                                and room <= target - BOOST_RETURN_MIN_K):
                            await self._async_boost_on_return()
                if not old_monitored:
                    self.data["warmup"] = []  # fin de nuit en réduit : suivre la relance
            self.data["regime"], self.data["regime_since"] = regime, now
            self._save()
        regime_since = float(self.data.get("regime_since") or now)
        settle = float(self.cfg[CONF_SETTLE_MINUTES]) * 60
        multi = self._multi_room_error(room, target)
        if self.data.get("warmup") is not None and room is not None and program.lower() in programs:
            self.data["warmup"].append([now, room])

        if state.state == "off":
            status = "chauffage arrêté"
        elif program.lower() not in programs:
            status = f"programme {program} non surveillé"
        elif target is None or outside is None or (room is None and multi is None):
            status = "mesure manquante"
        elif self.vicare_silent_minutes:
            status = "ViCare muet (mesure ignorée)"
        elif self.boost:
            status = "boost en cours (mesure ignorée)"
        elif self.room_faulty and source is None:
            status = "sonde d'ambiance figée (mesure ignorée)"
        elif outside >= float(self.cfg[CONF_HEATING_LIMIT]):
            status = f"T° ext. ≥ {float(self.cfg[CONF_HEATING_LIMIT]):g} °C"
        elif now - regime_since < settle:
            status = "stabilisation (programme/consigne)"
        elif self._recovering(now, room, target):
            status = "remontée après une absence (mesure ignorée)"
        elif self._warming_up(now, room, target):
            status = "relance du matin (mesure ignorée)"
        elif now - self.data["last_change"] < settle:
            status = "stabilisation (après ajustement)"
        elif self.pilot.mode == "active" and (self.data.get("control_state") or {}).get("mode") != "confort":
            status = "pilotage hors confort (mesure ignorée)"
        elif not self._heating_recently_active(now):
            status = "chauffage inactif (mesure ignorée)"
        elif self._solar_gain():
            status = "gains solaires (mesure ignorée)"
        else:
            cutoff = now - float(self.cfg[CONF_MAX_AGE_DAYS]) * 86400
            sample = {"t": now, "outside": outside, "room": room, "target": target}
            if multi is not None:
                sample["eff"], sample["lim"] = round(multi[0], 2), multi[1]
            if source:
                sample["src"] = source
            self.data["samples"] = [s for s in self.data["samples"] if s["t"] >= cutoff] + [sample]
            self._save()
            status = "collecte (sonde de référence)" if source else "collecte"
        self._set_status(status)

    def _warming_up(self, now: float, room: float | None, target: float | None) -> bool:
        points = self.data.get("warmup")
        if points is None:
            return False
        if warming_up(points, now, room, target, self.settings.deadband):
            return True
        self.data.pop("warmup", None)
        self._save()
        return False

    def _recovering(self, now: float, room: float | None, target: float | None) -> bool:
        since = self.data.get("recovery_since")
        if not since:
            return False
        if recovery_over(float(since), now, room, target, self.settings.deadband):
            self.data.pop("recovery_since", None)
            self._save()
            return False
        return True

    def _room_temperature(self, climate_state) -> float | None:
        if room_entity := self.cfg.get(CONF_ROOM):
            room_state = self.hass.states.get(room_entity)
            return _float(room_state.state) if room_state else None
        if climate_state is None:
            return None
        return _float(climate_state.attributes.get("room_temperature"))

    def _reference_raw(self) -> float | None:
        """Sonde de référence telle quelle, si son dernier relevé a moins de 3 h."""
        entity = self.cfg.get(CONF_ROOM_REFERENCE)
        st = self.hass.states.get(entity) if entity else None
        value = _float(st.state) if st else None
        if value is None or time.time() - getattr(st, "last_reported", st.last_updated).timestamp() > REFERENCE_MAX_AGE:
            return None
        return value

    def _reference_room(self) -> float | None:
        """Sonde de référence ramenée à la sonde d'ambiance (écart habituel retiré)."""
        raw = self._reference_raw()
        return None if raw is None else round(raw - float(self.cfg.get(CONF_ROOM_REFERENCE_OFFSET) or 0), 2)

    @property
    def room_faulty(self) -> bool:
        return bool(self.data.get("room_frozen") or self.data.get("room_diverging"))

    def _watch_room(self, room: float | None) -> None:
        """Sonde d'ambiance défaillante : figée (même valeur des heures alors que le brûleur démarre),
        ou en désaccord avec la sonde de référence.

        La chaudière croit alors la pièce sous la consigne et chauffe sans fin ; les mesures collectées
        depuis le début du problème sont fausses et retirées.
        """
        if room is None:
            return
        now = time.time()
        was_faulty = self.room_faulty
        starts = self._entity_float(self._device_entity("sensor", "burner_starts"))
        watch = self.data.get("room_watch")
        if not watch or watch["value"] != room:
            watch = self.data["room_watch"] = {"value": room, "since": now, "starts": starts, "ref": self._reference_raw()}
            self.data["room_frozen"] = None
        if watch.get("starts") is None:
            watch["starts"] = starts
        hours = (now - watch["since"]) / 3600
        burner = starts - watch["starts"] if starts is not None and watch["starts"] is not None else None
        raw = self._reference_raw()
        if raw is not None:
            if watch.get("ref") is None:
                watch["ref"] = raw
            watch["move"] = max(float(watch.get("move") or 0), abs(raw - watch["ref"]))
        if room_frozen(hours, burner, watch.get("move")):
            self.data["room_frozen"] = [room, hours, int(burner)]

        ref = self._reference_room()
        if ref is not None:  # sans relevé récent de la référence : état inchangé
            if abs(room - ref) <= DIVERGENCE_K:
                self.data["room_diverge_since"] = None
            elif not self.data.get("room_diverge_since"):
                self.data["room_diverge_since"] = now
        since = self.data.get("room_diverge_since")
        minutes = (now - since) / 60 if since else 0
        if ref is not None and since and minutes >= DIVERGENCE_MINUTES:
            self.data["room_diverging"] = [room, self._reference_raw(), minutes]
        elif ref is not None or not since:
            self.data["room_diverging"] = None

        if self.room_faulty:
            day = dt_util.now().date().isoformat()
            if day not in (days := self.data.setdefault("room_fault_days", [])):
                self.data["room_fault_days"] = (days + [day])[-30:]
        if self.room_faulty and not was_faulty:
            starts_at = [t for t in (watch["since"] if self.data.get("room_frozen") else None, since) if t]
            start = min(starts_at) if starts_at else now
            self.data["samples"] = [s for s in self.data["samples"] if s["t"] < start or s.get("src")]
        if self.room_faulty or was_faulty:
            self._save()

    def _room_stuck(self) -> bool:
        """Sonde d'ambiance bloquée : figée, ou en désaccord avec la référence sans avoir bougé depuis."""
        if self.data.get("room_frozen"):
            return True
        watch, since = self.data.get("room_watch"), self.data.get("room_diverge_since")
        return bool(self.data.get("room_diverging") and watch and since and watch["since"] <= since)

    async def _async_auto_restart(self) -> None:
        """Redémarrage automatique de la chaudière (une fois par jour au plus) quand la sonde est bloquée."""
        if not (self.cfg.get(CONF_AUTO_RESTART) and self.cfg.get(CONF_BOILER_SWITCH)) or not self._room_stuck():
            self.data.pop("stuck_seen", None)
            return
        climate = self.hass.states.get(self.cfg[CONF_CLIMATE])
        if climate is None or climate.state in ("off", "unavailable", "unknown") or self.vicare_silent_minutes:
            # Chauffage arrêté (vacances, veille) : une sonde bloquée est sans effet, alors qu'une coupure peut
            # laisser la passerelle ViCare hors ligne (30/12/2026, 05:47 → 14:12 : relance à distance impossible)
            self.data.pop("stuck_seen", None)
            return
        now = time.time()
        if now - float(self.data.get("last_auto_restart") or 0) < AUTO_RESTART_INTERVAL:
            return
        seen = self.data.setdefault("stuck_seen", now)
        burner = self.hass.states.get(self._device_entity("binary_sensor", "burner") or "")
        if burner is not None and burner.state == "on" and now - seen < RESTART_BURNER_WAIT:
            return  # laisser finir le cycle brûleur
        self.data["last_auto_restart"] = now
        self.data.pop("stuck_seen", None)
        self._save()
        self.hass.async_create_task(self.async_restart_boiler("sonde d'ambiance bloquée", auto=True))

    # ------------------------------------------------- vannes thermostatiques bloquées

    async def _async_watch_valves(self) -> None:
        """Vanne d'une pièce suivie bloquée ouverte : la pièce monte au-dessus de sa consigne pendant la chauffe.
        On lui fait faire des allers-retours complets par son thermostat (Better Thermostat réécrit sinon la
        consigne de la vanne en quelques secondes), puis on vérifie une heure après."""
        now = time.time()
        rooms = [r for r in self.cfg.get(CONF_ROOMS) or [] if r not in set(self.data.get("internal_gains") or [])]
        for entity_id in rooms:
            st = self.hass.states.get(entity_id)
            if st is None or st.state in ("off", "unavailable", "unknown"):
                self._room_points.pop(entity_id, None)
                continue
            cur, tgt = _float(st.attributes.get("current_temperature")), _float(st.attributes.get("temperature"))
            if cur is None or tgt is None:
                continue
            busy = (self.data.get("unstick") or {}).get("entity") == entity_id
            if not busy:
                pts = [p for p in self._room_points.get(entity_id, []) if now - p[0] <= 2 * 3600]
                self._room_points[entity_id] = [*pts, (now, cur, tgt)]
        await self._async_check_unstick(now)
        if not self.cfg.get(CONF_TRV_UNSTICK) or self.data.get("unstick"):
            return
        climate = self.hass.states.get(self.cfg[CONF_CLIMATE])
        outside = self.hass.states.get(self.cfg[CONF_OUTSIDE])
        if climate is None or climate.state == "unavailable" or outside is None or _float(outside.state) is None:
            return  # ViCare déconnecté : l'état du brûleur et de la pompe est figé, la chauffe n'est pas sûre
        if not self._heating_recently_active(now) or self._solar_gain():
            return  # sans chauffe ou par grand soleil, une pièce chaude ne dit rien de sa vanne
        sun = self.hass.states.get("sun.sun")
        margin = valve_check_margin(_float(sun.attributes.get("elevation")) if sun else None, self._cloud_cover())
        if margin is None:
            return  # de jour sans ciel couvert confirmé : le soleil peut chauffer une pièce vanne fermée
        last = self.data.setdefault("unstick_last", {})
        for entity_id in rooms:
            st = self.hass.states.get(entity_id)
            if st is None or st.attributes.get("window_open") or now - float(last.get(entity_id) or 0) < UNSTICK_INTERVAL:
                continue
            if trv_stuck_open(self._room_points.get(entity_id, []), now, margin):
                _, cur, tgt = self._room_points[entity_id][-1]
                name = st.attributes.get("friendly_name", entity_id)
                _LOGGER.warning("Vanne de %s probablement bloquée ouverte (%s °C pour %s °C) : manœuvre", name, cur, tgt)
                await self._async_notify(
                    "Vanne bloquée",
                    f"{name} : {cur:g} °C pour une consigne de {tgt:g} °C, et la pièce monte pendant la chauffe. "
                    "Vanne probablement bloquée ouverte : 3 allers-retours complets en cours.",
                    "trv",
                )
                last[entity_id] = now
                self.data["unstick"] = {"entity": entity_id, "orig": tgt, "t": now}
                self._save()
                self._unstick_task = self.hass.async_create_task(self._async_unstick(entity_id))
                return  # une pièce à la fois

    async def _async_set_room_target(self, entity_id: str, value: float) -> None:
        context = Context()
        self._own_contexts = [*self._own_contexts[-19:], context.id]
        await self.hass.services.async_call(
            "climate", "set_temperature", {"entity_id": entity_id, "temperature": value}, blocking=True, context=context
        )

    @callback
    def _on_unstick_target(self, event) -> None:
        """Pendant la manœuvre, une consigne posée par quelqu'un d'autre (planning) devient celle à rendre."""
        unstick, new = self.data.get("unstick"), event.data.get("new_state")
        if not unstick or new is None or event.context.id in self._own_contexts:
            return
        tgt = _float(new.attributes.get("temperature"))
        if tgt is not None and tgt not in unstick.get("strokes", ()):
            unstick["orig"] = tgt

    async def _async_unstick(self, entity_id: str) -> None:
        st = self.hass.states.get(entity_id)
        hi = _float(st.attributes.get("max_temp")) if st else None
        lo = _float(st.attributes.get("min_temp")) if st else None
        hi, lo = hi or 30.0, lo or 5.0
        self.data["unstick"]["strokes"] = [hi, lo]
        unsub = async_track_state_change_event(self.hass, [entity_id], self._on_unstick_target)
        try:
            for _ in range(UNSTICK_CYCLES):
                for value in (hi, lo):
                    await self._async_set_room_target(entity_id, value)
                    await asyncio.sleep(UNSTICK_STEP_S)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Manœuvre de la vanne de %s interrompue : %s", entity_id, err)
        finally:
            unsub()
            await self._async_end_unstick()

    async def _async_end_unstick(self) -> None:
        unstick = self.data.get("unstick")
        if not unstick:
            return
        entity_id, orig = unstick["entity"], unstick.get("orig")
        try:
            if orig is not None:
                await self._async_set_room_target(entity_id, orig)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Consigne de %s non rendue après la manœuvre : %s", entity_id, err)
            return  # on réessaiera au prochain démarrage
        st = self.hass.states.get(entity_id)
        cur = _float(st.attributes.get("current_temperature")) if st else None
        self.data.pop("unstick", None)
        self._room_points.pop(entity_id, None)
        if cur is not None and orig is not None:
            self.data["unstick_check"] = {"entity": entity_id, "t": time.time(), "room": cur, "target": orig}
        self._save()

    async def _async_check_unstick(self, now: float) -> None:
        check = self.data.get("unstick_check")
        if not check or now - float(check["t"]) < UNSTICK_CHECK:
            return
        self.data.pop("unstick_check", None)
        self._save()
        st = self.hass.states.get(check["entity"])
        cur = _float(st.attributes.get("current_temperature")) if st else None
        tgt = _float(st.attributes.get("temperature")) if st else None
        if cur is None or tgt is None:
            return
        name = st.attributes.get("friendly_name", check["entity"])
        if trv_still_stuck(float(check["room"]), cur, tgt):
            message = (
                f"{name} : toujours {cur:g} °C pour {tgt:g} °C une heure après la manœuvre. Vanne toujours bloquée : "
                "démonter la tête, appuyer plusieurs fois sur le pointeau, remettre les piles."
            )
        else:
            message = f"{name} : la pièce redescend après la manœuvre de la vanne ({cur:g} °C pour {tgt:g} °C). Vanne débloquée."
        _LOGGER.warning(message)
        await self._async_notify("Vanne bloquée", message, "trv")

    async def _async_power_watchdog(self) -> None:
        """Prise de la chaudière trouvée éteinte hors redémarrage (coupure secteur pendant un cycle, fausse
        manœuvre) : on la rallume. Certaines prises (TP-Link HS100) n'ont pas de réglage « toujours allumée »."""
        switch = self.cfg.get(CONF_BOILER_SWITCH)
        st = self.hass.states.get(switch) if switch else None
        if st is None or st.state != "off" or getattr(self, "_restarting", False):
            return
        _LOGGER.warning("Prise de la chaudière %s éteinte : rallumage", switch)
        await self.hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
        await self._async_notify(
            "Chaudière : alerte",
            "La prise de la chaudière était éteinte : elle a été rallumée.",
            "restart",
        )

    async def async_restart_boiler(self, reason: str, auto: bool = False) -> None:
        """Coupe l'alimentation de la chaudière 30 s puis la rallume (prise connectée)."""
        switch = self.cfg.get(CONF_BOILER_SWITCH)
        if not switch:
            raise RuntimeError("aucune prise d'alimentation de la chaudière configurée")
        if getattr(self, "_restarting", False):
            return
        self._restarting = True
        try:
            _LOGGER.warning("Redémarrage de la chaudière (%s) : coupure de %s", reason, switch)
            await self.hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)
            await asyncio.sleep(RESTART_OFF_SECONDS)
            for _ in range(3):
                await self.hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
                await asyncio.sleep(1)
                if (st := self.hass.states.get(switch)) is not None and st.state == "on":
                    break
                await asyncio.sleep(10)
        finally:
            self._restarting = False
        st = self.hass.states.get(switch)
        ok = st is not None and st.state == "on"
        log = self.data.setdefault("boiler_restarts", [])
        log.append({"t": time.time(), "reason": reason, "auto": auto, "ok": ok})
        self.data["boiler_restarts"] = log[-20:]
        self._save()
        if ok:
            await self._async_notify(
                "Chaudière redémarrée",
                f"Alimentation coupée {RESTART_OFF_SECONDS} s puis rétablie ({reason}).",
                "restart",
            )
        else:
            await self._async_notify(
                "Chaudière : alerte",
                "La prise de la chaudière ne s'est pas rallumée après le redémarrage : la rallumer à la main.",
                "restart",
            )

    def _boiler_power_snapshot(self) -> dict | None:
        switch, power, energy = (self.cfg.get(k) for k in (CONF_BOILER_SWITCH, CONF_BOILER_POWER, CONF_BOILER_ENERGY))
        if not (switch or power or energy):
            return None
        return {
            "switch": switch or None,
            "power": power or None,
            "energy": energy or None,
            "auto_restart": bool(self.cfg.get(CONF_AUTO_RESTART)),
            "restarts": [{**r, "reason": self.tr(r["reason"])} for r in (self.data.get("boiler_restarts") or [])[-5:]],
        }

    async def _async_failsafe(self, climate_state) -> None:
        """Consignes abaissées pendant une surchauffe avec sonde d'ambiance défaillante."""
        failsafe = self.data.get("failsafe")
        if climate_state is None or climate_state.state in ("unavailable", "off"):
            return
        attrs = climate_state.attributes
        target = failsafe["target"] if failsafe else _float(attrs.get("temperature"))
        if target is None:
            target = self._program_temperature(str(attrs.get("active_vicare_program", "")))
        action = failsafe_action(bool(failsafe), self.room_faulty, self._reference_room(), target)
        if action == "engage":
            numbers = [e for k in ("comfort", "normal") if (e := self._device_entity("number", f"{k}_temperature"))]
            low = self._entity_float(self._device_entity("number", "reduced_temperature"))
            low = low if low is not None else float(self.cfg[CONF_STANDBY_TEMP])
            originals = {e: v for e in numbers if (v := self._entity_float(e)) is not None and v > low}
            self.data["failsafe"] = {"target": target, "setpoint": low, "originals": originals, "since": time.time()}
            self._save()
            for entity in originals:
                await self._async_set_number(entity, low)
            _LOGGER.warning("Sonde d'ambiance défaillante et surchauffe : consignes %s abaissées à %s °C", originals, low)
        elif action == "release":
            for entity, value in failsafe["originals"].items():
                if self._entity_float(entity) != value:
                    await self._async_set_number(entity, value)
            self.data["failsafe"] = None
            self._save()
            _LOGGER.warning("Sécurité sonde d'ambiance levée : consignes rendues %s", failsafe["originals"])

    def _heating_gas_entity(self) -> str | None:
        return self._device_entity("sensor", "gas_summary_consumption_heating_currentday")

    def _pump_entity(self) -> str | None:
        return self._device_entity("binary_sensor", "circulation_pump") or self._device_entity(
            "binary_sensor", "burner"
        )

    def _heating_activity_entities(self) -> list[str]:
        """Sources d'activité du chauffage.

        - Pompe (ou brûleur) : dit *quand* la chaudière tourne, mais tourne aussi pour l'eau chaude.
        - Compteur ViCare de gaz *chauffage* du jour : n'avance que pour le chauffage, mais n'est mis à
          jour que toutes les ~2 h. Il confirme qu'une marche de la pompe était bien du chauffage.
        """
        return [e for e in (self._pump_entity(), self._heating_gas_entity()) if e]

    def _dhw_charging(self) -> bool:
        """Charge du ballon en cours : appoint ponctuel, ou ballon qui monte depuis le démarrage de la pompe."""
        charge = self._device_entity("binary_sensor", "one_time_charge")
        if charge and (st := self.hass.states.get(charge)) is not None and st.state == "on":
            return True
        start = self.data.get("pump_on_tank")
        tank = self._entity_float(self._device_entity("sensor", "dhw_storage_temperature"))
        return start is not None and tank is not None and tank - float(start) >= DHW_RISE_K

    @callback
    def _on_heating_activity(self, event) -> None:
        new, old = event.data.get("new_state"), event.data.get("old_state")
        if new is None:
            return
        if new.entity_id == self._heating_gas_entity():
            try:
                rising = old is not None and float(new.state) > float(old.state)  # remise à 0 à minuit : ignorée
            except ValueError:
                rising = False
            if rising:
                self.data["heating_gas_at"] = time.time()
            return
        if new.state == "on" and (old is None or old.state != "on"):
            self.data["pump_on_tank"] = self._entity_float(
                self._device_entity("sensor", "dhw_storage_temperature")
            )
            self.data["pump_on_at"] = time.time()
        elif new.state != "on" and old is not None and old.state == "on":
            self.data["pump_last_on"] = time.time()
            self.data["last_run_dhw"] = self._dhw_charging()
            self.data.pop("pump_on_tank", None)

    def _heating_recently_active(self, now: float) -> bool:
        """Le chauffage a-t-il tourné dans l'heure ? (sans capteur d'activité : on suppose que oui)

        Pompe en marche (ou arrêtée depuis moins d'une heure), et marche qui n'est pas que de l'eau
        chaude : le compteur de gaz chauffage a avancé récemment, ou le ballon n'a pas monté.
        """
        pump, gas = self._pump_entity(), self._heating_gas_entity()
        gas_recent = bool(gas) and now - float(self.data.get("heating_gas_at") or 0) <= HEATING_GAS_WINDOW
        if pump is None:
            return gas_recent if gas else True
        st = self.hass.states.get(pump)
        if st is not None and st.state == "on":
            if "pump_on_tank" not in self.data:  # pompe déjà en marche au démarrage de HA
                self.data["pump_on_tank"] = self._entity_float(self._device_entity("sensor", "dhw_storage_temperature"))
                self.data["pump_on_at"] = now
            # sans confirmation par le gaz, 10 min de marche pour voir si le ballon monte
            settled = now - float(self.data.get("pump_on_at") or now) >= 600
            if gas_recent or (settled and not self._dhw_charging()):
                self.data["heating_active_at"] = now
                return True
            return False
        if now - float(self.data.get("pump_last_on") or 0) <= HEATING_RECENT_SECONDS:
            if gas_recent or not self.data.get("last_run_dhw"):
                return True
        return now - float(self.data.get("heating_active_at") or 0) <= HEATING_RECENT_SECONDS

    def _multi_room_error(self, room: float | None, target: float | None) -> tuple[float, str] | None:
        """Écart de la pièce limitante (mode multi-pièces), None si non configuré."""
        rooms = self.cfg.get(CONF_ROOMS) or []
        if not rooms:
            return None
        readings: list[RoomReading] = []
        if room is not None and target is not None:
            readings.append(RoomReading(self.cfg[CONF_CLIMATE], room - target, room < target))
        for entity_id in rooms:
            st = self.hass.states.get(entity_id)
            if st is None or st.state in ("off", "unavailable", "unknown"):
                continue
            a = st.attributes
            if a.get("window_open") or a.get("window_state") == "on":
                continue  # fenêtre ouverte : pièce non représentative
            cur, tgt = _float(a.get("current_temperature")), _float(a.get("temperature"))
            if cur is None or tgt is None:
                continue
            since = catch_up_since(
                self._room_seen.get(entity_id), tgt, cur, time.time(), float(self.cfg[CONF_SETTLE_MINUTES]) * 60
            )
            self._room_seen[entity_id] = (tgt, since)
            if since is not None:
                continue  # consigne de la pièce tout juste remontée : rattrapage, pièce non représentative
            readings.append(RoomReading(entity_id, cur - tgt, a.get("hvac_action") == "heating"))
        return effective_error(readings)

    def _cloud_cover(self) -> float | None:
        """Couverture nuageuse : état de la météo, sinon prévision de l'heure en cours ; None si inconnue."""
        weather = self.hass.states.get(self.cfg.get(CONF_WEATHER) or "")
        cloud = _float(weather.attributes.get("cloud_coverage")) if weather else None
        return cloud if cloud is not None else self.pilot.cloud_cover_now()

    def _solar_gain(self) -> bool:
        """Soleil assez haut et ciel assez dégagé pour fausser la mesure."""
        if not self.cfg.get(CONF_SOLAR_FILTER) or not self.cfg.get(CONF_WEATHER):
            return False
        sun = self.hass.states.get("sun.sun")
        weather = self.hass.states.get(self.cfg[CONF_WEATHER])
        elevation = _float(sun.attributes.get("elevation")) if sun else None
        if elevation is None or elevation < float(self.cfg[CONF_SOLAR_MIN_ELEVATION]):
            return False
        cloud = _float(weather.attributes.get("cloud_coverage")) if weather else None
        if cloud is None:  # état sans couverture (Open-Meteo) : prévision horaire de l'heure en cours
            cloud = self.pilot.cloud_cover_now()
        # Couverture inconnue (ni état ni prévision) : pas d'apport solaire retenu, la mesure est gardée.
        # L'écarter excluait toutes les mesures de jour avec une météo sans cloud_coverage.
        return cloud is not None and cloud < float(self.cfg[CONF_SOLAR_CLOUD_MAX])

    # ------------------------------------------------- surveillance chaudière

    async def _async_monitor(self, climate_state) -> None:
        now = time.time()
        # Relevés brûleur (un par heure, 3 jours) pour le suivi des cycles
        starts = self._entity_float(self._device_entity("sensor", "burner_starts"))
        hours = self._entity_float(self._device_entity("sensor", "burner_hours"))
        snaps = self.data["burner"]
        if starts is not None and hours is not None and (not snaps or now - snaps[-1]["t"] >= 3000):
            snaps.append({"t": now, "starts": starts, "hours": hours})
            self.data["burner"] = [s for s in snaps if s["t"] >= now - 3 * 86400]
            self._save()

        if climate_state is None or climate_state.state == "unavailable":
            self._unavailable_since = self._unavailable_since or now
        else:
            self._unavailable_since = None
        outside_state = self.hass.states.get(self.cfg[CONF_OUTSIDE])
        if outside_state is None or _float(outside_state.state) is None:
            self._outside_missing_since = self._outside_missing_since or now
        else:
            self._outside_missing_since = None
        pressure = self._entity_float(self._device_entity("sensor", "supply_pressure"))
        if pressure is not None:
            day = dt_util.now().date().isoformat()
            days = self.data["pressure_days"]
            if day not in days or pressure < days[day]:
                days[day] = pressure
                # 60 jours glissants
                self.data["pressure_days"] = dict(sorted(days.items())[-60:])
        frost = self.hass.states.get(self._device_entity("binary_sensor", "frost_protection") or "")
        alerts = evaluate_alerts(
            AlertInputs(
                pressure=self._entity_float(self._device_entity("sensor", "supply_pressure")),
                min_pressure=float(self.cfg[CONF_MIN_PRESSURE]),
                climate_unavailable_minutes=(now - self._unavailable_since) / 60
                if self._unavailable_since else 0,
                frost_protection=bool(frost and frost.state == "on"),
                burner=self.burner,
                short_cycle_minutes=float(self.cfg[CONF_SHORT_CYCLE_MINUTES]),
                room_frozen=tuple(self.data["room_frozen"]) if self.data.get("room_frozen") else None,
                room_diverging=tuple(self.data["room_diverging"]) if self.data.get("room_diverging") else None,
                failsafe=(self._reference_raw(), self.data["failsafe"]["setpoint"])
                if self.data.get("failsafe") and self._reference_raw() is not None else None,
                vicare_silent_minutes=self.vicare_silent_minutes,
                outside_unavailable_minutes=(now - self._outside_missing_since) / 60
                if self._outside_missing_since else 0,
            )
        )
        alerts.update(self.data["daily_alerts"])
        if self.writes_24h >= self.write_budget:
            alerts["write_budget"] = (
                f"Budget d'écritures ViCare atteint ({self.writes_24h}/{self.write_budget} sur 24 h) : "
                "plus de changement de consigne avant demain, pour ne pas dépasser le quota Viessmann."
            )
        previous = self.data["alerts"]
        for code, message in alerts.items():
            if code not in previous:
                actions = (
                    [{"action": NOTIFY_ACTION_RESTART, "title": "Redémarrer la chaudière"}]
                    if code in ("room_frozen", "room_diverging") and self.cfg.get(CONF_BOILER_SWITCH) else None
                )
                await self._async_notify("Chaudière : alerte", message, f"alert_{code}", actions)
        for code in previous:
            if code not in alerts:
                persistent_notification.async_dismiss(
                    self.hass, f"{DOMAIN}_{self.entry.entry_id}_alert_{code}"
                )
        if alerts != previous:
            self.data["alerts"] = alerts
            self._save()

    @property
    def burner(self) -> BurnerStats | None:
        return burner_stats(self.data["burner"], time.time())

    def _entity_float(self, entity_id: str | None) -> float | None:
        state = self.hass.states.get(entity_id) if entity_id else None
        return _float(state.state) if state else None

    # ---------------------------------------------------- anti-légionelle ECS

    @property
    def legionella(self) -> bool:
        return bool(self.data["legionella"])

    async def async_set_legionella(self, value: bool) -> None:
        self.data["legionella"] = value
        self._save()
        self._set_status(self.status)

    async def _async_legionella_tick(self, now) -> None:
        if not self.legionella or now.weekday() != int(self.cfg[CONF_LEGIONELLA_WEEKDAY]):
            return
        if self.data["legionella_restore"]:
            return  # déjà en cours
        dhw = self._device_entity("number", "dhw_temperature")
        previous = self._entity_float(dhw)
        temp = float(self.cfg[CONF_LEGIONELLA_TEMP])
        if dhw is None or previous is None or previous >= temp:
            return
        end = time.time() + float(self.cfg[CONF_LEGIONELLA_MINUTES]) * 60
        self.data["legionella_restore"] = {"end": end, "value": previous}
        self._save()
        await self._async_set_number(dhw, temp)
        _LOGGER.info("Anti-légionelle : ECS %s → %s °C", previous, temp)
        self._schedule_legionella_restore()

    def _schedule_legionella_restore(self) -> None:
        restore = self.data["legionella_restore"]
        if not restore:
            return
        self._unsubs.append(
            async_call_later(
                self.hass, max(1, restore["end"] - time.time()), self._async_legionella_restore
            )
        )

    async def _async_legionella_restore(self, _now=None) -> None:
        restore = self.data["legionella_restore"]
        dhw = self._device_entity("number", "dhw_temperature")
        if not restore or dhw is None:
            return
        await self._async_set_number(dhw, restore["value"])
        _LOGGER.info("Anti-légionelle terminée : ECS → %s °C", restore["value"])
        self.data["legionella_restore"] = None
        self.data["legionella_last"] = time.time()
        self._save()
        self._set_status(self.status)

    def _program_temperature(self, program: str) -> float | None:
        """Consigne du programme actif lue sur les entités number ViCare.

        ViCare ne renvoie pas toujours la consigne courante dans le climate ;
        « comfortEnergySaving » utilise la consigne du programme « comfort », etc.
        """
        registry = er.async_get(self.hass)
        climate = registry.async_get(self.cfg[CONF_CLIMATE])
        if climate is None or not program:
            return None
        base = program.removesuffix("EnergySaving").lower()
        for entry in er.async_entries_for_device(registry, climate.device_id):
            if entry.domain == "number" and entry.translation_key == f"{base}_temperature":
                state = self.hass.states.get(entry.entity_id)
                return _float(state.state) if state else None
        return None

    # ------------------------------------------------------------ évaluation

    async def _async_scheduled_evaluate(self, _now=None) -> None:
        await self.async_evaluate()

    async def async_evaluate(self) -> None:
        if self.boost:
            self._set_status("boost en cours (mesure ignorée)")  # le décalage lu n'est pas celui de la courbe
            return
        samples = [
            Sample(outside=s["outside"], room=s["target"] + _sample_error(s), target=s["target"])
            for s in self.data["samples"]
        ]
        min_samples = int(self.cfg[CONF_MIN_SAMPLES])
        settled = len(samples) >= EARLY_MIN_SAMPLES and decision_settled(
            [(s["t"], _sample_error(s)) for s in self.data["samples"]], self.settings.deadband
        )
        if len(samples) < min_samples and settled:
            _LOGGER.info("Évaluation anticipée : écart stable sur %s échantillons", len(samples))
        elif len(samples) < min_samples:
            _LOGGER.info("Évaluation reportée : %s/%s échantillons", len(samples), min_samples)
            self._set_status(f"en attente de données ({len(samples)}/{min_samples})")
            return

        slope_state = self.hass.states.get(self.cfg[CONF_SLOPE])
        shift_state = self.hass.states.get(self.cfg[CONF_SHIFT])
        slope = _float(slope_state.state) if slope_state else None
        shift = _float(shift_state.state) if shift_state else None
        if slope is None or shift is None:
            self._set_status("pente/décalage indisponibles")
            return

        proposal = compute_proposal(samples, slope, shift, self.settings)
        previous = self.data.get("last_proposal")
        self.data["last_proposal"] = {"t": time.time(), **proposal.as_dict()}
        self._save()
        summary = (
            f"Pente {slope} → {proposal.new_slope}, décalage {shift} → {proposal.new_shift} "
            f"(écart moyen {proposal.mean_error:+.2f} K, {len(samples)} échantillons). "
            f"{proposal.reason}."
        )
        _LOGGER.info(summary)

        if not proposal.changed:
            self._set_status("évalué, rien à changer")
        elif not self.auto:
            await self._async_notify(
                "Courbe de chauffe : proposition", summary,
                actions=[
                    {"action": NOTIFY_ACTION_APPLY, "title": "Appliquer"},
                    {"action": NOTIFY_ACTION_IGNORE, "title": "Ignorer"},
                ],
            )
            self._set_status("proposition (simulation)")
        elif not confirmed_proposal(previous, proposal.as_dict(), float(self.data["last_change"]), time.time()):
            # Ajustement automatique : la même correction doit sortir deux nuits de suite. Une proposition
            # isolée, à la limite de la tolérance (06/12/2026 : 0,7/12 → 0,6/14, « rien à changer » la nuit
            # suivante), ferait faire le yoyo à la courbe, chaque changement remettant les mesures à zéro.
            _LOGGER.info("Ajustement automatique en attente de confirmation la nuit prochaine")
            self._set_status("proposition à confirmer la nuit prochaine")
        else:
            await self._async_apply(proposal, summary)

    def _current_curve(self) -> tuple[float | None, float | None]:
        slope_state = self.hass.states.get(self.cfg[CONF_SLOPE])
        shift_state = self.hass.states.get(self.cfg[CONF_SHIFT])
        return (
            _float(slope_state.state) if slope_state else None,
            _float(shift_state.state) if shift_state else None,
        )

    async def async_set_curve(self, new_slope: float, new_shift: float, reason: str) -> None:
        """Applique une courbe choisie depuis le panneau (réglage manuel ou proposition)."""
        slope, shift = self._current_curve()
        if slope is None or shift is None:
            raise ValueError("pente/décalage indisponibles")
        if self.boost:
            self.data["boost"] = None  # courbe choisie pendant un boost : elle le remplace
        self.data["curve_check"] = None
        self._save()
        proposal = Proposal(slope, shift, new_slope, new_shift, self.mean_error or 0.0, reason)
        if not proposal.changed:
            return
        summary = f"Pente {slope} → {new_slope}, décalage {shift} → {new_shift} ({reason})."
        await self._async_apply(proposal, summary)

    # ------------------------------------------------- ViCare muet, ordres vérifiés

    def _track_vicare(self, climate_state) -> None:
        """Date du dernier changement d'une valeur transmise par la chaudière."""
        registry = er.async_get(self.hass)
        climate = registry.async_get(self.cfg[CONF_CLIMATE])
        if climate is None or climate.config_entry_id is None:
            return
        values = {
            e.entity_id: value
            for e in er.async_entries_for_config_entry(registry, climate.config_entry_id)
            if e.domain == "sensor" and e.translation_key in VICARE_LIVE_KEYS
            and (value := self._entity_float(e.entity_id)) is not None
        }
        if (room := self._room_temperature(climate_state)) is not None and not self.cfg.get(CONF_ROOM):
            values["room"] = room
        now = time.time()
        seen = self.data.get("vicare_seen")
        old = (seen or {}).get("values") or {}
        if not seen or any(old.get(k) != v for k, v in values.items()):
            self.data["vicare_seen"] = {"t": now, "at": now, "values": {**old, **values}}
            return
        if now - seen["at"] > 1800:
            seen["t"] += now - seen["at"]  # HA arrêté entre-temps : ce n'est pas un silence de ViCare
        seen["at"] = now

    @property
    def vicare_silent_minutes(self) -> float:
        """Minutes sans aucune nouvelle valeur au-delà du délai admis, 0 si ViCare répond."""
        seen = self.data.get("vicare_seen")
        if not seen or len(seen["values"]) < 4:  # trop peu de valeurs pour conclure
            return 0.0
        climate = self.hass.states.get(self.cfg[CONF_CLIMATE])
        restarts = self.data.get("boiler_restarts") or []
        return vicare_silence(
            seen["t"], time.time(), climate is None or climate.state == "off", restarts[-1]["t"] if restarts else None
        )

    async def _async_check_curve(self) -> None:
        """Courbe écrite mais jamais relue (30/12/2026, 13:05 : « ajustement appliqué », ordre perdu) : réécrite."""
        check = self.data.get("curve_check")
        now = time.time()
        if not check or self._pending or self.boost or self.vicare_silent_minutes or now - check["t"] < CURVE_CHECK_SECONDS:
            return
        slope, shift = self._current_curve()
        if slope is None or shift is None:
            return
        slope_ok, shift_ok = abs(slope - check["slope"]) < 0.05, abs(shift - check["shift"]) < 0.05
        changed_elsewhere = not slope_ok and abs(slope - check["old_slope"]) >= 0.05 or (
            not shift_ok and abs(shift - check["old_shift"]) >= 0.05
        )
        if (slope_ok and shift_ok) or changed_elsewhere:
            self.data["curve_check"] = None
            self._save()
            return
        if check["tries"] >= CURVE_MAX_TRIES:
            self.data["curve_check"] = None
            self._save()
            await self._async_notify(
                "Courbe de chauffe",
                f"Courbe non confirmée par ViCare : pente {slope:g} et décalage {shift:g} toujours en place, "
                f"au lieu de {check['slope']:g} et {check['shift']:g}.",
            )
            return
        check["tries"] += 1
        check["t"] = now
        self._save()
        # un seul réglage à la fois : ViCare relit l'autre dans son cache
        entity, value = (
            (self.cfg[CONF_SLOPE], check["slope"]) if not slope_ok else (self.cfg[CONF_SHIFT], check["shift"])
        )
        try:
            await self._async_set_number(entity, value)
        except Exception as err:  # noqa: BLE001  nouvel essai à la mesure suivante
            _LOGGER.warning("Courbe : %s non écrit (%s)", entity, err)

    # -------------------------------------------------------------- retour prévu

    @property
    def return_plan(self) -> dict | None:
        return self.data.get("return_plan")

    @property
    def comfort_target(self) -> float:
        value = self._entity_float(self._device_entity("number", "comfort_temperature"))
        return value if value is not None else float(self.pilot.temps["comfort"])

    @property
    def preheat_start(self) -> float | None:
        """Heure de relance pour que la maison soit chaude au retour (recalculée : la pièce refroidit)."""
        plan = self.return_plan
        if not plan:
            return None
        if plan.get("started"):
            return plan["started"]
        room = self._reference_room()  # lisible même chaudière injoignable
        if room is None:
            room = self._room_temperature(self.hass.states.get(self.cfg[CONF_CLIMATE]))
        return plan["at"] - preheat_hours(room, self.comfort_target, self.data.get("reheat_rate")) * 3600

    async def async_set_return(self, at: float) -> None:
        if at <= time.time():
            raise ValueError("la date de retour doit être dans le futur")
        self.data["return_plan"] = {"at": at}
        self._save()
        self._set_status(self.status)

    async def _async_return_tick(self, state, room: float | None) -> None:
        plan = self.return_plan
        if not plan:
            return
        now = time.time()
        heating = state.state not in ("off", "unknown")
        if heating and (plan.get("off_seen") or now >= plan["at"]):
            if plan.get("started"):
                message = "Chauffage relancé avant le retour, confirmé par ViCare."
                if "holiday" in str(state.attributes.get("active_vicare_program") or "").lower():
                    message = (
                        "Chauffage relancé avant le retour, mais les vacances programmées dans ViCare sont encore "
                        "actives : à arrêter dans l'appli, sinon la maison restera fraîche."
                    )
                await self._async_notify("Chauffage : retour", message, "return")
            self.data["return_plan"] = None  # relancée (par nous ou à la main) : la date a servi
            self._save()
            return
        if heating:
            return  # date saisie avant le départ
        if now >= plan["at"] + RETURN_GRACE:
            self.data["return_plan"] = None
            self._save()
            return
        plan["off_seen"] = True
        if now < (self.preheat_start or 0):
            self._save()
            return
        if not plan.get("started"):
            plan["started"] = now
            await self._async_notify(
                "Chauffage : retour", "Relance du chauffage et de l'eau chaude avant le retour.", "return"
            )
        elif now - plan["started"] >= 3000 and not plan.get("alerted"):
            plan["alerted"] = True
            await self._async_notify(
                "Chauffage : retour",
                "La chaudière ne confirme pas la relance avant le retour : module de communication à redémarrer, "
                "ou relance au thermostat. Les essais continuent.",
                "return",
            )
        self._save()
        await self._async_boiler_on()

    async def _async_boiler_on(self) -> None:
        """Chauffage en service et eau chaude rétablie ; répété à chaque mesure jusqu'à confirmation."""
        calls = [("climate", "set_hvac_mode", {"entity_id": self.cfg[CONF_CLIMATE], "hvac_mode": "auto"})]
        dhw = self._device_entity("select", "dhw_operating_mode")
        if dhw is None:  # rattaché à un autre appareil ViCare selon les modèles
            registry = er.async_get(self.hass)
            climate = registry.async_get(self.cfg[CONF_CLIMATE])
            entries = er.async_entries_for_config_entry(registry, climate.config_entry_id) if climate else []
            dhw = next((e.entity_id for e in entries if e.translation_key == "dhw_operating_mode"), None)
        dhw_state = self.hass.states.get(dhw) if dhw else None
        if dhw_state is not None and dhw_state.state == "off":
            options = [o for o in dhw_state.attributes.get("options") or [] if o != "off"]
            if options:
                option = "balanced" if "balanced" in options else options[0]
                calls.append(("select", "select_option", {"entity_id": dhw, "option": option}))
        for domain, service, data in calls:
            try:
                await self.hass.services.async_call(domain, service, data, blocking=True)
                self.register_write()
            except Exception as err:  # noqa: BLE001  ViCare injoignable : nouvel essai à la mesure suivante
                _LOGGER.warning("Relance avant le retour : %s.%s a échoué (%s)", domain, service, err)

    # -------------------------------------------------------------- boost

    @property
    def boost(self) -> dict | None:
        """Boost en cours (ou décalage d'origine pas encore rendu), None sinon."""
        return self.data.get("boost")

    async def async_start_boost(self, reason: str) -> None:
        """Relève le décalage de la courbe jusqu'à ce que la pièce approche de sa consigne."""
        if self.boost and not self.boost.get("ending"):
            return
        climate = self.hass.states.get(self.cfg[CONF_CLIMATE])
        if climate is None or climate.state in ("off", "unavailable", "unknown"):
            raise ValueError("chauffage à l'arrêt : boost impossible")
        if self.data.get("failsafe"):
            raise ValueError("sécurité de la sonde d'ambiance active : boost impossible")
        _slope, shift = self._current_curve()
        if shift is None:
            raise ValueError("pente/décalage indisponibles")
        if self.boost:
            shift = self.boost["shift"]  # relancé avant que l'origine soit rendue : ne pas la perdre
        elif check := self.data.get("curve_check"):
            shift = check["shift"]  # nouveau décalage pas encore relu : c'est lui qu'il faudra rendre
            self.data["curve_check"] = None
        boosted = min(shift + float(self.cfg[CONF_BOOST_SHIFT]), float(self.cfg["shift_max"]))
        if boosted <= shift:
            raise ValueError("décalage déjà au maximum : boost impossible")
        # mémorisé avant l'écriture : un arrêt de HA entre les deux ne laisse pas la courbe relevée
        self.data["boost"] = {"shift": shift, "boosted": boosted, "since": time.time(), "tries": 1}
        await self._store.async_save(self.data)
        await self._async_set_boost_shift(boosted)
        await self._async_notify("Chauffage : boost", f"Décalage {shift:g} → {boosted:g} ({reason}).", "boost")
        self._set_status("boost en cours (mesure ignorée)")

    async def async_stop_boost(self, reason: str) -> None:
        boost = self.boost
        if not boost or boost.get("ending"):
            return
        boost["ending"] = True
        points = boost.get("points") or []
        if len(points) > 1 and points[-1][1] - points[0][1] >= 1.0 and (rate := reheat_rate(points)):
            self.data["reheat_rate"] = round(rate, 2)  # sert à calculer l'heure de relance avant un retour
        self._save()
        await self._async_notify(
            "Chauffage : boost", f"Boost terminé, décalage {boost['shift']:g} rendu ({reason}).", "boost"
        )
        await self._async_restore_boost()
        self._set_status(self.status)

    @property
    def boost_eta(self) -> float | None:
        """Fin estimée du boost, d'après la remontée des deux dernières heures."""
        boost = self.boost
        points = (boost or {}).get("points") or []
        if not boost or boost.get("ending") or not points or not boost.get("goal"):
            return None
        last_t, room = points[-1]
        rate = reheat_rate([p for p in points if last_t - p[0] <= 2 * 3600])
        if rate is None:
            return None
        latest = float(boost["since"]) + float(self.cfg[CONF_BOOST_HOURS]) * 3600
        return min(latest, last_t + max(0.0, boost["goal"] - BOOST_MARGIN_K - room) / rate * 3600)

    async def _async_boost_on_return(self) -> None:
        try:
            await self.async_start_boost("retour d'absence")
        except ValueError as err:
            _LOGGER.warning("Boost au retour non lancé : %s", err)

    async def _async_set_boost_shift(self, value: float) -> None:
        try:
            await self._async_set_number(self.cfg[CONF_SHIFT], value)
        except Exception as err:  # noqa: BLE001  ViCare injoignable : nouvel essai à la mesure suivante
            _LOGGER.warning("Boost : décalage %s non écrit (%s)", value, err)

    async def _async_restore_boost(self) -> None:
        """Rend le décalage d'origine ; répété à chaque mesure tant que ViCare ne l'a pas relu."""
        boost, (_slope, shift) = self.boost, self._current_curve()
        if shift is None:
            return
        changed_by_user = min(abs(shift - boost["boosted"]), abs(shift - boost["shift"])) > 0.01
        if changed_by_user or (boost.get("restored") and abs(shift - boost["boosted"]) > 0.01):
            self.data["boost"] = None  # rendu, ou changé à la main entre-temps (ViCare, thermostat)
            self.data["last_change"] = time.time()  # laisser la maison se stabiliser avant de mesurer
            self._save()
            return
        boost["restored"] = True
        self._save()
        await self._async_set_boost_shift(boost["shift"])

    async def _async_boost_tick(self, state, room: float | None, target: float | None) -> None:
        boost = self.boost
        if not boost:
            return
        if boost.get("ending"):
            await self._async_restore_boost()
            return
        if state.state == "off":
            reason = "chauffage arrêté"
        elif self.data.get("failsafe"):
            reason = "sécurité de la sonde d'ambiance"
        else:
            if (self.room_faulty and self._reference_room() is None) or self.vicare_silent_minutes:
                room = None  # sonde bloquée sans secours : seule la durée maximale arrête le boost
            if room is not None:
                boost["points"] = [*(boost.get("points") or []), [time.time(), room]][-300:]
            # la consigne de jour, même la nuit : sinon le réduit arrête le boost dans une maison encore froide
            target = boost["goal"] = max(target or 0.0, self.comfort_target)
            reason = boost_end_reason(
                float(boost["since"]), time.time(), float(self.cfg[CONF_BOOST_HOURS]), room, target
            )
        if reason:
            await self.async_stop_boost(reason)
            return
        _slope, shift = self._current_curve()
        if shift is not None and abs(shift - boost["shift"]) < 0.01 and boost["tries"] < BOOST_MAX_TRIES:
            boost["tries"] += 1  # ordre perdu (30/12/2026 : passerelle hors ligne)
            self._save()
            await self._async_set_boost_shift(boost["boosted"])

    def _device_entity(self, domain: str, translation_key: str) -> str | None:
        registry = er.async_get(self.hass)
        climate = registry.async_get(self.cfg[CONF_CLIMATE])
        if climate is None or climate.device_id is None:
            return None
        for entry in er.async_entries_for_device(registry, climate.device_id):
            if entry.domain == domain and entry.translation_key == translation_key:
                return entry.entity_id
        return None

    async def async_recoveries(self, days: int = 7) -> dict:
        """Relances du matin après réduit, à partir de l'historique du climate."""
        from homeassistant.components.recorder import get_instance, history  # noqa: PLC0415
        from homeassistant.util import dt as dt_util  # noqa: PLC0415

        climate_id = self.cfg[CONF_CLIMATE]
        numbers = {
            base: entity
            for base in ("comfort", "normal")
            if (entity := self._device_entity("number", f"{base}_temperature"))
        }
        start = dt_util.utcnow() - timedelta(days=days)
        states = await get_instance(self.hass).async_add_executor_job(
            lambda: history.get_significant_states(
                self.hass,
                start,
                None,
                [climate_id, *numbers.values()],
                include_start_time_state=True,
                significant_changes_only=False,
                minimal_response=False,
                no_attributes=False,
            )
        )
        points = [
            (
                st.last_updated.timestamp(),
                str(st.attributes.get("active_vicare_program", "")),
                _float(st.attributes.get("room_temperature")),
            )
            for st in states.get(climate_id, [])
            if hasattr(st, "attributes")
        ]
        # historique des consignes : une relance passée se juge à la consigne de l'époque
        targets = {}
        for base, entity in numbers.items():
            timeline = [
                (st.last_updated.timestamp(), value)
                for st in states.get(entity, [])
                if (value := _float(getattr(st, "state", None))) is not None
            ]
            if timeline:
                targets[base] = timeline
            elif (value := self._entity_float(entity)) is not None:
                targets[base] = value
        recoveries = find_recoveries(points, targets)
        return {
            "days": days,
            "recoveries": [r.__dict__ for r in recoveries],
            "advice": self.tr(recovery_advice(recoveries)),
        }

    # ------------------------------------------------------- statistiques

    async def async_daily_stats(self, days: int) -> list[tuple[float, float | None, float | None]]:
        """[(début du jour, m³ de gaz chauffage, T ext moyenne)] depuis les statistiques long terme."""
        from homeassistant.components.recorder import get_instance  # noqa: PLC0415
        from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
            statistics_during_period,
        )

        gas, factor = self.gas_source
        outside = self.cfg[CONF_OUTSIDE]
        start = dt_util.start_of_local_day() - timedelta(days=days)
        ids = {i for i in (gas, outside) if i}
        stats = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period, self.hass, start, None, ids, "day", None, {"change", "mean"}
        )
        gas_by_day = (
            {r["start"]: (r.get("change") * factor if r.get("change") is not None else None)
             for r in stats.get(gas, [])}
            if gas else {}
        )
        return [(r["start"], gas_by_day.get(r["start"]), r.get("mean")) for r in stats.get(outside, [])]

    @property
    def gas_source(self) -> tuple[str | None, float]:
        """(entité de gaz pour les statistiques, facteur vers des m³).

        Un compteur (Gazpar…) est prioritaire sur l'estimation ViCare ; s'il compte en kWh,
        on revient en m³ avec le coefficient de conversion de la facture.
        """
        meter = self.cfg.get("gas_meter")
        vicare = self._device_entity("sensor", "gas_summary_consumption_heating_currentday")
        if meter and not self._meter_monthly():
            st = self.hass.states.get(meter)
            unit = (st.attributes.get("unit_of_measurement") or "") if st else ""
            return meter, (1 / float(self.cfg[CONF_KWH_PER_M3]) if "wh" in unit.lower() else 1.0)
        # Compteur Gazpar : son historique dans HA ne commence qu'à son installation, on garde donc
        # l'historique ViCare (chauffage seul) corrigé par le rapport compteur / ViCare mesuré.
        return vicare, self.calibration_factor

    @property
    def calibration_factor(self) -> float:
        cal = self.data.get("calibration") or {}
        return float(cal.get("ratio") or 1.0)

    def _meter_monthly(self) -> dict:
        meter = self.cfg.get("gas_meter")
        st = self.hass.states.get(meter) if meter else None
        return gazpar_monthly(st.attributes.get("monthly")) if st else {}

    async def async_update_calibration(self, _now=None) -> None:
        """Rapport compteur Gazpar / relevés ViCare (chauffage + eau chaude), mois complets."""
        from homeassistant.components.recorder import get_instance  # noqa: PLC0415
        from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
            statistics_during_period,
        )

        meter = self._meter_monthly()
        if not meter:
            return
        ids = {
            e for e in (
                self._device_entity("sensor", "gas_summary_consumption_heating_currentday"),
                self._device_entity("sensor", "hotwater_gas_summary_consumption_heating_currentday"),
            ) if e
        }
        start = dt_util.start_of_local_day() - timedelta(days=400)
        try:
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period, self.hass, start, None, ids, "month", None, {"change"}
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Calibrage impossible : %s", err)
            return
        kwh_per_m3 = float(self.cfg[CONF_KWH_PER_M3])
        estimate: dict[tuple[int, int], float] = {}
        for rows in stats.values():
            for r in rows:
                when = dt_util.as_local(dt_util.utc_from_timestamp(_ts(r["start"])))
                key = (when.year, when.month)
                estimate[key] = estimate.get(key, 0.0) + (r.get("change") or 0) * kwh_per_m3
        today = dt_util.now().date()
        ratio = calibration_ratio(meter, estimate, exclude=(today.year, today.month))
        if ratio is not None:
            self.data["calibration"] = {
                "ratio": round(ratio, 4),
                "months": len([m for m in meter if m in estimate and m != (today.year, today.month)]),
                "at": time.time(),
            }
            self._save()

    async def async_gas_kwh_since(self, start_day) -> float:
        """kWh de gaz (chauffage + eau chaude, ou compteur) consommés depuis une date."""
        from homeassistant.components.recorder import get_instance  # noqa: PLC0415
        from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
            statistics_during_period,
        )

        kwh_per_m3 = float(self.cfg[CONF_KWH_PER_M3])
        if self.cfg.get("gas_meter"):
            sources = [self.gas_source]
        else:
            sources = [
                (self._device_entity("sensor", "gas_summary_consumption_heating_currentday"), 1.0),
                (self._device_entity("sensor", "hotwater_gas_summary_consumption_heating_currentday"), 1.0),
            ]
        ids = {e for e, _ in sources if e}
        if not ids:
            return 0.0
        start = dt_util.as_utc(dt_util.start_of_local_day(start_day))
        stats = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period, self.hass, start, None, ids, "day", None, {"change"}
        )
        m3 = sum((r.get("change") or 0) * f for e, f in sources if e for r in stats.get(e, []))
        return m3 * kwh_per_m3

    async def async_bill_forecast(self) -> dict | None:
        from datetime import date as _date  # noqa: PLC0415

        cfg = self.cfg
        if not cfg.get("billing_start") or not float(cfg.get("reference_annual_kwh") or 0):
            return None
        start = _date.fromisoformat(cfg["billing_start"])
        today = dt_util.now().date()
        while _date(start.year + 1, start.month, min(start.day, 28)) <= today:  # période en cours
            start = _date(start.year + 1, start.month, min(start.day, 28))
        monthly = self._meter_monthly()
        consumed = (
            kwh_since_monthly(monthly, start, today) if monthly
            else await self.async_gas_kwh_since(start) * (1 if self.cfg.get("gas_meter") else self.calibration_factor)
        )
        f = bill_forecast(
            start, today, consumed, float(cfg["reference_annual_kwh"]), float(cfg[CONF_GAS_PRICE]),
            float(cfg.get("fixed_annual_cost") or 0), float(cfg.get("monthly_payment") or 0),
            int(cfg.get("payments_count") or 11),
        )
        return {**{k: (v.isoformat() if hasattr(v, "isoformat") else round(v, 2)) for k, v in f.__dict__.items()},
                "period_start": start.isoformat()}

    # ------------------------------------------------------------ réglages (panneau)

    async def async_settings(self) -> dict:
        """Champs, libellés traduits, valeurs et listes de choix pour l'onglet Réglages."""
        from homeassistant.helpers.translation import async_get_translations  # noqa: PLC0415

        lang = self.hass.config.language
        tr_opts = await async_get_translations(self.hass, lang, "options", {DOMAIN})
        tr_sel = await async_get_translations(self.hass, lang, "selector", {DOMAIN})
        base = f"component.{DOMAIN}.options.step.init"

        def label(field):
            sec = field["section"]
            key = f"{base}.data.{field['key']}" if sec is None else f"{base}.sections.{sec}.data.{field['key']}"
            return tr_opts.get(key, field["key"])

        sections = [
            {"key": s, "name": tr_opts.get(f"{base}.sections.{s}.name", s),
             "description": tr_opts.get(f"{base}.sections.{s}.description", "")}
            for s in SECTIONS
        ]
        weekdays = [tr_sel.get(f"component.{DOMAIN}.selector.weekday.options.{i}", str(i)) for i in range(7)]
        states = self.hass.states
        climate = states.get(self.cfg[CONF_CLIMATE])
        own = {e.entity_id for e in er.async_entries_for_config_entry(er.async_get(self.hass), self.entry.entry_id)}

        def entity_choices(domain, pred=lambda st: True):
            return sorted(
                ({"value": st.entity_id, "label": st.attributes.get("friendly_name", st.entity_id)}
                 for st in states.async_all(domain) if st.entity_id not in own and pred(st)),
                key=lambda c: c["label"].lower(),
            )

        return {
            "title": tr_opts.get(f"{base}.title", ""),
            "sections": sections,
            "fields": [{**f, "label": label(f)} for f in FIELDS],
            "values": {f["key"]: "" if f["key"] in SECRETS else self.cfg.get(f["key"], EMPTY.get(f["key"])) for f in FIELDS},
            "secret_set": {key: bool(self.cfg.get(key)) for key in SECRETS},
            "choices": {
                "weekday": [{"value": str(i), "label": d} for i, d in enumerate(weekdays)],
                "programs": sorted(set(climate.attributes.get("vicare_programs", [])) if climate else set()
                                   | set(self.cfg.get(CONF_PROGRAMS, []))),
                "climate": entity_choices("climate", lambda st: st.entity_id != self.cfg[CONF_CLIMATE]),
                "weather": entity_choices("weather"),
                "sensor": entity_choices(
                    "sensor",
                    lambda st: st.attributes.get("device_class") in ("gas", "energy")
                    and st.attributes.get("state_class") in ("total", "total_increasing"),
                ),
                "temperature": entity_choices(
                    "sensor", lambda st: st.attributes.get("device_class") == "temperature"
                ),
                "power": entity_choices("sensor", lambda st: st.attributes.get("device_class") == "power"),
                "switch": entity_choices("switch"),
                "notify": sorted(s for s in self.hass.services.async_services().get("notify", {})
                                 if s.startswith("mobile_app_") or s in ("phones",)),
            },
        }

    async def async_save_settings(self, values: dict) -> None:
        # champ secret laissé vide dans le panneau = inchangé (le panneau ne reçoit jamais sa valeur)
        values = {k: v for k, v in values.items() if not (k in SECRETS and not str(v or "").strip())}
        options = {**self.entry.options, **validate(values)}
        self.hass.config_entries.async_update_entry(self.entry, options=options)

    async def async_diagnostics(self) -> dict:
        """Bilan thermique par saison de chauffe et équilibrage des pièces."""
        rows = await self.async_daily_stats(400)
        elec = await self._async_linky_daily(400)
        kwh_per_m3 = float(self.cfg[CONF_KWH_PER_M3])
        seasons: dict[str, list[tuple]] = {}
        for start, gas, outside in rows:
            if gas is None or outside is None:
                continue
            day = dt_util.as_local(dt_util.utc_from_timestamp(start)) if isinstance(start, (int, float)) else start
            year = day.year if day.month >= 9 else day.year - 1
            seasons.setdefault(f"{year}-{year + 1}", []).append((gas * kwh_per_m3, outside, elec.get(day.date())))
        balances = {}
        for season, days in sorted(seasons.items()):
            indoor = float(self.pilot.temps["comfort"])
            tb = thermal_balance(days, indoor=indoor)
            if tb:
                balances[season] = {
                    **tb.__dict__,
                    "heating_limit": heating_limit(tb.loss_w_per_k, tb.base_kwh_per_day, indoor),
                }
            else:
                balances[season] = {"days": len([d for d in days if d[0] > 0])}
        rooms = []
        for entity_id in self.cfg.get(CONF_ROOMS) or []:
            st = self.hass.states.get(entity_id)
            rooms.append((entity_id, _float(st.attributes.get("heating_power")) if st else None))
        return {
            "thermal": balances,
            "rooms": [
                {**r.__dict__, "advice": self.tr(r.advice)}
                for r in balance_rooms(rooms, set(self.data.get("internal_gains") or []))
            ],
            "kwh_per_m3": kwh_per_m3,
        }

    # ---------------------------------------------------- rapport hebdomadaire

    async def _async_report_tick(self, now) -> None:
        if self.cfg.get(CONF_WEEKLY_REPORT) and now.weekday() == int(self.cfg[CONF_REPORT_WEEKDAY]):
            await self.async_send_weekly_report()

    async def async_weekly_report_text(self) -> str:
        rows = await self.async_daily_stats(15)
        now = time.time()

        def week(lo: float, hi: float) -> tuple[float | None, float]:
            sel = [r for r in rows if lo <= _ts(r[0]) < hi]
            gas = [r[1] for r in sel if r[1] is not None]
            dju = sum(max(0.0, 18 - r[2]) for r in sel if r[2] is not None)
            return (sum(gas) if gas else None), dju

        gas, dju = week(now - 7 * 86400, now)
        gas_prev, dju_prev = week(now - 14 * 86400, now - 7 * 86400)
        cost = None
        if gas is not None:
            _, cost = gas_cost(gas, float(self.cfg[CONF_KWH_PER_M3]), float(self.cfg[CONF_GAS_PRICE]))
        ratio_prev = gas_prev / dju_prev if gas_prev and dju_prev >= 5 else None
        adjustments = sum(1 for h in self.data["history"] if h["t"] >= now - 7 * 86400)
        return self.tr(weekly_report(
            gas, cost, dju, ratio_prev, adjustments,
            self.pilot.standby_hours(now - 7 * 86400), list(self.data["alerts"].values()),
        ))

    async def async_send_weekly_report(self) -> str:
        text = await self.async_weekly_report_text()
        await self._async_notify("Chauffage : bilan de la semaine", text, "weekly")
        return text

    def snapshot(self) -> dict:
        """Données pour le panneau."""
        tr = self.tr
        pilot = self.pilot.snapshot()
        if pilot.get("state"):
            pilot["state"] = {**pilot["state"], "reason": tr(pilot["state"]["reason"])}
        return {
            "language": self.hass.config.language,
            "entry_id": self.entry.entry_id,
            "status": tr(self.status),
            "auto": self.auto,
            "entities": {
                "climate": self.cfg[CONF_CLIMATE],
                "outside": self.cfg[CONF_OUTSIDE],
                "slope": self.cfg[CONF_SLOPE],
                "shift": self.cfg[CONF_SHIFT],
                "room": self.cfg.get(CONF_ROOM),
                "supply": self._device_entity("sensor", "supply_temperature"),
                "burner": self._device_entity("binary_sensor", "burner"),
                "burner_starts": self._device_entity("sensor", "burner_starts"),
                "burner_hours": self._device_entity("sensor", "burner_hours"),
                "modulation": self._device_entity("sensor", "burner_modulation"),
                "pressure": self._device_entity("sensor", "supply_pressure"),
                "gas_heating_day": self._device_entity(
                    "sensor", "gas_summary_consumption_heating_currentday"
                ),
                "gas_dhw_day": self._device_entity(
                    "sensor", "hotwater_gas_summary_consumption_heating_currentday"
                ),
                "dhw_target": self._device_entity("number", "dhw_temperature"),
                "dhw_storage": self._device_entity("sensor", "dhw_storage_temperature"),
                "weather": self.cfg.get(CONF_WEATHER) or None,
            },
            "rooms": list(self.cfg.get(CONF_ROOMS) or []),
            "alerts": {k: tr(v) for k, v in self.data["alerts"].items()},
            "burner_24h": (
                {
                    "starts": b.starts,
                    "hours": b.hours,
                    "span_hours": round(b.span_hours, 1),
                    "cycle_minutes": b.cycle_minutes,
                }
                if (b := self.burner)
                else None
            ),
            "pilot": pilot,
            "computed_curve": self.computed_curve(),
            "writes": {"used": self.writes_24h, "budget": self.write_budget},
            "gas_source": {"entity": self.gas_source[0], "to_m3": self.gas_source[1],
                           "meter": bool(self.cfg.get("gas_meter"))},
            "calibration": self.data.get("calibration"),
            "pressure_trend": self.pressure_trend,
            "pressure_days": self.data["pressure_days"],
            "maintenance": {
                **{k: (v.isoformat() if hasattr(v, "isoformat") else v)
                   for k, v in self.maintenance.__dict__.items()},
                "months": int(self.cfg[CONF_MAINTENANCE_MONTHS]),
            },
            "overconsumption_log": self.data["overconsumption_log"],
            "costs": {
                "gas_price": float(self.cfg[CONF_GAS_PRICE]),
                "kwh_per_m3": float(self.cfg[CONF_KWH_PER_M3]),
                "elec_price": float(self.cfg.get("elec_price", 0.25)),
            },
            "electric": self._electric_heaters(),
            "linky": self._linky_snapshot(),
            "boiler_power": self._boiler_power_snapshot(),
            "report": {
                "enabled": bool(self.cfg.get(CONF_WEEKLY_REPORT)),
                "weekday": int(self.cfg[CONF_REPORT_WEEKDAY]),
                "time": self.cfg[CONF_REPORT_TIME],
                "notify": self.cfg.get(CONF_NOTIFY) or "",
            },
            "legionella": {
                "enabled": self.legionella,
                "weekday": int(self.cfg[CONF_LEGIONELLA_WEEKDAY]),
                "time": self.cfg[CONF_LEGIONELLA_TIME],
                "temp": float(self.cfg[CONF_LEGIONELLA_TEMP]),
                "minutes": float(self.cfg[CONF_LEGIONELLA_MINUTES]),
                "running": self.data["legionella_restore"],
                "last": self.data["legionella_last"],
            },
            "program_targets": {
                base: self._device_entity("number", f"{base}_temperature")
                for base in ("comfort", "normal", "reduced")
            },
            "own": {
                key: er.async_get(self.hass).async_get_entity_id(
                    domain, DOMAIN, f"{self.entry.entry_id}_{key}"
                )
                for domain, key in (
                    ("select", "control_mode"),
                    ("sensor", "status"),
                    ("switch", "auto"),
                    ("button", "evaluate"),
                    ("switch", "legionella"),
                    ("binary_sensor", "alert"),
                )
            },
            "settings": {
                "min_samples": int(self.cfg[CONF_MIN_SAMPLES]),
                "min_pressure": float(self.cfg[CONF_MIN_PRESSURE]),
                "short_cycle_minutes": float(self.cfg[CONF_SHORT_CYCLE_MINUTES]),
                "solar_filter": bool(self.cfg.get(CONF_SOLAR_FILTER)),
                "heating_limit": float(self.cfg[CONF_HEATING_LIMIT]),
                "evaluate_at": self.cfg[CONF_EVALUATE_AT],
                "programs": list(self.cfg[CONF_PROGRAMS]),
                **{k: float(self.cfg[k]) for k in TUNING_KEYS},
            },
            "samples": self.data["samples"],
            "last_proposal": (
                {**self.data["last_proposal"], "reason": tr(self.data["last_proposal"]["reason"])}
                if self.data["last_proposal"] else None
            ),
            "history": [{**h, "reason": tr(h["reason"])} for h in self.data["history"]],
            "last_change": self.data["last_change"],
            "boost": {**self.boost, "points": None, "eta": self.boost_eta} if self.boost else None,
            "return_plan": {**self.return_plan, "start": self.preheat_start} if self.return_plan else None,
        }

    # ----------------------------------------------------------- application

    async def _async_apply(self, proposal, summary: str) -> None:
        now = time.time()
        self.data["samples"] = []  # les mesures décrivaient l'ancienne courbe
        self.data["last_change"] = now
        self.data["history"] = (self.data["history"] + [{"t": now, **proposal.as_dict()}])[-30:]
        self._save()
        self._pending = proposal
        self.data["curve_check"] = {
            "slope": proposal.new_slope, "shift": proposal.new_shift, "t": now, "tries": 1,
            "old_slope": proposal.slope, "old_shift": proposal.shift,
        }
        await self._async_notify("Courbe de chauffe ajustée", summary)

        if proposal.new_slope != proposal.slope:
            await self._async_set_number(self.cfg[CONF_SLOPE], proposal.new_slope)
            if proposal.new_shift != proposal.shift:
                # ViCare écrit pente ET décalage à chaque appel en relisant l'autre
                # valeur dans son cache : attendre que la nouvelle pente soit relue,
                # sinon l'écriture du décalage remettrait l'ancienne pente.
                self._schedule_shift(1)
        elif proposal.new_shift != proposal.shift:
            await self._async_apply_shift(1)
        self._set_status("ajustement appliqué")

    def _schedule_shift(self, attempt: int) -> None:
        async def _run(_now) -> None:
            await self._async_apply_shift(attempt)

        self._unsubs.append(async_call_later(self.hass, SHIFT_RETRY_SECONDS, _run))

    async def _async_apply_shift(self, attempt: int) -> None:
        proposal = self._pending
        if proposal is None:
            return
        slope_state = self.hass.states.get(self.cfg[CONF_SLOPE])
        current = _float(slope_state.state) if slope_state else None
        if current is None or abs(current - proposal.new_slope) > 0.05:
            if attempt < SHIFT_MAX_ATTEMPTS:
                self._schedule_shift(attempt + 1)
            else:
                _LOGGER.warning("Pente non confirmée par ViCare : le contrôle de la courbe prend le relais")
                self._pending = None
            return
        self._pending = None  # avant l'écriture : si elle échoue, le contrôle de la courbe la refait
        await self._async_set_number(self.cfg[CONF_SHIFT], proposal.new_shift)

    async def _async_set_number(self, entity_id: str, value: float) -> None:
        await self.hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
        )
        self.register_write()

    # ---------------------------------------------------- budget d'écritures ViCare

    @property
    def write_budget(self) -> int:
        return int(self.cfg.get("write_budget", 8))

    @property
    def writes_24h(self) -> int:
        now = time.time()
        return sum(1 for t in self.data.get("writes", []) if t >= now - 86400)

    def register_write(self) -> None:
        now = time.time()
        self.data["writes"] = [t for t in self.data.get("writes", []) if t >= now - 86400] + [now]
        self._save()
        if self.vicare_refresh_minutes:
            # relire la chaudière une fois le cache PyViCare (60 s) expiré, sans attendre le prochain cycle
            self._unsubs.append(async_call_later(self.hass, 70, self._async_refresh_vicare))

    # ------------------------------------------- rafraîchissement ViCare par l'optimiseur

    @property
    def vicare_refresh_minutes(self) -> int:
        return int(self.cfg.get("vicare_refresh_minutes") or 0)

    def _vicare_entry(self) -> ConfigEntry | None:
        climate = er.async_get(self.hass).async_get(self.cfg[CONF_CLIMATE])
        if climate is None or climate.config_entry_id is None:
            return None
        return self.hass.config_entries.async_get_entry(climate.config_entry_id)

    def _setup_vicare_refresh(self) -> None:
        """Quota ViCare : l'intégration interroge le cloud chaque minute (~1 440 des 1 450 appels/jour).

        Avec un intervalle > 0, l'interrogation automatique de ViCare est coupée et l'optimiseur la
        rafraîchit lui-même : ~290 appels/jour à 5 min, le reste du quota sert aux écritures.
        """
        vicare = self._vicare_entry()
        if vicare is None:
            return
        minutes = self.vicare_refresh_minutes
        if minutes:
            if not vicare.pref_disable_polling:
                self.hass.config_entries.async_update_entry(vicare, pref_disable_polling=True)
                self.hass.config_entries.async_schedule_reload(vicare.entry_id)
                self.data["vicare_polling_disabled"] = True
                self._save()
            self._unsubs.append(
                async_track_time_interval(self.hass, self._async_refresh_vicare, timedelta(minutes=minutes))
            )
            self._unsubs.append(async_call_later(self.hass, 60, self._async_refresh_vicare))
        elif self.data.pop("vicare_polling_disabled", None):
            # option remise à 0 : rendre à ViCare son interrogation automatique
            if vicare.pref_disable_polling:
                self.hass.config_entries.async_update_entry(vicare, pref_disable_polling=False)
                self.hass.config_entries.async_schedule_reload(vicare.entry_id)
            self._save()

    # ---------------------------------------------------- compteur Linky (Conso API)

    _linky: LinkyImporter | None = None

    def _linky_snapshot(self) -> dict | None:
        if self._linky is None:
            return None
        state = self.data.get("linky") or {}
        return {
            "statistic_id": self._linky.statistic_id,
            "power_statistic_id": self._linky.power_statistic_id if state.get("curve") == "ok" else None,
            "cost_statistic_id": self._linky.cost_statistic_id,
            "curve": state.get("curve"),
            "prm_end": (self._linky.prm or "")[-4:],
            "status": state.get("status"),
            "last_day": state.get("last_day"),
            "at": state.get("at"),
        }

    async def _async_linky_daily(self, days: int) -> dict:
        """{jour local: kWh d'électricité} depuis la statistique Linky (vide sans compteur)."""
        sid = self._linky.statistic_id if self._linky else None
        if not sid:
            return {}
        from homeassistant.components.recorder import get_instance  # noqa: PLC0415
        from homeassistant.components.recorder.statistics import statistics_during_period  # noqa: PLC0415

        start = dt_util.start_of_local_day() - timedelta(days=days)
        try:
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period, self.hass, start, None, {sid}, "day", {"energy": "kWh"}, {"change"}
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Statistique Linky illisible : %s", err)
            return {}
        return {
            dt_util.as_local(dt_util.utc_from_timestamp(_ts(r["start"]))).date(): r["change"]
            for r in stats.get(sid, []) if r.get("change") is not None
        }

    async def _async_linky_retry(self, _now=None) -> None:
        state = self.data.get("linky") or {}
        yesterday = (dt_util.now().date() - timedelta(days=1)).isoformat()
        if state.get("status") != "ok" or (state.get("last_day") or "") < yesterday:
            await self._async_linky_update()

    async def _async_linky_update(self, _now=None) -> None:
        if self._linky is None:
            return
        previous = (self.data.get("linky") or {}).get("status")
        try:
            result = await self._linky.async_update()
        except LinkyError as err:
            self.data["linky"] = {**(self.data.get("linky") or {}), "status": str(err), "at": time.time()}
            self._save()
            if err.status in (401, 403) and previous != str(err):
                await self._async_notify(
                    "Compteur Linky",
                    "Conso API refuse le jeton (expiré ou révoqué) : renouvelle-le sur conso.boris.sh, puis colle-le "
                    "dans l'onglet Réglages du panneau.",
                    suffix="linky",
                )
            return
        state = self.data.get("linky") or {}
        self.data["linky"] = {
            **state,
            "status": "ok",
            "last_day": result.get("last_day") or state.get("last_day"),
            "imported": result.get("imported", 0),
            "at": time.time(),
        }
        try:
            await self._linky.async_update_cost(float(self.cfg.get("elec_price") or 0))
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Coût Linky non calculé : %s", err)
        # courbe de charge : une fois par jour, après la consommation journalière (même quota Enedis)
        if state.get("curve_day") != dt_util.now().date().isoformat():
            try:
                await self._linky.async_update_curve()
                self.data["linky"]["curve"] = "ok"
                self.data["linky"]["curve_day"] = dt_util.now().date().isoformat()
            except LinkyError as err:
                self.data["linky"]["curve"] = str(err)
                _LOGGER.info("Courbe de charge Linky indisponible : %s", err)
        self._save()

    # ---------------------------------------------------- chauffage électrique d'appoint

    def _electric_heaters(self) -> list[dict]:
        """Radiateurs électriques d'appoint, avec leur compteur d'énergie et le capteur d'humidité de
        leur pièce (salle de bains : sèche-serviettes). Pilotés par Versatile Thermostat, ou directement
        par un module fil pilote (le radiateur régule lui-même, HA choisit le mode : confort, arrêt…)."""
        ents, devs = er.async_get(self.hass), dr.async_get(self.hass)

        def area(entry) -> str | None:
            if entry.area_id:
                return entry.area_id
            device = devs.async_get(entry.device_id) if entry.device_id else None
            return device.area_id if device else None

        def kind(entry) -> str | None:
            return entry.device_class or entry.original_device_class

        def pilot_modes(entry) -> list[str]:
            state = self.hass.states.get(entry.entity_id)
            modes = list((state.attributes.get("options") if state else None) or [])
            return modes if {"comfort", "off"} <= set(modes) and {"eco", "frost_protection"} & set(modes) else []

        def name(entry) -> str:
            device = devs.async_get(entry.device_id) if entry.device_id else None
            if device and (device.name_by_user or device.name):
                return device.name_by_user or device.name
            state = self.hass.states.get(entry.entity_id)
            return (state.attributes.get("friendly_name") if state else None) or entry.entity_id

        live = [e for e in ents.entities.values() if not e.disabled_by]
        sensors = [e for e in live if e.domain == "sensor"]
        thermostats = [e for e in live if e.domain == "climate" and e.platform == "versatile_thermostat"]
        vt_rooms = {area(e) for e in thermostats}
        # un module fil pilote déjà commandé par un Versatile Thermostat de la pièce n'est compté qu'une fois
        pilots = [(e, modes) for e in live if e.domain == "select" and (modes := pilot_modes(e))
                  and area(e) not in vt_rooms]
        out = []
        for e, modes in [(e, None) for e in thermostats] + pilots:
            room = area(e)
            own = next((x.entity_id for x in sensors if e.device_id and x.device_id == e.device_id
                        and kind(x) == "energy"), None)
            # compteur mesuré (prise, module fil pilote…) de la pièce de préférence à l'estimation du thermostat
            measured = (own if modes else None) or next(
                (x.entity_id for x in sensors if room and kind(x) == "energy" and area(x) == room
                 and x.platform != "versatile_thermostat" and x.device_id != e.device_id), None)
            humidity = next((x.entity_id for x in sensors if room and kind(x) == "humidity" and area(x) == room), None)
            heater = {"entity": e.entity_id, "name": name(e), "energy": measured or own,
                      "measured": bool(measured), "humidity": humidity}
            if modes:
                heater["pilot_modes"] = modes
                heater["demand"] = (self.data.get("electric_demand") or {}).get(e.entity_id)
                heater["held"] = self._electric_held.get(e.entity_id, False)
            out.append(heater)
        return out

    # ------------------------------------- radiateur électrique : priorité au chauffage gaz

    def _heating_now(self) -> bool:
        """Le chauffage gaz tourne en ce moment (pompe en marche pour le chauffage, pas pour le ballon)."""
        pump = self._pump_entity()
        st = self.hass.states.get(pump) if pump else None
        return st is not None and st.state == "on" and self._heating_recently_active(time.time())

    @callback
    def _on_pilot_call(self, event) -> None:
        """Mode demandé au fil pilote (planning, séchage, tableau de bord) : mémorisé comme la demande,
        même s'il ne change pas l'état (arrêt demandé pendant que la priorité au gaz le tient à l'arrêt)."""
        data = event.data
        if data.get("domain") != "select" or data.get("service") != "select_option":
            return
        if event.context.id in self._own_contexts:
            return
        service_data = data.get("service_data") or {}
        targets = service_data.get("entity_id") or []
        targets = [targets] if isinstance(targets, str) else list(targets)
        pilots = {h["entity"] for h in self._electric_heaters() if h.get("pilot_modes")}
        option = service_data.get("option")
        hit = [t for t in targets if t in pilots]
        if not hit or not option:
            return
        demands = self.data.setdefault("electric_demand", {})
        for entity in hit:
            demands[entity] = option
        self._save()
        self.hass.async_create_task(self._async_electric_priority())

    def _electric_target(self, heater: dict, demand: str, gas: bool) -> str:
        if not gas or demand not in ELECTRIC_HOLD_MODES:
            return demand
        humidity = self._entity_float(heater.get("humidity")) if heater.get("humidity") else None
        if humidity is not None and humidity >= DRYING_HUMIDITY:
            return demand  # séchage après douche : le coup de chaud électrique est voulu
        return "off"

    async def _async_electric_priority(self, _now=None) -> None:
        """Pendant que le chauffage gaz tourne, l'eau du circuit chauffe déjà le sèche-serviettes :
        le mode demandé au fil pilote est remplacé par l'arrêt, puis rétabli quand le gaz s'arrête."""
        enabled = bool(self.cfg.get("electric_gas_priority"))
        gas = enabled and self._heating_now()
        demands = self.data.get("electric_demand") or {}
        held: dict[str, bool] = {}
        for heater in self._electric_heaters():
            entity = heater["entity"]
            if not heater.get("pilot_modes"):
                continue
            st = self.hass.states.get(entity)
            if st is None or st.state not in heater["pilot_modes"]:
                continue
            demand = demands.get(entity, st.state)
            target = self._electric_target(heater, demand, gas)
            held[entity] = target != demand
            if st.state == target:
                continue
            context = Context()
            self._own_contexts = [*self._own_contexts[-19:], context.id]
            try:
                await self.hass.services.async_call(
                    "select", "select_option", {"entity_id": entity, "option": target}, blocking=True, context=context
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Fil pilote %s → %s impossible : %s", entity, target, err)
        if held != self._electric_held:
            self._electric_held = held
            self._set_status(self.status)

    # ---------------------------------------------------- planning de la chaudière

    def _vicare_schedule_access(self) -> tuple[list, str]:
        """Appareils PyViCare de l'intégration ViCare déjà connectée, et propriété du planning du circuit.

        PyViCare ≥ 2.5x (HA 2026.10) : le service est partagé par passerelle et prend l'appareil en
        argument (getProperty(accessor, prop)) ; c'est l'appareil (d.api) qui expose getProperty(prop).
        Avant, seul le service, propre à chaque appareil, l'exposait."""
        vicare = self._vicare_entry()
        data = getattr(vicare, "runtime_data", None) if vicare else None
        services = []
        for d in getattr(data, "devices", None) or []:
            api = getattr(d, "api", None)
            target = api if hasattr(api, "getProperty") else getattr(api, "service", None)
            if target is not None:
                services.append(target)
        climate = er.async_get(self.hass).async_get(self.cfg[CONF_CLIMATE])
        circuit = climate.unique_id.rsplit("-", 1)[-1] if climate and climate.unique_id else "0"
        return services, f"heating.circuits.{circuit if circuit.isdigit() else '0'}.heating.schedule"

    async def _async_read_vicare_schedule(self, prop: str | None = None) -> tuple[object, dict]:
        services, circuit_prop = self._vicare_schedule_access()
        prop = prop or circuit_prop

        def read():
            for service in services:
                try:
                    feature = service.getProperty(prop)
                except Exception as err:  # noqa: BLE001 — appareil sans ce planning
                    _LOGGER.debug("Planning %s illisible sur %s : %r", prop, service, err)
                    continue
                if feature and "entries" in (feature.get("properties") or {}):
                    return service, feature
            return None, {}

        service, feature = await self.hass.async_add_executor_job(read)
        if service is None:
            raise RuntimeError(self.tr("Planning de la chaudière indisponible (intégration ViCare non chargée ?)"))
        return service, feature

    @staticmethod
    def _schedule_constraints(feature: dict) -> dict:
        command = (feature.get("commands") or {}).get("setSchedule") or {}
        c = (((command.get("params") or {}).get("newSchedule") or {}).get("constraints")) or {}
        return {
            "max_entries": int(c.get("maxEntries", 4)),
            "resolution": int(c.get("resolution", 10)),
            "modes": list(c.get("modes", ["normal", "comfort"])),
            "writable": bool(command.get("isExecutable", False)),
        }

    async def async_vicare_schedule(self) -> dict:
        """Planning actuel de la chaudière et ce que donnerait l'envoi du planning du panneau."""
        _service, feature = await self._async_read_vicare_schedule()
        c = self._schedule_constraints(feature)
        args = (c["max_entries"], c["resolution"], c["modes"])
        return {
            "current": ((feature.get("properties") or {}).get("entries") or {}).get("value") or {},
            "constraints": c,
            "preheat_minutes": int(self.data.get("vicare_preheat_minutes", 0)),
            "proposals": {str(m): vicare_schedule(self.data["schedule"], m, *args) for m in (0, 30, 60, 90, 120)},
        }

    async def async_push_vicare_schedule(self, preheat_minutes: int) -> dict:
        """Écrit le planning du panneau dans la chaudière (une écriture du budget ViCare)."""
        if self.writes_24h >= self.write_budget:
            raise RuntimeError(self.tr("Budget d'écritures ViCare atteint : réessaie plus tard"))
        service, feature = await self._async_read_vicare_schedule()
        c = self._schedule_constraints(feature)
        if not c["writable"]:
            raise RuntimeError(self.tr("La chaudière n'accepte pas l'écriture du planning"))
        new = vicare_schedule(self.data["schedule"], preheat_minutes, c["max_entries"], c["resolution"], c["modes"])
        _services, prop = self._vicare_schedule_access()
        try:
            await self.hass.async_add_executor_job(service.setProperty, prop, "setSchedule", {"newSchedule": new})
        except Exception as err:  # noqa: BLE001
            raise RuntimeError(self.tr("ViCare a refusé le planning : {err}").format(err=err)) from err
        self.data["vicare_preheat_minutes"] = int(preheat_minutes)
        self.register_write()
        return {**await self.async_vicare_schedule(), "current": new}

    # ---------------------------------------------------- planning de l'eau chaude

    DHW_SCHEDULE = "heating.dhw.schedule"

    def _recently_written(self, prop: str) -> dict | None:
        """Planning écrit il y a moins de 2 min : le cache PyViCare (60 s) renverrait encore l'ancien."""
        written = (self.data.get("schedule_written") or {}).get(prop)
        if written and time.time() - written["at"] < 120:
            return written["entries"]
        return None

    async def async_dhw_schedule(self) -> dict:
        _service, feature = await self._async_read_vicare_schedule(self.DHW_SCHEDULE)
        c = self._schedule_constraints(feature)
        current = ((feature.get("properties") or {}).get("entries") or {}).get("value") or {}
        return {"current": self._recently_written(self.DHW_SCHEDULE) or current, "constraints": c}

    async def async_set_dhw_schedule(self, periods: dict) -> dict:
        """Écrit les plages d'eau chaude {jour: [[début, fin]]} (une écriture du budget ViCare)."""
        if self.writes_24h >= self.write_budget:
            raise RuntimeError(self.tr("Budget d'écritures ViCare atteint : réessaie plus tard"))
        service, feature = await self._async_read_vicare_schedule(self.DHW_SCHEDULE)
        c = self._schedule_constraints(feature)
        if not c["writable"]:
            raise RuntimeError(self.tr("La chaudière n'accepte pas l'écriture du planning"))
        new = dhw_schedule(periods, c["max_entries"], c["resolution"], (c["modes"] or ["on"])[0])
        try:
            await self.hass.async_add_executor_job(
                service.setProperty, self.DHW_SCHEDULE, "setSchedule", {"newSchedule": new}
            )
        except Exception as err:  # noqa: BLE001
            raise RuntimeError(self.tr("ViCare a refusé le planning : {err}").format(err=err)) from err
        self.data.setdefault("schedule_written", {})[self.DHW_SCHEDULE] = {"at": time.time(), "entries": new}
        self.register_write()
        return {"current": new, "constraints": c}

    async def _async_refresh_vicare(self, _now=None) -> None:
        vicare = self._vicare_entry()
        if vicare is None or vicare.state is not ConfigEntryState.LOADED:
            return
        entries = [
            e for e in er.async_entries_for_config_entry(er.async_get(self.hass), vicare.entry_id) if not e.disabled_by
        ]
        ids = [
            e.entity_id
            for e in entries
            if (st := self.hass.states.get(e.entity_id)) is not None
            and not st.attributes.get("restored")  # entité orpheline (plus fournie par ViCare)
        ]
        if entries and not ids:
            # ViCare chargé sans aucune entité : la chaudière était injoignable à son démarrage (débranchée,
            # coupure, cloud). Sans interrogation automatique, rien ne la relance : on recharge ViCare.
            now = time.time()
            if now - self._vicare_reload_at >= VICARE_RELOAD_INTERVAL:
                self._vicare_reload_at = now
                _LOGGER.warning("ViCare chargé sans entités (chaudière injoignable au démarrage) : rechargement")
                self.hass.config_entries.async_schedule_reload(vicare.entry_id)
            return
        if self.cfg[CONF_CLIMATE] in ids:
            ids.remove(self.cfg[CONF_CLIMATE])
            ids.insert(0, self.cfg[CONF_CLIMATE])
        # la première entité remplit le cache PyViCare (un seul appel API), les autres le relisent
        for batch in (ids[:1], ids[1:]):
            if not batch:
                continue
            try:
                await self.hass.services.async_call(
                    "homeassistant", "update_entity", {"entity_id": batch}, blocking=True
                )
            except Exception as err:  # noqa: BLE001 — un rafraîchissement raté ne doit rien bloquer
                _LOGGER.debug("Rafraîchissement ViCare impossible : %s", err)
                return

    async def _async_notify(
        self, title: str, message: str, suffix: str = "", actions: list[dict] | None = None
    ) -> None:
        notification_id = f"{DOMAIN}_{self.entry.entry_id}" + (f"_{suffix}" if suffix else "")
        title, message = self.tr(title), self.tr(message)
        actions = [{**a, "title": self.tr(a["title"])} for a in actions or []]
        persistent_notification.async_create(
            self.hass, message, title=title, notification_id=notification_id
        )
        if service := self.cfg.get(CONF_NOTIFY):
            payload = {"title": title, "message": message}
            if actions and service.removeprefix("notify.").startswith("mobile_app_"):
                payload["data"] = {"actions": actions, "tag": notification_id}
            await self.hass.services.async_call("notify", service.removeprefix("notify."), payload)

    async def _async_on_notify_action(self, event) -> None:
        """Bouton « Appliquer » / « Ignorer » d'une notification de l'appli mobile."""
        action = event.data.get("action")
        if action == NOTIFY_ACTION_APPLY:
            proposal = self.data["last_proposal"]
            if not proposal or proposal["t"] <= self.data["last_change"]:
                return
            await self.async_set_curve(
                proposal["new_slope"], proposal["new_shift"], "proposition validée depuis le téléphone"
            )
        elif action == NOTIFY_ACTION_IGNORE:
            persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_{self.entry.entry_id}")
        elif action == NOTIFY_ACTION_RESTART:
            await self.async_restart_boiler("demandé depuis le téléphone")

    # ------------------------------------------------------- contrôles quotidiens

    async def _async_daily_checks(self, _now=None) -> None:
        """Surconsommation de la veille, baisse lente de pression, échéance d'entretien."""
        await self.async_update_calibration()
        alerts: dict[str, str] = {}
        try:
            alerts.update(await self._async_check_overconsumption())
        except Exception as err:  # noqa: BLE001  statistiques indisponibles
            _LOGGER.debug("Contrôle de consommation impossible : %s", err)
        trend = self.pressure_trend
        if slow_leak(trend):
            alerts["slow_leak"] = (
                f"La pression baisse lentement ({trend:+.2f} bar/semaine sur 4 semaines) : "
                "petite fuite ou vase d'expansion à vérifier."
            )
        m = self.maintenance
        if m.days_left is not None and m.days_left <= 30:
            alerts["maintenance"] = (
                f"Entretien annuel de la chaudière {'dépassé' if m.days_left < 0 else 'à prévoir'} "
                f"(échéance {m.due.strftime('%d/%m/%Y')})."
            )
        self.data["daily_alerts"] = alerts
        self._save()

    async def _async_check_overconsumption(self) -> dict[str, str]:
        diag = await self.async_diagnostics()
        model = next(
            (t for _, t in sorted(diag["thermal"].items(), reverse=True)
             if t.get("loss_w_per_k") and t.get("r2", 0) >= 0.5 and t.get("days", 0) >= MODEL_MIN_DAYS),
            None,
        )
        rows = await self.async_daily_stats(2)
        if model is None or len(rows) < 2:
            return {}
        start, gas, outside = rows[-2]  # veille complète
        if gas is None or outside is None:
            return {}
        if dt_util.as_local(dt_util.utc_from_timestamp(_ts(start))).date().isoformat() in self.data.get("room_fault_days", []):
            return {}  # sonde d'ambiance défaillante ce jour-là : surchauffe déjà signalée, cause connue
        kwh_per_m3 = float(self.cfg[CONF_KWH_PER_M3])
        indoor = float(self.pilot.temps["comfort"])
        expected = expected_gas_kwh(model["loss_w_per_k"], model["base_kwh_per_day"], indoor, outside)
        excess = overconsumption(
            gas * kwh_per_m3, expected, float(self.cfg[CONF_OVERCONSUMPTION_RATIO]), rmse_kwh=model.get("rmse_kwh")
        )
        if excess is None:
            return {}
        self.data["overconsumption_log"] = (self.data["overconsumption_log"] + [
            {"t": _ts(start), "kwh": round(gas * kwh_per_m3, 1), "expected": round(expected, 1)}
        ])[-30:]
        return {"overconsumption": (
            f"Consommation d'hier {excess:.0f} % au-dessus de la normale pour la météo "
            f"({gas * kwh_per_m3:.0f} kWh au lieu de {expected:.0f}) : fenêtre ouverte, réglage, encrassement ?"
        )}

    @property
    def pressure_trend(self) -> float | None:
        from datetime import date as _date  # noqa: PLC0415

        pts = [
            (_date.fromisoformat(d).toordinal() * 86400.0, p)
            for d, p in sorted(self.data["pressure_days"].items())[-28:]
        ]
        return pressure_trend(pts)

    @property
    def maintenance(self):
        from datetime import date as _date  # noqa: PLC0415

        m = self.data["maintenance"] or {}
        last = _date.fromisoformat(m["date"]) if m.get("date") else None
        hours_now = self._entity_float(self._device_entity("sensor", "burner_hours"))
        return maintenance_status(
            last, dt_util.now().date(), int(self.cfg[CONF_MAINTENANCE_MONTHS]), hours_now, m.get("hours")
        )

    async def async_set_maintenance(self, day: str | None = None) -> None:
        """Enregistre un entretien (aujourd'hui par défaut) avec le compteur d'heures brûleur."""
        self.data["maintenance"] = {
            "date": day or dt_util.now().date().isoformat(),
            "hours": self._entity_float(self._device_entity("sensor", "burner_hours")),
        }
        self.data["daily_alerts"].pop("maintenance", None)
        self._save()
        self._set_status(self.status)

    def set_internal_gains(self, entity_id: str, enabled: bool) -> None:
        """Marque une pièce comme ayant des apports internes (cuisine…) pour l'équilibrage."""
        gains = set(self.data.get("internal_gains") or [])
        if enabled:
            gains.add(entity_id)
        else:
            gains.discard(entity_id)
        self.data["internal_gains"] = sorted(gains)
        self._save()

    # ------------------------------------------------------- courbe calculée et seuil

    def computed_curve(self) -> dict | None:
        if self.boost:
            return None  # les mesures ne correspondent pas au décalage relevé
        slope, shift = self._current_curve()
        samples = [
            Sample(outside=s["outside"], room=s["target"] + _sample_error(s), target=s["target"])
            for s in self.data["samples"]
        ]
        bins = bin_samples(samples, self.settings)
        if slope is None or shift is None or not bins:
            return None
        cc = physical_curve(bins, slope, shift)
        return cc.__dict__ if cc else None

    async def async_set_heating_limit(self, value: float) -> None:
        options = {**self.entry.options, CONF_HEATING_LIMIT: float(value)}
        self.hass.config_entries.async_update_entry(self.entry, options=options)
