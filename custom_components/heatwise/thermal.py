"""Apprentissage thermique d'une pièce (spec 016) — module pur.

Aucun import Home Assistant, aucune bibliothèque de calcul, aucun import
relatif : le banc
d'essai (`dev/tools/thermal_bench`) l'importe seul pour juger hors ligne
ce que la régulation apprend en ligne (research R9).

Modèle (research R1) : la charge de la stéatite `ℓ ∈ [0, 1]` suit

    ℓ ← ℓ·e^(−Δt/τ) + (1 − e^(−Δt/τ))·u        (u = 1 en chauffe)

et la montée qui suit une coupure vaut `Δ = K·ℓ + c`. Le pic prévu si la
pièce coupait maintenant est `T + K·ℓ + c`. `τ` est choisi dans une
grille, `(K, c)` par moindres carrés pondérés.

Les instants sont des secondes epoch UTC entières.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import math
from typing import Any, NamedTuple

# --- Paramètres (research R1, R3, R4) ---
TAU_GRID_MIN = (30, 45, 60, 90, 120)
TAU_DEFAULT_MIN = 60
TAU_TIE = 0.05  # °C : écart d'erreur sous lequel τ = TAU_DEFAULT_MIN
K_MIN, K_MAX = 0.0, 8.0
C_MIN, C_MAX = -1.0, 0.0
NARROW_LATENTS = 0.2  # étendue des ℓ sous laquelle c = 0
WINDOW = 14 * 86400
HALF_LIFE = 7 * 86400
MIN_CYCLES = 3
MAX_MAE = 0.5
LATENT_HISTORY = 8 * 3600
PEAK_WINDOW = 180 * 60
MAX_GAP = 15 * 60
PEAK_DECLINE = 0.2  # °C sous le pic pour le tenir pour atteint
# … ou plateau sans hausse : la SNZB-02D ne rapporte qu'à chaque variation
# et se tait sur un plateau, la baisse n'est alors jamais mesurée.
PEAK_PLATEAU = 30 * 60
NO_EFFECT = 0.2  # °C de montée minimale pendant le cycle
MANUAL_MARGIN = 30 * 60
UNCOMMANDED_WINDOW = 60 * 60
UNCOMMANDED_QUIET = 180 * 60  # aucune chauffe depuis, pour juger la montée
UNCOMMANDED_RISE = 0.3
OUTLIER_FACTOR = 3.0
OUTLIER_FLOOR = 1.0  # °C : un appoint ou une fenêtre, pas du bruit de sonde
OUTLIER_MIN_CYCLES = 5

STATUS_READY = "ready"
STATUS_LEARNING = "learning"

STATUS_HEATING = "heating"
STATUS_SUSPENDED = "suspended"
STATUS_SAFETY_STOP = "safety_stop"


class RegulationRow(NamedTuple):
    """Ligne `regulation` de l'historique (changement d'état)."""

    at: int
    target: float
    heating: bool
    status: str
    reason: str | None


@dataclass(frozen=True)
class CycleInputs:
    """Ce que l'historique fournit pour une pièce sur une période.

    - `measurements` : `(début, durée, température | None)` ;
    - `regulation` : lignes triées, la première pouvant être l'état
      antérieur au début de la période ;
    - `radio` : `(instant, trames jetées cumulées)` du dongle (spec 015).
    """

    measurements: Sequence[tuple[int, int, float | None]]
    regulation: Sequence[RegulationRow]
    radio: Sequence[tuple[int, int]] = ()


@dataclass(frozen=True)
class Cycle:
    """Une chauffe suivie de sa coupure et du pic qui suit (data-model.md)."""

    start: int
    cutoff: int
    temp_start: float | None
    temp_cutoff: float | None
    peak: float | None
    peak_at: int | None
    excluded: str | None = None

    @property
    def rise(self) -> float | None:
        if self.peak is None or self.temp_cutoff is None:
            return None
        return self.peak - self.temp_cutoff


@dataclass(frozen=True)
class LearningPoint:
    """Cycle retenu : charge à la coupure pour chaque `τ` et montée."""

    cutoff: int
    latents: dict[int, float]
    rise: float


@dataclass(frozen=True)
class RoomThermalModel:
    """Ce que Heatwise sait d'une pièce (data-model.md)."""

    status: str
    reason: str | None
    tau_min: int | None
    k: float | None
    c: float | None
    mae: float | None
    cycles_used: int
    discarded: dict[str, int] = field(default_factory=dict)
    updated_at: int = 0

    @classmethod
    def empty(
        cls, reason: str, now: int, discarded: dict[str, int] | None = None
    ) -> RoomThermalModel:
        return cls(STATUS_LEARNING, reason, None, None, None, None, 0, discarded or {}, now)

    @property
    def ready(self) -> bool:
        return self.status == STATUS_READY

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "tau_min": self.tau_min,
            "k": None if self.k is None else round(self.k, 3),
            "c": None if self.c is None else round(self.c, 3),
            "mae": None if self.mae is None else round(self.mae, 3),
            "cycles_used": self.cycles_used,
            "discarded": dict(self.discarded),
            "updated_at": self.updated_at,
        }


# --- Charge de la stéatite (research R2) ---


def heating_transitions(rows: Sequence[RegulationRow]) -> list[tuple[int, bool]]:
    """Changements de chauffe réels, sans les lignes qui ne la changent pas."""
    transitions: list[tuple[int, bool]] = []
    for row in rows:
        if not transitions or transitions[-1][1] != row.heating:
            transitions.append((row.at, row.heating))
    return transitions


def latent(
    transitions: Sequence[tuple[int, bool]], since: int, now: int, tau_min: float
) -> float:
    """Charge `ℓ` à `now`, en partant d'une stéatite froide à `since`.

    `transitions` : `(instant, chauffe)` triés ; l'état avant la première
    transition est « arrêt ». L'appelant garantit que `since` est assez
    ancien (`LATENT_HISTORY`) pour que l'hypothèse de départ soit sans
    effet.
    """
    tau = tau_min * 60
    heating = False
    for at, state in transitions:
        if at > since:
            break
        heating = state
    value = 0.0
    t = since
    for at, state in transitions:
        if at <= since:
            continue
        if at >= now:
            break
        value = _charge(value, heating, at - t, tau)
        t, heating = at, state
    return _charge(value, heating, max(0, now - t), tau)


def _charge(value: float, heating: bool, seconds: float, tau: float) -> float:
    a = math.exp(-seconds / tau)
    return min(1.0, max(0.0, a * value + (1 - a) * (1.0 if heating else 0.0)))


# --- Cycles (research R3) ---


def _points(measurements: Sequence[tuple[int, int, float | None]]) -> list[tuple[int, float]]:
    return sorted(
        (start + duration // 2, temp)
        for start, duration, temp in measurements
        if temp is not None
    )


def _value_at(points: list[tuple[int, float]], at: int) -> float | None:
    value = None
    for t, temp in points:
        if t > at:
            break
        value = temp
    return value


def _has_gap(points: list[tuple[int, float]], start: int, end: int) -> bool:
    previous = start
    for t, _ in points:
        if t < start:
            continue
        if t > end:
            break
        if t - previous > MAX_GAP:
            return True
        previous = t
    return end - previous > MAX_GAP


def _discarded_frames(radio: Sequence[tuple[int, int]], start: int, end: int) -> int | None:
    """Trames jetées sur `[start, end]` ; `None` sans relevé (version
    antérieure à 0.0.27). Un compteur qui baisse = dongle redémarré."""
    rows = [count for at, count in radio if start <= at <= end]
    if not rows:
        return None
    total = 0
    for before, after in zip(rows, rows[1:]):
        if after > before:
            total += after - before
    return total


def extract_cycles(inputs: CycleInputs, now: int) -> list[Cycle]:
    """Cycles terminés (pic atteint ou fenêtre close), exploitables ou
    écartés avec leur raison. Un cycle dont le pic n'est pas encore connu
    n'est pas renvoyé."""
    rows = sorted(inputs.regulation, key=lambda r: r.at)
    points = _points(inputs.measurements)

    # Épisodes de chauffe : [indice de début, indice de fin (coupure)].
    episodes: list[tuple[int, int | None]] = []
    begin: int | None = None
    for i, row in enumerate(rows):
        if row.heating and begin is None:
            begin = i
        elif not row.heating and begin is not None:
            episodes.append((begin, i))
            begin = None
    if begin is not None:
        episodes.append((begin, None))

    cycles: list[Cycle] = []
    previous_cutoff: int | None = None
    for n, (first, last) in enumerate(episodes):
        episode = rows[first:last]
        start = rows[first].at
        if last is None or not any(r.status == STATUS_HEATING for r in episode):
            if last is not None:
                previous_cutoff = rows[last].at
            continue
        cutoff_row = rows[last]
        cutoff = cutoff_row.at
        restart = episodes[n + 1][0] if n + 1 < len(episodes) else None
        restart_at = rows[restart].at if restart is not None else None
        natural_end = cutoff + PEAK_WINDOW
        window_end = min(natural_end, restart_at) if restart_at is not None else natural_end

        after = [(t, v) for t, v in points if cutoff <= t <= window_end]
        peak = peak_at = None
        declined_at = None
        for t, v in after:
            if peak is None or v > peak:
                peak, peak_at = v, t
            elif v <= peak - PEAK_DECLINE or t - peak_at >= PEAK_PLATEAU:
                declined_at = t  # pic confirmé (baisse ou plateau)
                break
        if declined_at is None:
            if restart_at is None and natural_end > now:
                previous_cutoff = cutoff
                continue  # pic pas encore connu
        end = declined_at if declined_at is not None else window_end

        temp_start = _value_at(points, start)
        temp_cutoff = _value_at(points, cutoff)
        excluded = _exclusion(
            rows, points, inputs.radio, start, cutoff, end,
            cutoff_row, declined_at, temp_start, peak, previous_cutoff,
        )
        cycles.append(
            Cycle(start, cutoff, temp_start, temp_cutoff, peak, peak_at, excluded)
        )
        previous_cutoff = cutoff
    return cycles


def _exclusion(
    rows: list[RegulationRow],
    points: list[tuple[int, float]],
    radio: Sequence[tuple[int, int]],
    start: int,
    cutoff: int,
    end: int,
    cutoff_row: RegulationRow,
    declined_at: int | None,
    temp_start: float | None,
    peak: float | None,
    previous_cutoff: int | None,
) -> str | None:
    if any(
        r.status == STATUS_SUSPENDED for r in rows if start - MANUAL_MARGIN <= r.at <= cutoff
    ):
        return "manual"
    # Un arrêt de sécurité *après* la coupure (sonde muette sur le plateau
    # du pic, radiateur déjà arrêté) ne change rien à la montée : seuls
    # les trous de mesure comptent, jugés par `gap`.
    if cutoff_row.status == STATUS_SAFETY_STOP:
        return "safety"
    discarded = _discarded_frames(radio, start, cutoff)
    if discarded is None or discarded > 0:
        return "radio"
    if _has_gap(points, start, end):
        return "gap"
    if declined_at is None or peak is None:
        return "truncated"
    if temp_start is None or peak < temp_start + NO_EFFECT:
        return "no_effect"
    if previous_cutoff is None or start - previous_cutoff >= UNCOMMANDED_QUIET:
        before = [v for t, v in points if start - UNCOMMANDED_WINDOW <= t <= start]
        if before and temp_start - min(before) > UNCOMMANDED_RISE:
            return "uncommanded_heat"
    return None


# --- Apprentissage (research R1, R4) ---


def _solve(
    xs: Sequence[float], ys: Sequence[float], ws: Sequence[float]
) -> tuple[float, float]:
    sw = sum(ws)
    swx = sum(w * x for w, x in zip(ws, xs))
    swy = sum(w * y for w, y in zip(ws, ys))
    swxx = sum(w * x * x for w, x in zip(ws, xs))
    swxy = sum(w * x * y for w, x, y in zip(ws, xs, ys))
    k = c = 0.0
    if len(xs) >= 2 and max(xs) - min(xs) >= NARROW_LATENTS:
        det = sw * swxx - swx * swx
        if det > 1e-12:
            k = (sw * swxy - swx * swy) / det
            c = (swy - k * swx) / sw
        if c > C_MAX:
            c = C_MAX
        elif c < C_MIN:
            c = C_MIN
        k = (swxy - c * swx) / swxx if swxx > 1e-12 else 0.0
    elif swxx > 1e-12:
        k = swxy / swxx
    return min(K_MAX, max(K_MIN, k)), c


def _loo_mae(
    xs: list[float], ys: list[float], ws: list[float]
) -> float | None:
    if len(xs) < 2:
        return None
    errors = []
    for i in range(len(xs)):
        k, c = _solve(xs[:i] + xs[i + 1 :], ys[:i] + ys[i + 1 :], ws[:i] + ws[i + 1 :])
        errors.append(abs(k * xs[i] + c - ys[i]))
    return sum(errors) / len(errors)


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    middle = n // 2
    return ordered[middle] if n % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def fit(
    points: Sequence[LearningPoint],
    now: int,
    discarded: dict[str, int] | None = None,
) -> RoomThermalModel:
    """Apprend `(τ, K, c)` sur les cycles des 14 derniers jours."""
    discarded = dict(discarded or {})
    kept = [p for p in points if now - WINDOW <= p.cutoff <= now]
    if not kept:
        return RoomThermalModel.empty("not_enough_cycles", now, discarded)
    ws = [2 ** (-(now - p.cutoff) / HALF_LIFE) for p in kept]
    ys = [p.rise for p in kept]

    if len(kept) >= OUTLIER_MIN_CYCLES:
        xs = [p.latents[TAU_DEFAULT_MIN] for p in kept]
        k, c = _solve(xs, ys, ws)
        residuals = [y - (k * x + c) for x, y in zip(xs, ys)]
        middle = _median(residuals)
        spread = _median([abs(r - middle) for r in residuals])
        limit = max(OUTLIER_FACTOR * spread, OUTLIER_FLOOR)
        # Au plus un cycle sur cinq : au-delà, c'est du bruit, pas un accident.
        worst = sorted(
            (i for i, r in enumerate(residuals) if abs(r - middle) > limit),
            key=lambda i: -abs(residuals[i] - middle),
        )[: len(kept) // OUTLIER_MIN_CYCLES]
        inliers = [i for i in range(len(kept)) if i not in worst]
        outliers = len(worst)
        if outliers:
            discarded["outlier"] = discarded.get("outlier", 0) + outliers
            kept = [kept[i] for i in inliers]
            ws = [ws[i] for i in inliers]
            ys = [ys[i] for i in inliers]

    errors: dict[int, float | None] = {}
    for tau in TAU_GRID_MIN:
        errors[tau] = _loo_mae([p.latents[tau] for p in kept], ys, ws)
    known = {tau: e for tau, e in errors.items() if e is not None}
    if known:
        best = min(known.values())
        default = known.get(TAU_DEFAULT_MIN)
        if default is not None and default <= best + TAU_TIE:
            tau = TAU_DEFAULT_MIN
        else:
            tau = min(known, key=lambda t: (known[t], t))
    else:
        tau = TAU_DEFAULT_MIN
    k, c = _solve([p.latents[tau] for p in kept], ys, ws)
    mae = errors[tau]

    if len(kept) < MIN_CYCLES:
        status, reason = STATUS_LEARNING, "not_enough_cycles"
    elif mae is None or mae > MAX_MAE:
        status, reason = STATUS_LEARNING, "inaccurate"
    else:
        status, reason = STATUS_READY, None
    return RoomThermalModel(status, reason, tau, k, c, mae, len(kept), discarded, now)


def learning_points(
    cycles: Sequence[Cycle],
    transitions: Sequence[tuple[int, bool]],
    history_start: int,
) -> tuple[list[LearningPoint], dict[str, int]]:
    """Cycles retenus avec leur charge à la coupure, et compte des écartés."""
    points: list[LearningPoint] = []
    discarded: dict[str, int] = {}
    for cycle in cycles:
        reason = cycle.excluded
        if reason is None and cycle.cutoff - history_start < LATENT_HISTORY:
            reason = "latent_unknown"
        if reason is not None or cycle.rise is None:
            reason = reason or "truncated"
            discarded[reason] = discarded.get(reason, 0) + 1
            continue
        since = cycle.cutoff - LATENT_HISTORY
        latents = {
            tau: latent(transitions, since, cycle.cutoff, tau) for tau in TAU_GRID_MIN
        }
        points.append(LearningPoint(cycle.cutoff, latents, cycle.rise))
    return points, discarded


def learn(inputs: CycleInputs, now: int, since: int | None = None) -> RoomThermalModel:
    """Apprentissage complet d'une pièce à partir de son historique.

    `since` : changement de radiateurs ; les cycles commencés avant sont
    ignorés (FR-017).
    """
    rows = sorted(inputs.regulation, key=lambda r: r.at)
    starts = [r.at for r in rows] + [m[0] for m in inputs.measurements]
    if not starts:
        return RoomThermalModel.empty("not_enough_cycles", now)
    history_start = min(starts)
    cycles = [
        c
        for c in extract_cycles(inputs, now)
        if now - WINDOW <= c.cutoff and (since is None or c.start >= since)
    ]
    points, discarded = learning_points(cycles, heating_transitions(rows), history_start)
    model = fit(points, now, discarded)
    if (
        since is not None
        and model.reason == "not_enough_cycles"
        and now - since < WINDOW
    ):
        model = RoomThermalModel(
            model.status, "radiators_changed", model.tau_min, model.k, model.c,
            model.mae, model.cycles_used, model.discarded, model.updated_at,
        )
    return model


def predicted_peak(
    model: RoomThermalModel | None, measured: float | None, charge: float | None
) -> float | None:
    """Pic attendu si la pièce coupait maintenant (`None` si inconnu)."""
    if model is None or model.k is None or model.c is None:
        return None
    if measured is None or charge is None:
        return None
    return measured + model.k * charge + model.c
