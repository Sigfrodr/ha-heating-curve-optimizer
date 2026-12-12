import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "custom_components", "heating_curve_optimizer"))

from analysis import (  # noqa: E402
    AlertInputs,
    BurnerStats,
    RoomReading,
    burner_stats,
    catch_up_since,
    drop_frozen_samples,
    drop_warmup_samples,
    effective_error,
    evaluate_alerts,
    failsafe_action,
    find_recoveries,
    long_setback,
    recovery_advice,
    recovery_over,
    room_frozen,
    trv_still_stuck,
    trv_stuck_open,
    valve_check_margin,
    warming_up,
)


def test_effective_error_coldest_demanding_room_wins():
    rooms = [
        RoomReading("cuisine", +1.5, False),
        RoomReading("chambre", -0.8, True),
        RoomReading("salon", -0.2, True),
    ]
    assert effective_error(rooms) == (-0.8, "chambre")


def test_effective_error_nobody_demanding_gives_margin():
    rooms = [RoomReading("a", 0.6, False), RoomReading("b", 1.4, False)]
    assert effective_error(rooms) == (0.6, "a")


def test_effective_error_ignores_warm_room_that_is_closed():
    # Une pièce surchauffée vanne fermée ne doit pas faire baisser la courbe
    # tant qu'une autre pièce réclame.
    rooms = [RoomReading("a", 3.0, False), RoomReading("b", 0.1, True)]
    assert effective_error(rooms)[0] == 0.1


def test_effective_error_empty():
    assert effective_error([]) is None


def test_burner_stats_window():
    snaps = [{"t": i * 3600, "starts": 100 + 3 * i, "hours": 50 + 0.25 * i} for i in range(30)]
    b = burner_stats(snaps, now=29 * 3600, window_hours=24)
    assert b.starts == 72 and abs(b.hours - 6) < 1e-9
    assert abs(b.cycle_minutes - 5) < 1e-9


def test_burner_stats_needs_enough_history():
    snaps = [{"t": 0, "starts": 1, "hours": 1}, {"t": 3600, "starts": 2, "hours": 1}]
    assert burner_stats(snaps, now=3600) is None


def test_alerts():
    base = dict(pressure=1.2, min_pressure=1.0, climate_unavailable_minutes=0,
                frost_protection=False, burner=None, short_cycle_minutes=10)
    assert evaluate_alerts(AlertInputs(**base)) == {}
    low = evaluate_alerts(AlertInputs(**{**base, "pressure": 0.8}))
    assert set(low) == {"pressure"}
    cyc = evaluate_alerts(AlertInputs(**{**base, "burner": BurnerStats(40, 3, 24)}))
    assert set(cyc) == {"short_cycling"}
    ok = evaluate_alerts(AlertInputs(**{**base, "burner": BurnerStats(10, 8, 24)}))
    assert ok == {}


def _night(start_room=19.0, drop=1.5, recover_minutes=45, target=19.0):
    pts = []
    t = 0
    for i in range(8 * 6):  # réduit 8 h, une mesure / 10 min
        pts.append((t, "reducedEnergySaving", start_room - drop * i / 47))
        t += 600
    low = start_room - drop
    steps = max(1, recover_minutes // 10)
    for i in range(steps + 6):
        room = min(target, low + (target - low) * (i / steps))
        pts.append((t, "comfortEnergySaving", room))
        t += 600
    return pts


def test_find_recoveries():
    rec = find_recoveries(_night(recover_minutes=60), {"comfort": 19.0})
    assert len(rec) == 1
    assert 40 <= rec[0].minutes <= 60
    assert abs(rec[0].night_drop - 1.5) < 0.05


def test_recovery_advice():
    fast = find_recoveries(_night(drop=0.4, recover_minutes=10), {"comfort": 19.0})
    assert "baisser la consigne réduite" in recovery_advice(fast)
    slow = find_recoveries(_night(drop=3, recover_minutes=180), {"comfort": 19.0})
    assert "Relance longue" in recovery_advice(slow)
    assert "Aucune relance" in recovery_advice([])


def test_recovery_uses_setpoint_of_the_time():
    from analysis import find_recoveries  # noqa: PLC0415

    h = 3600
    points = [(0, "reduced", 17.0), (6 * h, "comfortEnergySaving", 17.5), (7 * h, "comfortEnergySaving", 19.0)]
    # consigne confort 19 °C ce jour-là, passée à 21 °C le lendemain : la relance est réussie
    rec = find_recoveries(points, {"comfort": [(0, 19.0), (30 * h, 21.0)]})
    assert rec[0].target == 19.0 and rec[0].minutes == 60


def test_room_frozen_needs_time_and_burner_starts():
    # 22/10/2026 : Vitotrol figé à 20,8 °C, le brûleur a démarré toutes les heures
    assert room_frozen(4.0, 4)
    assert room_frozen(3.0, 3)
    # nuit ou mi-saison : valeur stable près de 5 h sans démarrage du brûleur
    assert not room_frozen(4.8, 0)
    # en chauffe, une valeur reste stable 2,4 h au plus (relevés du 31/10 au 07/11/2026)
    assert not room_frozen(2.5, 4)
    assert not room_frozen(3.0, 2)
    assert not room_frozen(10, None)


def test_room_frozen_alert():
    alerts = evaluate_alerts(AlertInputs(
        pressure=1.4, min_pressure=0.9, climate_unavailable_minutes=0, frost_protection=False,
        burner=None, short_cycle_minutes=10, room_frozen=(20.8, 4.2, 4),
    ))
    assert alerts["room_frozen"].startswith("Température ambiante figée à 20.8 °C depuis 4 h")


def test_drop_frozen_samples():
    ok = [{"t": i * 600, "room": 20.5 + 0.1 * (i % 3)} for i in range(6)]
    frozen = [{"t": 3600 + i * 600, "room": 20.8} for i in range(30)]  # 4 h 50 à la même valeur
    after = [{"t": 30000, "room": 23.2}, {"t": 30600, "room": 22.8}]
    assert drop_frozen_samples(ok + frozen + after) == ok + after
    short = [{"t": i * 600, "room": 21.0} for i in range(15)]  # 2 h 20 stable : normal
    assert drop_frozen_samples(short) == short


def test_failsafe_action():
    # sonde figée, pièce à 22,6 pour 21 de consigne : on abaisse
    assert failsafe_action(False, True, 22.6, 21) == "engage"
    assert failsafe_action(False, True, 22.4, 21) is None
    assert failsafe_action(False, False, 24, 21) is None  # sonde saine : la chaudière régule seule
    assert failsafe_action(False, True, None, 21) is None
    # abaissé : on garde tant que la pièce n'est pas redescendue sous la consigne
    assert failsafe_action(True, True, 21.0, 21) is None
    assert failsafe_action(True, True, 20.5, 21) == "release"
    assert failsafe_action(True, False, 23, 21) == "release"  # sonde repartie
    assert failsafe_action(True, True, None, 21) == "release"  # référence muette : on rend la main


def test_catch_up_after_room_target_rise():
    settle = 7200
    assert catch_up_since(None, 17, 17.5, 0, settle) is None  # première lecture
    # planning 17 → 19,5 °C : la pièce est en rattrapage, quelle que soit la courbe
    assert catch_up_since((17, None), 19.5, 17.6, 1000, settle) == 1000
    assert catch_up_since((19.5, 1000), 19.5, 18.9, 4000, settle) == 1000
    # consigne atteinte, consigne redescendue ou délai dépassé : la pièce compte de nouveau
    assert catch_up_since((19.5, 1000), 19.5, 19.5, 4000, settle) is None
    assert catch_up_since((19.5, 1000), 17, 18.9, 4000, settle) is None
    assert catch_up_since((19.5, 1000), 19.5, 18.9, 1000 + settle, settle) is None
    # petite retouche de consigne, ou hausse alors que la pièce est déjà assez chaude
    assert catch_up_since((19, None), 19.3, 18.5, 1000, settle) is None
    assert catch_up_since((17, None), 19, 19.4, 1000, settle) is None


def test_recovery_after_long_setback():
    assert long_setback(False, 46)  # mode vacances du vendredi soir au dimanche
    assert not long_setback(False, 7)  # nuit en réduit
    assert not long_setback(True, 46)  # confort toute la journée
    since = 0.0
    # 30/11/2026 : salon à 19,1 °C pour 21, la remontée continue ; finie à la consigne moins la tolérance
    assert not recovery_over(since, 14 * 3600, 19.1, 21, 0.3)
    assert recovery_over(since, 15 * 3600, 20.7, 21, 0.3)
    assert recovery_over(since, 48 * 3600, 19.0, 21, 0.3)  # au plus 48 h
    assert not recovery_over(since, 3600, None, 21, 0.3)


def test_trv_stuck_open():
    m = 60
    # chambre parentale le 04/12/2026 : 22,8 → 23,9 °C pour 17 °C, chaudière en marche
    rising = [(i * 10 * m, 22.8 + 0.12 * i, 17) for i in range(10)]
    assert trv_stuck_open(rising, 90 * m)
    # pièce chaude mais qui redescend : la vanne ferme
    falling = [(i * 10 * m, 24.0 - 0.1 * i, 17) for i in range(10)]
    assert not trv_stuck_open(falling, 90 * m)
    # consigne qui vient de baisser (19 → 17) : la pièce est au-dessus sans être bloquée
    assert not trv_stuck_open([(0, 19.5, 19), *rising[1:]], 90 * m)
    # un peu au-dessus de la consigne seulement (soleil, cuisine) : rien
    assert not trv_stuck_open([(t, r - 4, c) for t, r, c in rising], 90 * m)
    # moins de 80 min d'historique : on attend
    assert not trv_stuck_open(rising[:5], 40 * m)
    # vérification une heure après la manœuvre
    assert trv_still_stuck(24.0, 24.1, 17) and not trv_still_stuck(24.0, 23.2, 17) and not trv_still_stuck(24, 19, 17)


def test_morning_warmup():
    h = 3600
    rising = [[i * h, 19.0 + 0.2 * i] for i in range(9)]
    assert warming_up(rising[:2], 1 * h, 19.2, 21, 0.3)  # moins de 2 h de recul
    assert warming_up(rising[:5], 4 * h, 19.8, 21, 0.3)  # monte encore
    assert not warming_up(rising, 9 * h, 20.7, 21, 0.3)  # consigne atteinte
    # grand froid (09/12/2026) : palier sous la consigne, la courbe est trop basse, la mesure compte
    assert not warming_up([[i * h, 20.4] for i in range(4)], 3 * h, 20.4, 21, 0.3)
    assert not warming_up(rising, 10 * h, 20.0, 21, 0.3)  # au plus 10 h
    assert not warming_up([], 3 * h, 19, 21, 0.3)


def test_drop_warmup_samples():
    def day(start, temps):
        return [{"t": start + i * 1800, "room": t, "target": 21} for i, t in enumerate(temps)]

    warm = day(0, [19.4, 19.6, 19.8, 20.0, 20.2, 20.4, 20.6, 20.8, 21.0, 21.0])
    assert [s["room"] for s in drop_warmup_samples(warm, 0.3)] == [20.8, 21.0, 21.0]
    plateau = day(86400, [20.3] * 10)
    assert drop_warmup_samples(warm + plateau, 0.3)[-10:] == plateau


def test_valve_check_margin_and_sun():
    assert valve_check_margin(-10, None) == 3.0  # nuit
    assert valve_check_margin(20, 62) is None  # éclaircies du 12/12/2026 : pas de détection
    assert valve_check_margin(20, None) is None  # couverture inconnue : prudence
    assert valve_check_margin(20, 95) == 4.0  # ciel couvert : marge plus large
    m = 60
    # 12/12/2026 : chambre parentale 18,5 → 20,0 °C au soleil pour 17 °C, de jour par ciel couvert : pas assez
    sunny = [(i * 10 * m, 18.5 + 0.17 * i, 17) for i in range(10)]
    assert trv_stuck_open(sunny, 90 * m, 3.0) and not trv_stuck_open(sunny, 90 * m, 4.0)


def test_outside_unavailable_alert():
    base = dict(pressure=1.2, min_pressure=0.9, climate_unavailable_minutes=0, frost_protection=False, burner=None,
                short_cycle_minutes=10)
    assert "outside_unavailable" in evaluate_alerts(AlertInputs(**base, outside_unavailable_minutes=90))
    assert "outside_unavailable" not in evaluate_alerts(AlertInputs(**base, outside_unavailable_minutes=30))
