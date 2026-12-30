"""Jugement d'un ordre de chauffe d'après la puissance du compteur (spec
018, research R2) — module pur, sans import Home Assistant.

Un ordre suivi fait monter ou baisser la puissance de la maison d'à peu
près la puissance des radiateurs commandés. La puissance est relue comme
une fonction en escalier sur une fenêtre avant l'ordre et une après ; le
saut est la différence des médianes. Dans le doute, le verdict est
« unknown » avec sa raison, jamais un verdict forcé.

Instants en secondes epoch, puissances en W (ou VA).
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from itertools import combinations
from statistics import median
from typing import Any, NamedTuple

BEFORE = 45  # s : fenêtre avant la première émission
SETTLE = 20  # s : relais, lecture du compteur et remontée Zigbee
AFTER = 85  # s : fin de la fenêtre après la dernière émission
VERDICT_DELAY = 92  # s : verdict, au-delà des 90 s entre deux trames d'un récepteur
MIN_WINDOW = 25  # s : en dessous, deux ordres sont trop rapprochés
STEP = 5  # s : pas de relecture
STABLE_SHARE = 0.7  # part des points proches de la médiane
TOLERANCE = 0.15  # de la valeur visée
TOLERANCE_MIN = 0.2  # du plus petit radiateur

FOLLOWED = "followed"
NOT_FOLLOWED = "not_followed"
PARTIAL = "partial"
UNKNOWN = "unknown"
RESULTS = (FOLLOWED, NOT_FOLLOWED, PARTIAL, UNKNOWN)
FAILURES = (NOT_FOLLOWED, PARTIAL)


class OrderCheckRow(NamedTuple):
    """Ligne `order_check` de l'historique (data-model.md)."""

    at: int
    attempt: int
    heating: bool
    radiators: tuple[str, ...]
    expected: int
    measured: int | None
    result: str
    reason: str | None


class Judgement(NamedTuple):
    result: str
    reason: str | None = None
    measured: int | None = None
    # Puissance qui n'a pas suivi : attendue d'un second essai.
    missing: int = 0


def _window(
    samples: Sequence[tuple[float, float | None]], start: float, end: float
) -> list[float] | None:
    """Puissance tous les `STEP` s sur `[start, end]` ; `None` si elle est
    inconnue à un moment."""
    values: list[float] = []
    index, current = 0, None
    t = start
    while t <= end:
        while index < len(samples) and samples[index][0] <= t:
            current = samples[index][1]
            index += 1
        if current is None:
            return None
        values.append(current)
        t += STEP
    return values


def _stable(values: list[float], center: float, tolerance: float) -> bool:
    near = sum(1 for v in values if abs(v - center) <= tolerance)
    return near >= STABLE_SHARE * len(values)


def judge(
    samples: Sequence[tuple[float, float | None]],
    first: float,
    last: float,
    heating: bool,
    powers: Sequence[int],
    *,
    confirmed: bool = True,
    previous: float | None = None,
    following: float | None = None,
) -> Judgement:
    """Verdict d'un ordre émis de `first` à `last` vers des radiateurs de
    puissances `powers`.

    `previous` / `following` : dernier changement d'ordre d'avant et
    premier d'après, qui raccourcissent les fenêtres. `confirmed` faux :
    l'état d'avant n'est pas sûr, l'absence de saut ne prouve rien.
    """
    start, end = first - BEFORE, last + AFTER
    if previous is not None:
        start = max(start, previous + SETTLE)
    if following is not None:
        end = min(end, following)
    if first - start < MIN_WINDOW or end - (last + SETTLE) < MIN_WINDOW:
        return Judgement(UNKNOWN, "overlap")

    before = _window(samples, start, first - 1)
    after = _window(samples, last + SETTLE, end)
    if before is None or after is None:
        return Judgement(UNKNOWN, "no_data")

    floor = TOLERANCE_MIN * min(powers)
    low, high = median(before), median(after)
    if not _stable(before, low, floor) or not _stable(after, high, floor):
        return Judgement(UNKNOWN, "unstable")

    step = high - low if heating else low - high
    measured = round(step)
    total = sum(powers)
    sums = {
        sum(group) for size in range(len(powers) + 1) for group in combinations(powers, size)
    }
    nearest = min(sums, key=lambda s: abs(step - s))
    if abs(step - nearest) > max(floor, TOLERANCE * nearest):
        return Judgement(UNKNOWN, "mismatch", measured)
    if nearest == total:
        return Judgement(FOLLOWED, None, measured)
    if not confirmed:
        return Judgement(UNKNOWN, "unconfirmed", measured)
    return Judgement(
        NOT_FOLLOWED if nearest == 0 else PARTIAL, None, measured, total - nearest
    )


def summarize(rows: Sequence[OrderCheckRow], radiator_id: str) -> dict[str, Any] | None:
    """Dernier verdict d'un radiateur et décompte des premiers essais
    (contracts/websocket-api.md) ; `rows` triées par instant."""
    own = [row for row in rows if radiator_id in row.radiators]
    if not own:
        return None
    last = own[-1]
    counts = dict.fromkeys(RESULTS, 0)
    for row in own:
        if row.attempt == 1:
            counts[row.result] += 1
    return {
        "last": {
            "at": datetime.fromtimestamp(last.at, timezone.utc).isoformat(),
            "heating": last.heating,
            "attempt": last.attempt,
            "result": last.result,
            "reason": last.reason,
            "expected": last.expected,
            "measured": last.measured,
        },
        "counts": counts,
    }
