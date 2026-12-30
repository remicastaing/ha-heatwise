"""Estimation des radiateurs que Heatwise ne pilote pas (spec 019,
research R4 et R5) — module pur, sans import Home Assistant.

Une marche est une hausse de la puissance du radiateur suivie d'une baisse
de même taille, qu'aucun ordre Heatwise n'explique ; une sonde dans la
pièce écarte une marche longue qui ne la réchauffe pas. Le résultat reste
une estimation : un autre appareil de même puissance peut y figurer.
"""
from __future__ import annotations

from collections.abc import Sequence
from typing import NamedTuple

# Détection des sauts.
STEP_MIN = 300  # W : en dessous, variation ordinaire de la maison
SETTLED = 150  # W entre deux relevés d'un niveau tenu

# Appariement.
TOLERANCE = 0.1
TOLERANCE_MIN = 100  # W
RUN_MIN = 5 * 60
RUN_MAX = 12 * 3600
FLOOR = 0.8  # maison sous cette part de la puissance : radiateur éteint
# Écart entre l'émission d'un ordre et le saut lu au compteur.
ORDER_BEFORE, ORDER_AFTER = 5, 45
ORDER_TOLERANCE = 0.25
# Confirmation par la sonde.
WARMING_AFTER = 30 * 60
WARMING_MIN = 0.2  # °C


class PowerStep(NamedTuple):
    """Saut de puissance ; `before == after` marque un (re)démarrage."""

    at: float
    before: float
    after: float


class Heater(NamedTuple):
    name: str
    power: float
    # Températures `(instant, °C)` de sa pièce ; vide sans sonde.
    temperatures: Sequence[tuple[float, float]] = ()


class KnownChange(NamedTuple):
    """Changement d'ordre Heatwise et tailles de saut possibles."""

    at: float
    heating: bool
    powers: Sequence[float]


class StepDetector:
    """Transforme les relevés du compteur en sauts, au fil de l'eau."""

    def __init__(self) -> None:
        self._level: float | None = None
        self._moving: tuple[float, float] | None = None

    def feed(self, at: float, value: float | None) -> PowerStep | None:
        if value is None:
            self._level = self._moving = None
            return None
        if self._level is None:
            self._level = value
            return PowerStep(at, value, value)
        if abs(value - self._level) < STEP_MIN:
            self._level, self._moving = value, None
            return None
        if self._moving is None:
            self._moving = (at, value)
            return None
        since, previous = self._moving
        if abs(value - previous) > SETTLED:
            self._moving = (since, value)
            return None
        step = PowerStep(since, self._level, value)
        self._level, self._moving = value, None
        return step


def _explained(step: PowerStep, known: Sequence[KnownChange]) -> bool:
    delta = step.after - step.before
    return any(
        change.heating == (delta > 0)
        and -ORDER_BEFORE <= step.at - change.at <= ORDER_AFTER
        and any(abs(abs(delta) - p) <= ORDER_TOLERANCE * p for p in change.powers)
        for change in known
    )


def _warms(heater: Heater, start: float, end: float) -> bool:
    """Faux seulement si la sonde montre qu'une marche longue n'a pas
    réchauffé la pièce."""
    if end - start < WARMING_AFTER:
        return True
    before = [t for at, t in heater.temperatures if start - 3600 <= at <= start]
    during = [t for at, t in heater.temperatures if start < at <= end + WARMING_AFTER]
    if not before or not during:
        return True
    return max(during) - before[-1] >= WARMING_MIN


def estimate_runs(
    steps: Sequence[PowerStep],
    heaters: Sequence[Heater],
    known: Sequence[KnownChange],
    now: float,
) -> dict[str, list[tuple[float, float]]]:
    """Marches `(début, fin)` de chaque radiateur ; `steps` triés."""
    runs: dict[str, list[tuple[float, float]]] = {h.name: [] for h in heaters}
    running: dict[str, float] = {}

    def _nearest(size: float, candidates: list[Heater]) -> Heater | None:
        matching = [
            h for h in candidates
            if abs(size - h.power) <= max(TOLERANCE * h.power, TOLERANCE_MIN)
        ]
        return min(matching, key=lambda h: abs(size - h.power), default=None)

    def _end(heater: Heater, at: float) -> None:
        start = running.pop(heater.name)
        if RUN_MIN <= at - start <= RUN_MAX and _warms(heater, start, at):
            runs[heater.name].append((start, at))

    for step in steps:
        delta = step.after - step.before
        if delta == 0:
            running.clear()  # interruption des relevés : fin inconnue
            continue
        if not _explained(step, known):
            if delta > 0:
                # Déjà en marche : la baisse précédente a été manquée.
                heater = _nearest(delta, list(heaters))
                if heater is not None:
                    running[heater.name] = step.at
            else:
                heater = _nearest(-delta, [h for h in heaters if h.name in running])
                if heater is not None:
                    _end(heater, step.at)
        for heater in heaters:
            if heater.name in running and step.after < FLOOR * heater.power:
                _end(heater, step.at)
    for heater in heaters:
        if heater.name in running:
            _end(heater, now)
    return runs
