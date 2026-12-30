"""Analyses pures (sans dépendance HA) : multi-pièces, cycles brûleur, alertes, relance."""

from __future__ import annotations

from dataclasses import dataclass


# ------------------------------------------------------------------ vannes thermostatiques

STUCK_OPEN_ABOVE_K = 3.0  # pièce au-dessus de sa consigne
STUCK_OPEN_RISE_K = 0.5  # et qui monte encore
STUCK_OPEN_WINDOW_MIN = 80.0  # sur au moins 80 min, consigne inchangée
STUCK_OPEN_ABOVE_DAY_K = 4.0  # de jour, par ciel couvert seulement
OVERCAST_PCT = 80.0


def valve_check_margin(sun_elevation: float | None, cloud: float | None) -> float | None:
    """Écart exigé au-dessus de la consigne, ou None : pas de détection.

    De jour, une chambre au soleil prend 1,5 K en une heure malgré une vanne fermée (chambre parentale le
    12/12/2026, éclaircies, prévision ≥ 60 % de nuages) : on ne conclut que par ciel couvert confirmé, avec
    une marge plus large. La nuit et après le coucher du soleil, la règle de base s'applique.
    """
    if sun_elevation is None or sun_elevation <= 0:
        return STUCK_OPEN_ABOVE_K
    if cloud is not None and cloud >= OVERCAST_PCT:
        return STUCK_OPEN_ABOVE_DAY_K
    return None


def trv_stuck_open(points: list[tuple[float, float, float]], now: float, above: float = STUCK_OPEN_ABOVE_K) -> bool:
    """Vanne thermostatique bloquée ouverte ? points = [(horodatage, ambiance, consigne)] de la pièce.

    Une vanne qui ferme laisse la pièce redescendre vers sa consigne ; bloquée ouverte, la pièce monte tant
    que la chaudière chauffe (chambre d'Éliana le 23/11/2026, chambre parentale le 04/12/2026 : 24 à 27 °C
    pour 17 °C). À n'évaluer que pendant la chauffe, hors grand soleil. Seuils empiriques.
    """
    recent = [p for p in points if now - p[0] <= 2 * 3600]
    if len(recent) < 3 or now - recent[0][0] < STUCK_OPEN_WINDOW_MIN * 60:
        return False
    _, room, target = recent[-1]
    if any(p[2] != target for p in recent):
        return False  # consigne changée : la pièce rattrape ou redescend, rien à conclure
    return room >= target + above and room - min(p[1] for p in recent) >= STUCK_OPEN_RISE_K


def trv_still_stuck(room_end: float, room_now: float, target: float) -> bool:
    """Une heure après la manœuvre, la pièce est-elle toujours trop chaude sans redescendre ?"""
    return room_now >= target + STUCK_OPEN_ABOVE_K and room_now >= room_end - 0.2


# ------------------------------------------------------------------ multi-pièces


@dataclass
class RoomReading:
    entity_id: str
    error: float  # ambiance - consigne (K)
    demand: bool  # la pièce demande de la chaleur (vanne ouverte)


def effective_error(rooms: list[RoomReading]) -> tuple[float, str] | None:
    """Écart qui pilote la courbe quand plusieurs pièces sont suivies.

    La bonne courbe est la plus basse qui satisfait encore la pièce la plus
    difficile à chauffer :
    - des pièces demandent de la chaleur → la plus froide d'entre elles décide
      (négatif : elle n'y arrive pas, il faut monter) ;
    - aucune ne demande → toutes les vannes se ferment, la marge est celle de la
      pièce la moins au-dessus de sa consigne (positif : on peut descendre).
    Retourne (écart, entité limitante).
    """
    if not rooms:
        return None
    pool = [r for r in rooms if r.demand] or rooms
    worst = min(pool, key=lambda r: r.error)
    return worst.error, worst.entity_id


CATCH_UP_STEP = 0.5  # K : hausse de consigne d'une pièce qui ouvre une phase de rattrapage


def catch_up_since(
    seen: tuple[float, float | None] | None, target: float, current: float, now: float, settle_seconds: float
) -> float | None:
    """Début du rattrapage en cours d'une pièce dont la consigne vient de monter, sinon None.

    Juste après une hausse de consigne (planning : 17 → 19,5 °C), la pièce est sous sa consigne quelle
    que soit la courbe : son écart ne dit rien du réglage. Le rattrapage finit quand la pièce atteint
    sa consigne, quand la consigne redescend, ou après le délai de stabilisation (au-delà, c'est bien
    la chaudière qui n'y arrive pas). `seen` = (consigne précédente, début du rattrapage).
    """
    since = None
    if seen is not None:
        previous, since = seen
        if target >= previous + CATCH_UP_STEP:
            since = now
        elif target < previous:
            since = None
    if since is not None and (current >= target or now - since >= settle_seconds):
        since = None
    return since


LONG_SETBACK_HOURS = 12.0  # plus long qu'une nuit en réduit (7 h) : absence, mode vacances
RECOVERY_MAX_HOURS = 48.0


def long_setback(previous_monitored: bool, previous_hours: float) -> bool:
    """Le régime qui s'achève était-il une longue période hors confort (absence, vacances) ?"""
    return not previous_monitored and previous_hours >= LONG_SETBACK_HOURS


def recovery_over(since: float, now: float, room: float | None, target: float | None, deadband: float) -> bool:
    """La remontée après une longue absence est-elle finie ?

    Après deux jours en réduit, les murs et les meubles sont froids : la pièce met une demi-journée
    à revenir à sa consigne, quelle que soit la courbe (30/11/2026 : 18,1 °C à 05:30, 19,1 °C à 08:20,
    +0,35 K/h). Les mesures prises pendant ce rattrapage pousseraient la courbe vers le haut à tort.
    Finie quand la pièce atteint sa consigne (à la tolérance près), ou au bout de 48 h.
    """
    if now - since >= RECOVERY_MAX_HOURS * 3600:
        return True
    return room is not None and target is not None and room >= target - deadband


SILENT_MINUTES = 90.0  # chauffage en service : jamais plus de 45 min sans changement (20–30/12/2026)
SILENT_OFF_MINUTES = 180.0  # chauffage arrêté : les températures bougent peu
SILENT_RESTART_MINUTES = 60.0  # après une coupure : les valeurs reviennent normalement en 5 min


def vicare_silence(
    seen: float, now: float, heating_off: bool, restarted_at: float | None = None
) -> float:
    """Minutes de silence de ViCare si elles dépassent le délai admis, 0 sinon.

    Passerelle hors ligne, le serveur Viessmann renvoie les dernières valeurs connues, sans erreur
    (30/12/2026, 05:32 → 14:17) : seule l'absence de tout changement le montre.
    """
    minutes = (now - seen) / 60
    limit = SILENT_OFF_MINUTES if heating_off else SILENT_MINUTES
    if restarted_at and seen <= restarted_at + 60:
        limit = SILENT_RESTART_MINUTES
    return minutes if minutes >= limit else 0.0


DEFAULT_REHEAT_RATE = 0.6  # K/h, maison refroidie (30/12/2026 : 0,7 K/h avec boost)
PREHEAT_MAX_HOURS = 72.0


def reheat_rate(points: list, min_minutes: float = 45.0) -> float | None:
    """Vitesse de remontée (K/h) entre le premier et le dernier point [[horodatage, ambiance]]."""
    if len(points) < 2:
        return None
    hours = (points[-1][0] - points[0][0]) / 3600
    if hours < min_minutes / 60:
        return None
    rate = (points[-1][1] - points[0][1]) / hours
    return rate if rate >= 0.05 else None


def preheat_hours(room: float | None, comfort: float, rate: float | None) -> float:
    """Avance nécessaire pour que la pièce soit à sa consigne à l'heure du retour (1 h de marge)."""
    if room is None:
        return 12.0
    missing = max(0.0, comfort - BOOST_MARGIN_K - room)
    return min(PREHEAT_MAX_HOURS, missing / (rate or DEFAULT_REHEAT_RATE) + 1.0)


BOOST_MARGIN_K = 0.5  # arrêt un peu avant la consigne : les radiateurs restituent encore leur chaleur
BOOST_RETURN_MIN_K = 2.0  # au retour d'absence, pas de boost pour un écart qu'une relance normale rattrape


def boost_end_reason(
    since: float, now: float, max_hours: float, room: float | None, target: float | None
) -> str | None:
    """Pourquoi le boost doit s'arrêter, None s'il continue."""
    if now - since >= max_hours * 3600:
        return "durée maximale atteinte"
    if room is not None and target is not None and room >= target - BOOST_MARGIN_K:
        return "la pièce approche de sa consigne"
    return None


WARMUP_MAX_HOURS = 10.0
WARMUP_WINDOW_HOURS = 2.0
WARMUP_RISE_K = 0.2  # en 2 h : en dessous, la pièce est sur un palier


def warming_up(points: list, now: float, room: float | None, target: float | None, deadband: float) -> bool:
    """Relance après une nuit en réduit : la pièce remonte-t-elle encore vers sa consigne ?

    points = [[horodatage, ambiance]] depuis le retour au confort. Tant que la pièce monte, son écart
    mesure le refroidissement de la nuit, pas la courbe (10/12/2026 : −1,3 K à 7 h, −0,1 K à 19 h).
    Un palier sous la consigne est en revanche une vraie insuffisance de la courbe (grand froid) : il doit
    compter, sinon l'optimiseur ne verrait jamais une courbe trop basse. Seuils empiriques.
    """
    if not points or room is None or target is None or room >= target - deadband:
        return False
    if now - points[0][0] >= WARMUP_MAX_HOURS * 3600:
        return False
    before = [p for p in points if now - p[0] >= WARMUP_WINDOW_HOURS * 3600]
    if not before:
        return True  # pas encore 2 h de recul
    return room - before[-1][1] >= WARMUP_RISE_K - 1e-6


def drop_warmup_samples(samples: list[dict], deadband: float) -> list[dict]:
    """Retire des mesures déjà collectées celles des relances (rejeu approché : faute de points avant la
    première mesure du jour, on regarde si la pièce a encore monté dans les 2 h suivantes)."""
    window, keep, i = WARMUP_WINDOW_HOURS * 3600, [], 0
    while i < len(samples):
        j = i + 1
        while j < len(samples) and samples[j]["t"] - samples[j - 1]["t"] < 4 * 3600:
            j += 1
        group, k = samples[i:j], 0
        while k < len(group):
            s = group[k]
            later = [x for x in group[k + 1:] if x["t"] - s["t"] <= window + 60]
            if s["room"] >= s["target"] - deadband or s["t"] - group[0]["t"] >= (WARMUP_MAX_HOURS - 2) * 3600:
                break
            if not later or later[-1]["room"] - s["room"] < WARMUP_RISE_K - 1e-6:
                break
            k += 1
        keep += group[k:]
        i = j
    return keep


# ------------------------------------------------------------------ cycles brûleur


@dataclass
class BurnerStats:
    starts: int
    hours: float
    span_hours: float

    @property
    def cycle_minutes(self) -> float | None:
        """Durée moyenne d'un cycle brûleur (minutes de flamme par démarrage)."""
        if self.starts <= 0:
            return None
        return self.hours * 60 / self.starts

    @property
    def starts_per_hour(self) -> float | None:
        return self.starts / self.span_hours if self.span_hours > 0 else None


def burner_stats(snapshots: list[dict], now: float, window_hours: float = 24) -> BurnerStats | None:
    """Démarrages et heures brûleur sur la fenêtre, à partir de relevés {t, starts, hours}."""
    recent = [s for s in snapshots if s["t"] >= now - window_hours * 3600]
    if len(recent) < 2:
        return None
    first, last = recent[0], recent[-1]
    span = (last["t"] - first["t"]) / 3600
    if span < window_hours / 2:
        return None
    return BurnerStats(
        starts=max(0, int(last["starts"] - first["starts"])),
        hours=max(0.0, float(last["hours"] - first["hours"])),
        span_hours=span,
    )


# ------------------------------------------------------------------ alertes


@dataclass
class AlertInputs:
    pressure: float | None
    min_pressure: float
    climate_unavailable_minutes: float
    frost_protection: bool
    burner: BurnerStats | None
    short_cycle_minutes: float
    min_starts_for_cycle_alert: int = 12
    room_frozen: tuple[float, float, int] | None = None  # (valeur, heures, démarrages brûleur)
    room_diverging: tuple[float, float, float] | None = None  # (ambiance, référence, minutes)
    failsafe: tuple[float, float] | None = None  # (référence, consigne abaissée)
    outside_unavailable_minutes: float = 0.0
    vicare_silent_minutes: float = 0.0  # 0 = valeurs récentes, sinon dépassement du délai admis


def evaluate_alerts(i: AlertInputs) -> dict[str, str]:
    """Problèmes actifs : {code: message}."""
    alerts: dict[str, str] = {}
    if i.pressure is not None and i.pressure < i.min_pressure:
        alerts["pressure"] = (
            f"Pression d'eau basse : {i.pressure:.1f} bar (minimum {i.min_pressure:.1f} bar). "
            "Remettre de l'eau dans le circuit."
        )
    if i.climate_unavailable_minutes >= 30:
        alerts["unavailable"] = (
            f"Chaudière injoignable via ViCare depuis {int(i.climate_unavailable_minutes)} min."
        )
    if i.outside_unavailable_minutes >= 60 and i.climate_unavailable_minutes < 30:
        alerts["outside_unavailable"] = (
            f"Température extérieure indisponible depuis {int(i.outside_unavailable_minutes)} min : connexion de "
            "la chaudière à vérifier (ViCare à reconnecter dans Home Assistant). Plus aucune mesure en attendant."
        )
    if i.vicare_silent_minutes and i.climate_unavailable_minutes < 30:
        alerts["vicare_silent"] = (
            f"ViCare ne transmet plus de nouvelles valeurs depuis {int(i.vicare_silent_minutes)} min : celles affichées "
            "sont figées et les ordres se perdent. Redémarrer le module de communication de la chaudière "
            "(couper l'alimentation de la chaudière ne suffit pas toujours)."
        )
    if i.frost_protection:
        alerts["frost"] = "Protection antigel de la chaudière active."
    b = i.burner
    if b and b.starts >= i.min_starts_for_cycle_alert and b.cycle_minutes is not None:
        if b.cycle_minutes < i.short_cycle_minutes:
            alerts["short_cycling"] = (
                f"Cycles courts : {b.starts} démarrages en {b.span_hours:.0f} h, "
                f"{b.cycle_minutes:.0f} min de flamme en moyenne par démarrage."
            )
    if i.room_frozen:
        value, hours, starts = i.room_frozen
        alerts["room_frozen"] = (
            f"Température ambiante figée à {value:g} °C depuis {hours:.0f} h alors que le brûleur a démarré "
            f"{starts} fois : thermostat d'ambiance à vérifier (le redémarrer s'il est éteint). "
            "Les mesures sont ignorées en attendant."
        )
    if i.room_diverging:
        room, ref, minutes = i.room_diverging
        alerts["room_diverging"] = (
            f"Sonde d'ambiance à {room:g} °C, sonde de référence à {ref:g} °C depuis {minutes:.0f} min : "
            "thermostat d'ambiance à vérifier. La sonde de référence prend le relais pour les mesures."
        )
    if i.failsafe:
        ref, setpoint = i.failsafe
        alerts["failsafe"] = (
            f"Surchauffe ({ref:g} °C mesurés par la sonde de référence) avec une sonde d'ambiance défaillante : "
            f"consignes de la chaudière abaissées à {setpoint:g} °C jusqu'au retour de la sonde."
        )
    return alerts


# ------------------------------------------------------------------ sonde d'ambiance figée

FROZEN_ROOM_HOURS = 3.0  # en chauffe (≥ 3 démarrages), la sonde n'est jamais restée figée 2,5 h (22/10–07/11/2026)
FROZEN_ROOM_STARTS = 3
FROZEN_REFERENCE_K = 0.5


def room_frozen(unchanged_hours: float, burner_starts: float | None, reference_move: float | None = None) -> bool:
    """Sonde d'ambiance figée : même valeur depuis des heures alors que le brûleur tourne.

    Une pièce chauffée bouge d'au moins 0,1 K en quelques cycles brûleur. Au repos (nuit, mi-saison),
    la valeur peut rester stable près de 5 h : sans démarrages du brûleur, rien n'est conclu.
    reference_move = variation de la sonde de référence depuis que la valeur ne bouge plus : si elle n'a pas
    bougé non plus, la pièce est simplement stable (21, 26 et 29/12/2026 : trois redémarrages pour rien,
    référence à 0,3 K près et même valeur de la sonde après la coupure).
    """
    if reference_move is not None and reference_move < FROZEN_REFERENCE_K:
        return False
    return (
        burner_starts is not None
        and unchanged_hours >= FROZEN_ROOM_HOURS
        and burner_starts >= FROZEN_ROOM_STARTS
    )



DIVERGENCE_K = 1.0
DIVERGENCE_MINUTES = 60.0
OVERHEAT_K = 1.5  # au-dessus de la consigne : abaisser les consignes de la chaudière
RESUME_K = 0.5  # sous la consigne : rendre les consignes (la sonde figée referait chauffer)


def failsafe_action(engaged: bool, faulty: bool, ref: float | None, target: float | None) -> str | None:
    """Sécurité quand la sonde d'ambiance est défaillante : « engage », « release » ou None.

    La chaudière ne régule que sur sa propre sonde ; figée sous la consigne, elle chauffe sans fin.
    On abaisse alors ses consignes tant que la sonde de référence montre une surchauffe, et on les
    rend quand la pièce redescend (ou quand la sonde d'ambiance repart).
    """
    if not engaged:
        if faulty and ref is not None and target is not None and ref >= target + OVERHEAT_K:
            return "engage"
        return None
    if not faulty or ref is None or target is None or ref <= target - RESUME_K:
        return "release"
    return None


def drop_frozen_samples(samples: list[dict], max_gap_hours: float = 3.0) -> list[dict]:
    """Retire les mesures prises pendant une sonde figée (avant la détection, ou avant v0.7.8).

    Les mesures ne sont collectées que chauffage en marche : une même valeur d'ambiance sur
    FROZEN_ROOM_HOURS ou plus de mesures consécutives est une sonde figée.
    """
    kept: list[dict] = []
    run: list[dict] = []
    for s in [*samples, None]:
        if s is not None and run and s["room"] == run[-1]["room"] and s["t"] - run[-1]["t"] <= max_gap_hours * 3600:
            run.append(s)
            continue
        if run and (run[-1]["t"] - run[0]["t"]) / 3600 < FROZEN_ROOM_HOURS:
            kept.extend(run)
        run = [s] if s is not None else []
    return kept

# ------------------------------------------------------------------ relance du matin


@dataclass
class Recovery:
    start: float  # horodatage du passage réduit → normal/confort
    room_start: float
    target: float
    minutes: float | None  # None : consigne pas atteinte dans la fenêtre
    night_drop: float  # baisse de température pendant le réduit (K)


def _target_at(spec: float | list[tuple[float, float]], t: float) -> float | None:
    """Consigne valable à l'instant t (valeur fixe, ou historique [(t, valeur)] trié)."""
    if isinstance(spec, (int, float)):
        return float(spec)
    value = None
    for ts, v in spec:
        if ts > t:
            break
        value = v
    return value if value is not None else (spec[0][1] if spec else None)


def find_recoveries(
    points: list[tuple[float, str, float | None]],
    targets: dict[str, float | list[tuple[float, float]]],
    tolerance: float = 0.3,
    max_minutes: float = 240,
) -> list[Recovery]:
    """Relances après réduit, à partir de (t, programme, T° ambiante) triés par t."""
    def base(program: str) -> str:
        return program.removesuffix("EnergySaving").lower()

    recoveries: list[Recovery] = []
    reduced_since: int | None = 0 if points and base(points[0][1]) == "reduced" else None
    for i in range(1, len(points)):
        prev_prog, prog = base(points[i - 1][1]), base(points[i][1])
        if prog == "reduced" and prev_prog != "reduced":
            reduced_since = i
        if prev_prog != "reduced" or prog not in ("normal", "comfort") or prog not in targets:
            continue
        t0, _, room0 = points[i]
        if room0 is None:
            continue
        target = _target_at(targets[prog], t0)  # consigne de l'époque, pas l'actuelle
        if target is None:
            continue
        start_night = reduced_since if reduced_since is not None else i
        night = [p[2] for p in points[start_night:i] if p[2] is not None]
        drop = (night[0] - min(night)) if night else 0.0
        minutes = None
        for t, p, room in points[i:]:
            if t - t0 > max_minutes * 60 or base(p) == "reduced":
                break
            if room is not None and room >= target - tolerance:
                minutes = (t - t0) / 60
                break
        recoveries.append(Recovery(t0, room0, target, minutes, drop))
        reduced_since = None
    return recoveries


def recovery_advice(recoveries: list[Recovery]) -> str:
    if not recoveries:
        return "Aucune relance après réduit détectée : la chaudière ne passe peut-être jamais en réduit."
    done = sorted(r.minutes for r in recoveries if r.minutes is not None)
    missed = sum(1 for r in recoveries if r.minutes is None)
    drop = sorted(r.night_drop for r in recoveries)[len(recoveries) // 2]
    if missed > len(recoveries) / 2:
        return ("La consigne n'est souvent pas atteinte après la relance : avancer l'heure de relance "
                "ou remonter la consigne réduite.")
    med = done[len(done) // 2]
    if med > 120:
        return (f"Relance longue ({med:.0f} min en médiane) : avancer la relance d'environ "
                f"{med - 60:.0f} min ou remonter la consigne réduite d'1 °C.")
    if med <= 30 and drop < 1.0:
        return (f"La maison perd peu la nuit ({drop:.1f} K) et remonte vite ({med:.0f} min) : "
                "on peut baisser la consigne réduite d'1 °C ou retarder la relance pour économiser.")
    return f"Réduit bien réglé : {drop:.1f} K perdus la nuit, consigne atteinte en {med:.0f} min."
