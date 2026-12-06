"""Décision de régulation d'une pièce (spec 008) — module pur.

Aucun import Home Assistant : la décision se teste avec des instants
arbitraires, sans `hass` (principe IV). C'est le **seul** endroit à
modifier pour changer l'algorithme de pilotage (anticipation,
température extérieure, inertie de la pièce…) : voir
`specs/008-heatwise-regulation-auto/contracts/regulation-policy.md`.

- `RoomInputs` : tout ce qu'une politique peut lire. Une entrée future
  s'ajoute comme champ optionnel valant `None` par défaut.
- `RegulationPolicy` : l'algorithme, `decide(inputs) -> Decision`.
- `AnticipatedPolicy` (spec 016) : arrêt anticipé appris, qui compose
  l'hystérésis (`specs/016-heatwise-arret-anticipe/contracts/`).
- `decide(inputs, policy)` : applique d'abord les garde-fous sonde
  (principe I), puis seulement délègue à la politique, qui ne voit donc
  jamais une mesure absente, invalide ou périmée.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol


class SensorHealth(StrEnum):
    """État de la sonde de la pièce (data-model.md)."""

    OK = "ok"
    NONE = "none"  # pas de sonde associée à la pièce
    MISSING = "missing"  # entité configurée mais sans état
    UNAVAILABLE = "unavailable"  # unavailable / unknown
    INVALID = "invalid"  # état non numérique
    STALE = "stale"  # plus d'1 h sans mesure (sensors.is_stale)
    # Spec 016 US5 : muette mais tolérée (pièce à l'arrêt, température
    # stable) ; jamais de chauffe, sans arrêt de sécurité.
    SILENT = "silent"


class Reason(StrEnum):
    BELOW_TARGET = "below_target"
    TARGET_REACHED = "target_reached"
    HYSTERESIS_HOLD = "hysteresis_hold"
    NO_SENSOR = "no_sensor"
    SENSOR_UNAVAILABLE = "sensor_unavailable"
    SENSOR_STALE = "sensor_stale"
    # Spec 016 : coupure avant la consigne, reprise retardée.
    ANTICIPATED_STOP = "anticipated_stop"
    MIN_OFF = "min_off"
    STORED_HEAT = "stored_heat"
    # Spec 017 : relance d'après la température projetée, démarrage évité
    # en fin de créneau.
    ANTICIPATED_START = "anticipated_start"
    SLOT_ENDING = "slot_ending"
    SENSOR_SILENT = "sensor_silent"


@dataclass(frozen=True)
class Decision:
    heating: bool
    reason: Reason


# État « précédent » au démarrage et après un arrêt de sécurité (FR-005).
OFF = Decision(False, Reason.HYSTERESIS_HOLD)


@dataclass(frozen=True)
class RoomInputs:
    now: datetime
    room_id: str
    target: float
    measured: float | None
    sensor: SensorHealth
    previous: Decision = OFF
    # Spec 016 (contracts/regulation-policy.md) : pic prévu si la pièce
    # coupait maintenant, début de la chauffe en cours, dernière coupure.
    predicted_peak: float | None = None
    heating_since: datetime | None = None
    off_since: datetime | None = None
    # Pic attendu de la seule chaleur encore stockée, pièce à l'arrêt.
    stored_peak: float | None = None
    # Spec 017 (contracts/regulation-policy.md) : température prévue à la
    # fin du retard au démarrage, consigne en vigueur à cet instant, pic de
    # la dernière coupure passé. `target` est la consigne de régulation.
    projected: float | None = None
    target_ahead: float | None = None
    peak_passed: bool = False


class RegulationPolicy(Protocol):
    def decide(self, inputs: RoomInputs) -> Decision:
        """Décision pour une mesure numérique fraîche (`sensor == OK`)."""
        ...


DEFAULT_MARGIN = 0.3


@dataclass(frozen=True)
class HysteresisPolicy:
    """Hystérésis simple (FR-004) : chauffe sous `consigne − marge`,
    arrêt dès la consigne atteinte, état conservé entre les deux."""

    margin: float = DEFAULT_MARGIN

    def decide(self, inputs: RoomInputs) -> Decision:
        assert inputs.measured is not None
        # Arrondi au dixième : 19.7 doit valoir exactement 20 − 0.3.
        measured = round(inputs.measured, 1)
        if measured >= round(inputs.target, 1):
            return Decision(False, Reason.TARGET_REACHED)
        if measured < round(inputs.target - self.margin, 1):
            return Decision(True, Reason.BELOW_TARGET)
        return Decision(inputs.previous.heating, Reason.HYSTERESIS_HOLD)


@dataclass(frozen=True)
class AnticipatedPolicy:
    """Pilotage anticipé (specs 016 et 017, contracts/regulation-policy.md).

    En chauffe :

    1. consigne atteinte → arrêt (garanti) ;
    2. depuis au moins `min_on` et pic prévu ≥ consigne + `peak_aim` →
       arrêt anticipé.

    À l'arrêt, quand l'hystérésis ou la projection demandent la marche :

    3. fin de créneau : la consigne à la fin du retard est plus basse et
       déjà tenue → pas de démarrage, la chaleur arriverait trop tard ;
    4. moins de `min_off` après la dernière coupure → attente ;
    5. relance anticipée : pic de la dernière coupure passé et température
       projetée à la fin du retard sous le seuil de reprise → marche, sans
       attendre que la sonde y soit ;
    6. démarrage classique alors que la chaleur encore stockée suffit à
       remonter au seuil de reprise → attente.

    Sinon, l'hystérésis. Jamais de chauffe quand la mesure a atteint la
    consigne de régulation ; sans les entrées de la spec 017 et avec
    `peak_aim = 0`, la décision est celle de la spec 016.
    """

    min_on: timedelta
    min_off: timedelta
    margin: float = DEFAULT_MARGIN
    # Spec 017 : pic visé au-dessus de la consigne (0 = règle de la spec 016).
    peak_aim: float = 0.0

    def decide(self, inputs: RoomInputs) -> Decision:
        classic = HysteresisPolicy(self.margin).decide(inputs)
        if classic.reason == Reason.TARGET_REACHED:
            return classic
        if inputs.previous.heating:
            if (
                classic.heating
                and inputs.predicted_peak is not None
                and round(inputs.predicted_peak, 1) >= round(inputs.target + self.peak_aim, 1)
                and inputs.heating_since is not None
                and inputs.now - inputs.heating_since >= self.min_on
            ):
                return Decision(False, Reason.ANTICIPATED_STOP)
            return classic

        assert inputs.measured is not None
        measured = round(inputs.measured, 1)
        # Une consigne plus haute à venir relève du préchauffage (régulateur).
        ahead = inputs.target
        if inputs.target_ahead is not None:
            ahead = min(inputs.target, inputs.target_ahead)
        restart = round(ahead - self.margin, 1)
        # Projection sous le seuil de reprise de la consigne à venir.
        early = (
            inputs.projected is not None
            and inputs.peak_passed
            and round(inputs.projected, 1) < restart
        )
        if not (classic.heating or early):
            return classic
        if round(ahead, 1) < round(inputs.target, 1) and measured >= restart and not early:
            return Decision(False, Reason.SLOT_ENDING)
        if inputs.off_since is not None and inputs.now - inputs.off_since < self.min_off:
            return Decision(False, Reason.MIN_OFF)
        if early and (not classic.heating or measured >= restart):
            return Decision(True, Reason.ANTICIPATED_START)
        if (
            inputs.stored_peak is not None
            and round(inputs.stored_peak, 1) >= round(inputs.target - self.margin, 1)
        ):
            return Decision(False, Reason.STORED_HEAT)
        return classic


_GUARDS: dict[SensorHealth, Reason] = {
    SensorHealth.NONE: Reason.NO_SENSOR,
    SensorHealth.MISSING: Reason.SENSOR_UNAVAILABLE,
    SensorHealth.UNAVAILABLE: Reason.SENSOR_UNAVAILABLE,
    SensorHealth.INVALID: Reason.SENSOR_UNAVAILABLE,
    SensorHealth.STALE: Reason.SENSOR_STALE,
    SensorHealth.SILENT: Reason.SENSOR_SILENT,
}


def decide(inputs: RoomInputs, policy: RegulationPolicy) -> Decision:
    """Garde-fous (principe I, FR-008) puis politique."""
    if inputs.sensor != SensorHealth.OK or inputs.measured is None:
        return Decision(False, _GUARDS.get(inputs.sensor, Reason.SENSOR_UNAVAILABLE))
    return policy.decide(inputs)
