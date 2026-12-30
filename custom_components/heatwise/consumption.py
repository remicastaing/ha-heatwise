"""Calcul de la consommation électrique (spec 019, research R1 à R3) —
module pur, sans import Home Assistant.

L'énergie du compteur et des appareils se déduit d'index cumulés ; celle
des radiateurs, de l'heure réelle des ordres émis, des verdicts du
compteur (spec 018) et de leur puissance. Instants en secondes epoch,
énergies en Wh.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from statistics import median
from typing import NamedTuple

from .order_check import FOLLOWED, NOT_FOLLOWED, PARTIAL, OrderCheckRow

HOUR = 3600
MAX_POWER = 50_000  # W : au-delà, l'avancée d'un index est une erreur
RECEIVER_CUTOFF = HOUR  # s sans aucune émission : le récepteur coupe
CHECK_MATCH = 90  # s entre la première émission vérifiée et les suivantes
CALIBRATION_MIN = 3  # ordres suivis avant de se fier à la puissance mesurée

PERIODS = ("day", "week", "month")


class Interval(NamedTuple):
    """Radiateur en marche, `factor` étant la part de sa puissance."""

    start: float
    end: float
    factor: float


def period_edges(period: str, offset: int, now: datetime) -> list[int]:
    """Bornes des cases d'une période civile locale : heures d'un jour,
    jours d'une semaine (lundi) ou d'un mois. `offset` 0 = en cours."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "day":
        start = midnight + timedelta(days=offset)
        end = start + timedelta(days=1)
        # Pas en temps absolu : un jour a 23 ou 25 h au changement d'heure.
        return list(range(int(start.timestamp()), int(end.timestamp()) + 1, HOUR))
    if period == "week":
        start = midnight + timedelta(days=7 * offset - midnight.weekday())
        end = start + timedelta(days=7)
    elif period == "month":
        months = midnight.year * 12 + midnight.month - 1 + offset
        start = midnight.replace(year=months // 12, month=months % 12 + 1, day=1)
        end = start.replace(
            year=(months + 1) // 12, month=(months + 1) % 12 + 1
        )
    else:
        raise ValueError(period)
    days = (end.date() - start.date()).days
    return [int((start + timedelta(days=i)).timestamp()) for i in range(days + 1)]


def _spread(
    start: float, end: float, amount: float, edges: Sequence[float], out: list[float | None]
) -> None:
    """Répartit `amount` uniformément sur `[start, end]` entre les cases."""
    for i in range(len(edges) - 1):
        if edges[i] >= end:
            break
        overlap = min(end, edges[i + 1]) - max(start, edges[i])
        if overlap > 0:
            out[i] = (out[i] or 0.0) + amount * overlap / (end - start)


def energy_between(
    points: Sequence[tuple[int, float]], edges: Sequence[float]
) -> list[float | None]:
    """Énergie de chaque case d'après des relevés `(instant, Wh cumulés)`
    triés ; `None` si aucun relevé n'encadre la case."""
    out: list[float | None] = [None] * (len(edges) - 1)
    for (a, before), (b, after) in zip(points, points[1:]):
        advance = after - before
        if b <= a or advance < 0 or advance > MAX_POWER * (b - a) / HOUR:
            continue
        _spread(a, b, advance, edges, out)
    return out


def _share(row: OrderCheckRow) -> float | None:
    """Part de l'ordre suivie d'après son verdict ; `None` = pas connue."""
    if row.result == FOLLOWED:
        return 1.0
    if row.result == NOT_FOLLOWED:
        return 0.0
    if row.result == PARTIAL and row.measured is not None and row.expected:
        return min(1.0, max(0.0, row.measured / row.expected))
    return None


def heating_factors(
    emissions: Iterable[tuple[float, bool]],
    checks: Sequence[OrderCheckRow],
    until: float,
) -> list[Interval]:
    """Marches d'un radiateur jusqu'à `until` d'après ses émissions
    `(instant, chauffe)` triées et les verdicts qui le concernent."""
    intervals: list[Interval] = []
    pending = list(checks)
    factor, since, last = 0.0, 0.0, None
    heading: bool | None = None

    def _close(at: float) -> None:
        end = min(at, last + RECEIVER_CUTOFF, until)
        if factor > 0 and end > since:
            intervals.append(Interval(since, end, factor))

    for at, heating in emissions:
        if at >= until:
            break
        if last is not None:
            _close(at)
            if at - last > RECEIVER_CUTOFF:
                factor, heading = 0.0, None
        row = next(
            (c for c in pending if c.heating == heating and c.at - 2 <= at <= c.at + CHECK_MATCH),
            None,
        )
        share = None
        if row is not None:
            pending.remove(row)
            share = _share(row)
        if share is not None:
            # Un ordre suivi en partie ne change que cette part de l'état.
            factor = factor + (1 - factor) * share if heating else factor * (1 - share)
        elif heading != heating:
            factor = 1.0 if heating else 0.0
        elif not heating:
            factor = 0.0  # arrêt répété, sans verdict contraire
        heading, since, last = heating, at, at
    if last is not None:
        _close(until)
    return intervals


def factor_hours(intervals: Iterable[Interval], edges: Sequence[float]) -> list[float]:
    """Heures de marche à pleine puissance dans chaque case."""
    out: list[float | None] = [0.0] * (len(edges) - 1)
    for start, end, factor in intervals:
        _spread(start, end, factor * (end - start) / HOUR, edges, out)
    return [value or 0.0 for value in out]


def calibration(checks: Iterable[OrderCheckRow]) -> float | None:
    """Puissance réelle / nominale d'une pièce d'après ses ordres suivis."""
    ratios = [
        row.measured / row.expected
        for row in checks
        if row.result == FOLLOWED and row.measured is not None and row.expected
    ]
    return median(ratios) if len(ratios) >= CALIBRATION_MIN else None
