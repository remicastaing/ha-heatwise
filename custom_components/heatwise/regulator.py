"""Contrôleur de la régulation automatique (spec 008).

Le `Regulator` relie Home Assistant à la décision pure de
`regulation.py` : il collecte les entrées de chaque pièce (consigne de
la programmation, mesure de la sonde), applique la décision à tous les
radiateurs de la pièce via `radiators.async_apply_regulation`, renvoie
l'ordre courant de chaque radiateur toutes les 20 min (spec 011 : pièces
régulées, suspendues, sans sonde et radiateurs sans pièce), suspend une
pièce 1 h après une action manuelle, exécute l'échéance des chauffes
manuelles sous son verrou, et expose l'état de chaque pièce au panneau.

Il ne connaît pas l'algorithme : changer de politique ne touche que
`regulation.py` (cf. contracts/regulation-policy.md). Une seule
instance, dans `hass.data[DOMAIN]["regulator"]`, créée par
`__init__.py` après l'arrêt de tous les radiateurs au démarrage.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from . import llm_format
from . import radiators as radiators_module
from . import regulation
from . import schedule as schedule_module
from . import schedules_store
from . import sensors as sensors_module
from . import thermal
from .const import (
    DOMAIN,
    LATENT_HISTORY,
    MIN_OFF,
    MIN_ON,
    PEAK_AIM,
    PREHEAT_MAX,
    PREHEAT_MIN_RISE,
    MISS_ABOVE,
    MISS_BELOW,
    MISSES_BEFORE_FALLBACK,
    REGULATION_MODE_ANTICIPATED,
    REGULATION_MODE_CLASSIC,
    REGULATION_MODE_OBSERVE,
    EVENT_REGULATION_UPDATED,
    EVENT_SCHEDULE_UPDATED,
    MANUAL_SUSPENSION,
    REGULATION_RESEND,
    REGULATION_TICK,
    STOP_REPEAT_DELAY,
    STOP_REPEAT_GIVE_UP,
    SILENT_MAX,
    SILENT_MIN_OBSERVED,
    SILENT_TREND_MAX,
    SILENT_TREND_WINDOW,
    SIGNAL_RADIATORS_CHANGED,
    TEMPORARY_TARGET_MAX,
    TEMPORARY_TARGET_MIN,
)
from .regulation import (
    AnticipatedPolicy,
    Decision,
    Reason,
    RegulationPolicy,
    RoomInputs,
    SensorHealth,
)
from .rfplayer_client import RFPlayerClient, RFPlayerUnreachable

_LOGGER = logging.getLogger(__name__)

# Statuts exposés au panneau (contracts/websocket-api.md).
STATUS_HEATING = "heating"
STATUS_IDLE = "idle"
STATUS_SAFETY_STOP = "safety_stop"
STATUS_SUSPENDED = "suspended"
STATUS_NOT_REGULATED = "not_regulated"

REASON_DONGLE_UNREACHABLE = "dongle_unreachable"
REASON_MANUAL = "manual"
REASON_RFPLAYER_NOT_CONFIGURED = "rfplayer_not_configured"

_SAFETY_REASONS = {Reason.SENSOR_UNAVAILABLE, Reason.SENSOR_STALE}



class RoomWithoutRadiatorError(Exception):
    """Chauffe 1 h demandée pour une pièce sans radiateur (spec 011)."""


class RoomNotRegulatedError(Exception):
    """Consigne temporaire refusée : la pièce n'a pas de sonde (spec 012)."""


class VacationModeActiveError(Exception):
    """Consigne temporaire refusée : le mode vacances est actif (spec 012)."""


class InvalidDurationError(ValueError):
    """Durée ou échéance de consigne temporaire hors bornes (spec 012)."""


def temporary_target_error(err: Exception) -> tuple[str, str] | None:
    """Code et message d'un refus de consigne temporaire, communs au
    panneau et aux outils LLM (contracts/websocket-api.md, llm-tools.md)."""
    if isinstance(err, RoomWithoutRadiatorError):
        return "room_without_radiator", "Cette pièce n'a aucun radiateur."
    if isinstance(err, radiators_module.RFPlayerNotConfiguredError):
        return "rfplayer_not_configured", "Aucun dongle RFPlayer n'est configuré."
    if isinstance(err, RoomNotRegulatedError):
        return (
            "room_not_regulated",
            "Cette pièce n'a pas de sonde : elle ne peut pas suivre une température.",
        )
    if isinstance(err, VacationModeActiveError):
        return (
            "vacation_mode_active",
            "Le mode vacances est actif : désactivez-le avant de poser une consigne temporaire.",
        )
    if isinstance(err, schedule_module.InvalidTemperatureError):
        return "invalid_temperature", str(err)
    if isinstance(err, InvalidDurationError):
        return "invalid_duration", str(err)
    return None


def parse_temporary_end(
    duration_minutes: int | None, until: str | None
) -> tuple[timedelta | None, datetime | None]:
    """Durée en minutes ou heure de fin « HH:MM » (prochaine occurrence
    locale), exactement une des deux ; commun au panneau et aux outils
    LLM. Lève `InvalidDurationError`."""
    if (duration_minutes is None) == (until is None):
        raise InvalidDurationError("Indiquer soit une durée, soit une heure de fin.")
    if duration_minutes is not None:
        return timedelta(minutes=duration_minutes), None
    try:
        minutes = llm_format.hhmm_to_minutes(until)
    except ValueError as err:
        raise InvalidDurationError(str(err)) from err
    return None, llm_format.next_occurrence(dt_util.now(), minutes)


TEMPORARY_TARGET_ERRORS = (
    RoomWithoutRadiatorError,
    radiators_module.RFPlayerNotConfiguredError,
    RoomNotRegulatedError,
    VacationModeActiveError,
    schedule_module.InvalidTemperatureError,
    InvalidDurationError,
)


# Provenance de la consigne effective (spec 012, data-model).
SOURCE_SCHEDULE = "schedule"
SOURCE_DEFAULT = "default"
SOURCE_VACATION = "vacation"
SOURCE_TEMPORARY = "temporary"


@dataclass
class TemporaryTarget:
    """Dérogation au planning d'une pièce, en mémoire uniquement
    (spec 012, research R10)."""

    temperature: float
    until: datetime
    origin: str
    set_at: datetime

    def as_dict(self) -> dict[str, Any]:
        return {
            "temperature": self.temperature,
            "until": self.until.isoformat(),
            "origin": self.origin,
        }


@dataclass(frozen=True)
class EffectiveTarget:
    """Consigne visée par la régulation et affichée (research R11)."""

    temperature: float
    source: str
    until: datetime | None = None


def schedule_target(
    room_schedule: dict[str, Any], settings: dict[str, Any], now: datetime
) -> EffectiveTarget:
    """Consigne issue de la programmation seule, avec sa provenance."""
    temperature = schedule_module.current_target(room_schedule, settings, now)
    program, _ = schedule_module.active_program(room_schedule, settings["vacation_mode"], now)
    if program == "vacation":
        return EffectiveTarget(temperature, SOURCE_VACATION)
    minute = now.hour * 60 + now.minute
    day = schedule_module.get_week(room_schedule, program)[now.weekday()]
    in_slot = any(slot["start"] <= minute < slot["end"] for slot in day)
    return EffectiveTarget(temperature, SOURCE_SCHEDULE if in_slot else SOURCE_DEFAULT)


def effective_target(
    hass: HomeAssistant,
    room_id: str,
    room_schedule: dict[str, Any],
    settings: dict[str, Any],
    now: datetime,
) -> EffectiveTarget:
    """Consigne effective d'une pièce, régulateur présent ou non ; seul
    point de calcul pour la régulation, les pièces et l'historique."""
    regulator = get_regulator(hass)
    if regulator is None:
        return schedule_target(room_schedule, settings, now)
    return regulator.effective_target(room_id, room_schedule, settings, now)


DEFAULT_STATUS: dict[str, Any] = {
    "status": STATUS_IDLE,
    "reason": Reason.HYSTERESIS_HOLD.value,
    "suspended_until": None,
    # Spec 012 : provenance de la consigne et consigne temporaire.
    "target_source": None,
    "temporary_target": None,
}


@dataclass
class PendingPeak:
    """Coupure dont on attend le pic, pour juger la prévision (research R6) :
    `anticipated` compte les ratés, `check` (coupure classique d'une pièce
    en repli ou en observation) mesure l'erreur de la prévision."""

    cutoff: datetime
    target: float
    predicted: float
    kind: str
    peak: float | None = None
    peak_at: datetime | None = None


@dataclass(frozen=True)
class Preheat:
    """Préchauffage avant une hausse de consigne (spec 017, research R8) ;
    `shadow` : calculé sans être appliqué (mode observation)."""

    target: float
    at: datetime
    lead: timedelta
    shadow: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "at": self.at.isoformat(),
            "lead_min": round(self.lead.total_seconds() / 60),
            "shadow": self.shadow,
        }


@dataclass(frozen=True)
class Ahead:
    """Entrées de la spec 017 calculées pour une décision."""

    projected: float | None = None
    target_ahead: float | None = None
    peak_passed: bool = False
    preheat: Preheat | None = None


PEAK_DECLINE = 0.2
PEAK_PLATEAU = timedelta(minutes=30)
PEAK_WAIT = timedelta(minutes=180)
CHECK_TOLERANCE = 0.5


@dataclass
class RoomRegulation:
    """État en mémoire de la régulation d'une pièce (data-model.md)."""

    decision: Decision = regulation.OFF
    status: str | None = None
    reason: str | None = None
    suspended_until: datetime | None = None
    last_sent: dict[str, datetime] = field(default_factory=dict)
    temporary_target: TemporaryTarget | None = None
    target_source: str | None = None
    # Spec 016 (data-model.md) : mode, charge de la stéatite, prévisions.
    requested_mode: str = REGULATION_MODE_CLASSIC
    effective_mode: str = REGULATION_MODE_CLASSIC
    fallback_reason: str | None = None
    predicted_peak: float | None = None
    stored_peak: float | None = None
    charge: float | None = None
    last_heating: bool | None = None
    heating_since: datetime | None = None
    off_since: datetime | None = None
    transitions: list[tuple[int, bool]] = field(default_factory=list)
    shadow_recorded: bool = False
    misses: int = 0
    pending_peak: PendingPeak | None = None
    recorded_mode: tuple[str, str, str | None] | None = None
    # Spec 016 US5 : mesures fraîches récentes, valeur tenue d'une sonde
    # silencieuse.
    readings: list[tuple[datetime, float]] = field(default_factory=list)
    silent_value: float | None = None
    # Spec 017 (research R11) : échéance de la répétition de l'ordre d'arrêt.
    stop_repeat_at: datetime | None = None
    # Spec 017 (data-model.md) : le modèle d'arrêt est utilisable, maximum
    # mesuré depuis la coupure, température projetée, consigne qui pilote
    # le radiateur, préchauffage en cours et hausse pour laquelle il a
    # commencé, décisions fictives déjà notées.
    anticipation_ready: bool = False
    off_peak: float | None = None
    off_peak_at: datetime | None = None
    projected: float | None = None
    regulation_target: float | None = None
    preheat: Preheat | None = None
    preheat_for: tuple[datetime, float] | None = None
    preheat_recorded: datetime | None = None
    shadow_start_recorded: bool = False

    def mode_dict(self) -> dict[str, Any]:
        return {
            "requested": self.requested_mode,
            "effective": self.effective_mode,
            "fallback_reason": self.fallback_reason,
            "predicted_peak": (
                None if self.predicted_peak is None else round(self.predicted_peak, 1)
            ),
            "stored_peak": None if self.stored_peak is None else round(self.stored_peak, 1),
            # Spec 017 : consigne de régulation quand elle diffère de la
            # consigne planifiée, préchauffage, température projetée.
            "regulation_target": self.regulation_target,
            "preheat": None if self.preheat is None else self.preheat.as_dict(),
            "projected": None if self.projected is None else round(self.projected, 1),
        }

    def as_dict(self) -> dict[str, Any]:
        temporary = self.temporary_target.as_dict() if self.temporary_target else None
        if self.status is None:
            return {**DEFAULT_STATUS, "temporary_target": temporary}
        return {
            "status": self.status,
            "reason": self.reason,
            "suspended_until": (
                self.suspended_until.isoformat() if self.suspended_until else None
            ),
            "target_source": self.target_source,
            "temporary_target": temporary,
        }


def get_regulator(hass: HomeAssistant) -> Regulator | None:
    return hass.data.get(DOMAIN, {}).get("regulator")


def sensor_reading(
    hass: HomeAssistant, entity_id: str | None, now: datetime
) -> tuple[SensorHealth, float | None]:
    """Classe la sonde d'une pièce (data-model.md, `SensorHealth`).
    Partagée avec l'historique (spec 010, research R2)."""
    if entity_id is None:
        return SensorHealth.NONE, None
    state = hass.states.get(entity_id)
    if state is None:
        return SensorHealth.MISSING, None
    if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return SensorHealth.UNAVAILABLE, None
    try:
        measured = float(state.state)
    except ValueError:
        return SensorHealth.INVALID, None
    if sensors_module.is_stale(hass, state, now):
        return SensorHealth.STALE, None
    return SensorHealth.OK, measured


class Regulator:
    def __init__(
        self,
        hass: HomeAssistant,
        client: RFPlayerClient | None,
        policy: RegulationPolicy | None = None,
    ) -> None:
        self.hass = hass
        self.client = client
        self.policy: RegulationPolicy = policy or regulation.HysteresisPolicy()
        self._rooms: dict[str, RoomRegulation] = {}
        self._lock = asyncio.Lock()
        self._unsubs: list[Any] = []
        self._sensor_unsub: Any = None
        self._entity_rooms: dict[str, str] = {}
        # Spec 011 (FR-002) : dernier arrêt transmis aux radiateurs sans pièce.
        self._roomless_last_sent: dict[str, datetime] = {}
        # Spec 016 : les chauffes antérieures viennent de l'historique
        # (`thermal_learner.seed_transitions`), les suivantes d'ici.
        self.started_at = dt_util.utcnow()
        self._modes: dict[str, str] = {}

    # --- Cycle de vie ---

    async def async_start(self) -> None:
        """Branche les déclencheurs (FR-007, research R4) puis évalue
        toutes les pièces une première fois."""
        hass = self.hass
        self._unsubs.append(
            async_track_time_interval(hass, self._async_tick, REGULATION_TICK)
        )
        self._unsubs.append(hass.bus.async_listen(EVENT_SCHEDULE_UPDATED, self._on_change))
        self._unsubs.append(hass.bus.async_listen("area_registry_updated", self._on_change))
        self._unsubs.append(
            async_dispatcher_connect(hass, SIGNAL_RADIATORS_CHANGED, self._on_change)
        )
        await self._async_resubscribe_sensors()
        await self.async_evaluate()

    async def async_stop(self) -> None:
        # Spec 012 : les consignes temporaires ne survivent pas à l'arrêt.
        for state in self._rooms.values():
            state.temporary_target = None
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._sensor_unsub is not None:
            self._sensor_unsub()
            self._sensor_unsub = None

    async def _async_resubscribe_sensors(self) -> None:
        """Suit les sondes des pièces équipées d'un radiateur ; la table
        est reconstruite à chaque changement de zone ou de radiateur."""
        if self._sensor_unsub is not None:
            self._sensor_unsub()
            self._sensor_unsub = None
        area_registry = ar.async_get(self.hass)
        room_ids = {r["room_id"] for r in await radiators_module.async_list_radiators(self.hass)}
        room_ids.discard(None)  # radiateurs sans pièce (spec 009)
        self._entity_rooms = {}
        for room_id in room_ids:
            area = area_registry.async_get_area(room_id)
            if area is not None and area.temperature_entity_id is not None:
                self._entity_rooms[area.temperature_entity_id] = room_id
        if self._entity_rooms:
            self._sensor_unsub = async_track_state_change_event(
                self.hass, list(self._entity_rooms), self._on_sensor_change
            )

    # --- Déclencheurs ---

    async def _async_tick(self, _now: datetime) -> None:
        await self.async_evaluate()

    @callback
    def _on_change(self, _event: Event | None = None) -> None:
        async def _run() -> None:
            await self._async_resubscribe_sensors()
            await self.async_evaluate()

        self.hass.async_create_task(_run())

    @callback
    def _on_sensor_change(self, event: Event) -> None:
        room_id = self._entity_rooms.get(event.data["entity_id"])
        if room_id is not None:
            self.hass.async_create_task(self.async_evaluate([room_id]))

    # --- Pilotage manuel (FR-015, research R6) ---

    async def async_manual_heating(
        self, radiator_id: str, *, heating: bool
    ) -> dict[str, Any]:
        """Ordre manuel puis suspension de la pièce, sous le même verrou
        que l'évaluation : aucun tick ne s'intercale entre les deux."""
        async with self._lock:
            radiator = await radiators_module.async_set_heating(
                self.hass,
                self.client,
                radiator_id,
                heating=heating,
                on_expire=self.async_manual_expired,
            )
            state = self._suspend(radiator["room_id"])
            # Spec 011 (R2) : premier renvoi une période après l'ordre manuel.
            state.last_sent[radiator_id] = dt_util.now()
        self._fire([radiator["room_id"]])
        return radiator

    async def async_room_manual_heating(self, room_id: str) -> list[str]:
        """« Chauffer 1 h » (spec 011 FR-005 à FR-007, research R4) : ordre
        manuel de chauffe à chaque radiateur de la pièce (minuterie d'1 h
        relancée à chaque appui) puis suspension de la pièce. Renvoie les
        radiateurs que le dongle n'a pas pu atteindre ; lève
        `RFPlayerUnreachable` si aucun ne l'a été."""
        async with self._lock:
            room_radiators = await self._room_radiators_or_raise(room_id)
            state = self._rooms.setdefault(room_id, RoomRegulation())
            now = dt_util.now()
            failed: list[str] = []
            for radiator in room_radiators:
                radiator_id = radiator["radiator_id"]
                try:
                    await radiators_module.async_set_heating(
                        self.hass,
                        self.client,
                        radiator_id,
                        heating=True,
                        on_expire=self.async_manual_expired,
                    )
                except RFPlayerUnreachable:
                    failed.append(radiator_id)
                    _LOGGER.warning(
                        "Dongle injoignable : chauffe manuelle non transmise au "
                        "radiateur %s",
                        radiator_id,
                    )
                else:
                    state.last_sent[radiator_id] = now
            if len(failed) == len(room_radiators):
                raise RFPlayerUnreachable("aucun radiateur atteint")
            self._suspend(room_id)
        self._fire([room_id])
        return failed

    async def async_end_room_manual_heating(self, room_id: str) -> list[str]:
        """« Arrêter la chauffe » (spec 011 FR-008, research R4) : arrêt
        explicite des radiateurs en chauffe, fin de la suspension, puis
        réévaluation immédiate de la pièce avec envoi forcé."""
        async with self._lock:
            room_radiators = await self._room_radiators_or_raise(room_id)
            failed: list[str] = []
            heating = [r for r in room_radiators if r["heating"]]
            for radiator in room_radiators:
                radiator_id = radiator["radiator_id"]
                if not radiator["heating"]:
                    radiators_module.cancel_auto_off(self.hass, radiator_id)
                    continue
                try:
                    await radiators_module.async_set_heating(
                        self.hass, self.client, radiator_id, heating=False
                    )
                except RFPlayerUnreachable:
                    failed.append(radiator_id)
            if heating and len(failed) == len(heating):
                raise RFPlayerUnreachable("aucun radiateur atteint")
            state = self._rooms.setdefault(room_id, RoomRegulation())
            state.suspended_until = None
            state.decision = regulation.OFF
            state.last_sent.clear()  # envoi forcé à la réévaluation
            await self._async_evaluate_locked([room_id])
        self._fire([room_id])
        return failed

    # --- Consigne temporaire (spec 012, research R10-R12) ---

    def effective_target(
        self,
        room_id: str,
        room_schedule: dict[str, Any],
        settings: dict[str, Any],
        now: datetime,
    ) -> EffectiveTarget:
        """Consigne temporaire si elle est active, non expirée et que le
        mode vacances est inactif ; sinon la programmation."""
        state = self._rooms.get(room_id)
        temporary = state.temporary_target if state is not None else None
        if (
            temporary is not None
            and not settings["vacation_mode"]
            and now < temporary.until
        ):
            return EffectiveTarget(temporary.temperature, SOURCE_TEMPORARY, temporary.until)
        return schedule_target(room_schedule, settings, now)

    async def async_set_temporary_target(
        self,
        room_id: str,
        temperature: float,
        *,
        duration: timedelta | None = None,
        until: datetime | None = None,
        origin: str,
    ) -> tuple[TemporaryTarget, bool]:
        """Pose (ou remplace) la consigne temporaire d'une pièce régulée,
        pour `duration` ou jusqu'à `until` (exactement un des deux), puis
        réévalue la pièce. Renvoie la dérogation et si elle en remplaçait
        une. Lève `RoomWithoutRadiatorError`,
        `radiators.RFPlayerNotConfiguredError`, `RoomNotRegulatedError`,
        `VacationModeActiveError`, `schedule.InvalidTemperatureError` ou
        `InvalidDurationError` sans rien modifier (data-model)."""
        now = dt_util.now()
        if (duration is None) == (until is None):
            raise InvalidDurationError("Indiquer soit une durée, soit une heure de fin.")
        end = now + duration if duration is not None else until
        assert end is not None
        if not TEMPORARY_TARGET_MIN <= end - now <= TEMPORARY_TARGET_MAX:
            raise InvalidDurationError(
                "La consigne temporaire doit durer entre 30 min et 24 h."
            )
        async with self._lock:
            await self._room_radiators_or_raise(room_id)
            area = ar.async_get(self.hass).async_get_area(room_id)
            if area is None or area.temperature_entity_id is None:
                raise RoomNotRegulatedError(room_id)
            settings = await schedules_store.async_get_settings(self.hass)
            if settings["vacation_mode"]:
                raise VacationModeActiveError(room_id)
            schedule_module.validate_temperature(temperature)
            state = self._rooms.setdefault(room_id, RoomRegulation())
            replaced = state.temporary_target is not None
            state.temporary_target = TemporaryTarget(
                temperature=temperature,
                until=dt_util.as_utc(end),
                origin=origin,
                set_at=dt_util.utcnow(),
            )
            target = state.temporary_target
            await self._async_evaluate_locked([room_id])
        self._fire([room_id])
        return target, replaced

    def temporary_target_rooms(self) -> list[str]:
        """Pièces ayant une consigne temporaire en cours."""
        return [
            room_id for room_id, state in self._rooms.items() if state.temporary_target
        ]

    async def async_clear_temporary_target(self, room_id: str) -> bool:
        """Annule la consigne temporaire d'une pièce ; `False` s'il n'y
        en avait pas (aucune erreur)."""
        async with self._lock:
            state = self._rooms.get(room_id)
            if state is None or state.temporary_target is None:
                return False
            state.temporary_target = None
            await self._async_evaluate_locked([room_id])
        self._fire([room_id])
        return True

    async def _room_radiators_or_raise(self, room_id: str) -> list[dict[str, Any]]:
        room_radiators = await radiators_module.async_list_radiators(self.hass, room_id)
        if not room_radiators:
            raise RoomWithoutRadiatorError(room_id)
        if self.client is None:
            raise radiators_module.RFPlayerNotConfiguredError()
        return room_radiators

    async def async_manual_expired(self, radiator_id: str, token: object) -> None:
        """Échéance d'1 h d'une chauffe manuelle (spec 003 FR-020),
        exécutée sous le verrou pour ne jamais croiser un renvoi (spec 011,
        research R3). Sans effet si la minuterie a été relancée ou
        annulée pendant que l'échéance attendait le verrou (analyse U1)."""
        async with self._lock:
            if not radiators_module.pop_auto_off_if(self.hass, radiator_id, token):
                return
            try:
                radiator = await radiators_module.async_get_radiator(
                    self.hass, radiator_id
                )
            except radiators_module.RadiatorNotFoundError:
                return
            room_id = radiator["room_id"]
            last_sent = (
                self._rooms.setdefault(room_id, RoomRegulation()).last_sent
                if room_id is not None
                else self._roomless_last_sent
            )
            try:
                await radiators_module.async_apply_regulation(
                    self.hass, self.client, radiator_id, heating=False, nature="manual"
                )
            except (RFPlayerUnreachable, radiators_module.RFPlayerNotConfiguredError):
                _LOGGER.warning(
                    "Dongle injoignable : impossible d'envoyer l'ordre d'arrêt "
                    "automatique au radiateur %s ; nouvel essai au prochain renvoi",
                    radiator_id,
                )
                # L'arrêt est dû : l'état passe à « arrêt » et le renvoi le
                # retentera (FR-002), plutôt que de laisser « en chauffe ».
                await radiators_module.async_mark_stopped(self.hass, radiator_id)
                last_sent.pop(radiator_id, None)
            else:
                last_sent[radiator_id] = dt_util.now()
        if room_id is not None:
            self._fire([room_id])

    async def async_suspend_room(self, room_id: str) -> None:
        async with self._lock:
            self._suspend(room_id)
        self._fire([room_id])

    def _suspend(self, room_id: str) -> RoomRegulation:
        state = self._rooms.setdefault(room_id, RoomRegulation())
        state.suspended_until = dt_util.utcnow() + MANUAL_SUSPENSION
        self._set_suspended_status(state, ar.async_get(self.hass).async_get_area(room_id))
        return state

    @staticmethod
    def _set_suspended_status(state: RoomRegulation, area: ar.AreaEntry | None) -> None:
        """Une pièce sans sonde n'est pas régulée : la suspension y est
        mémorisée (au cas où une sonde serait associée entre-temps) mais
        l'affichage reste « non régulée »."""
        if area is not None and area.temperature_entity_id is None:
            state.status, state.reason = STATUS_NOT_REGULATED, Reason.NO_SENSOR.value
        else:
            state.status, state.reason = STATUS_SUSPENDED, REASON_MANUAL

    # --- Évaluation ---

    def room_mode(self, room_id: str) -> dict[str, Any]:
        """Mode demandé et effectif, raison du repli, pic prévu (spec 016)."""
        state = self._rooms.get(room_id)
        if state is None:
            requested = self._modes.get(room_id, REGULATION_MODE_CLASSIC)
            return RoomRegulation(requested_mode=requested).mode_dict()
        return state.mode_dict()

    def room_status(self, room_id: str) -> dict[str, Any]:
        state = self._rooms.get(room_id)
        return state.as_dict() if state is not None else dict(DEFAULT_STATUS)

    async def async_evaluate(self, room_ids: list[str] | None = None) -> None:
        """Réévalue les pièces données (toutes par défaut) et émet
        `heatwise_regulation_updated` pour celles dont l'état a changé."""
        async with self._lock:
            changed = await self._async_evaluate_locked(room_ids)
        if changed:
            self._fire(changed)

    async def _async_evaluate_locked(self, only: list[str] | None) -> list[str]:
        hass = self.hass
        now = dt_util.now()
        area_registry = ar.async_get(hass)
        all_radiators = await radiators_module.async_list_radiators(hass)
        all_schedules = await schedules_store.async_get_all(hass)
        self._modes = await schedules_store.async_get_regulation_modes(hass)

        removed = await self._async_reconcile_locked(
            area_registry, all_radiators, all_schedules
        )
        if removed:
            all_radiators = await radiators_module.async_list_radiators(hass)

        by_room: dict[str, list[dict[str, Any]]] = {}
        roomless: list[dict[str, Any]] = []
        for radiator in all_radiators:
            if radiator["room_id"] is None:
                roomless.append(radiator)
            else:
                by_room.setdefault(radiator["room_id"], []).append(radiator)
        await self._async_stop_roomless(roomless, now)

        # Pièces sans radiateur : plus rien à réguler.
        for room_id in list(self._rooms):
            if room_id not in by_room:
                del self._rooms[room_id]

        changed: list[str] = list(removed)
        for room_id, room_radiators in by_room.items():
            if only is not None and room_id not in only:
                continue
            area = area_registry.async_get_area(room_id)
            if area is None:  # zone supprimée depuis la réconciliation
                continue
            if await self._async_evaluate_room(
                room_id, area, room_radiators, all_schedules, now
            ):
                changed.append(room_id)
        return changed

    async def _async_reconcile_locked(
        self,
        area_registry: ar.AreaRegistry,
        all_radiators: list[dict[str, Any]],
        all_schedules: dict[str, Any],
    ) -> list[str]:
        """Oublie les pièces dont la zone n'existe plus (spec 009, research
        R3) : leurs radiateurs deviennent « sans pièce », leur
        programmation et leur état de régulation sont retirés.

        Le statut est écrit, pas déduit de l'absence de la zone : Home
        Assistant redonne le même identifiant à une zone recréée sous le
        même nom, qui doit partir vierge (research R2). Exécutée à chaque
        évaluation, donc aussi au démarrage pour les zones supprimées
        pendant l'arrêt (FR-014). `all_schedules` est mis à jour en place.
        """
        existing = {area.id for area in area_registry.async_list_areas()}
        known = {r["room_id"] for r in all_radiators if r["room_id"] is not None}
        known |= set(all_schedules["rooms"])
        known |= set(self._rooms)
        known |= set(self._modes)
        missing = sorted(known - existing)
        if not missing:
            return []
        await radiators_module.async_detach_radiators(self.hass, missing)
        await schedules_store.async_remove_rooms(self.hass, missing)
        for room_id in missing:
            all_schedules["rooms"].pop(room_id, None)
            self._rooms.pop(room_id, None)
        return missing

    async def _async_stop_roomless(
        self, roomless: list[dict[str, Any]], now: datetime
    ) -> None:
        """Radiateurs sans pièce : arrêt immédiat s'ils chauffent (principe
        I, spec 009 FR-012, FR-015), puis renvoi de l'arrêt toutes les
        `REGULATION_RESEND` (spec 011 FR-002). En cas d'échec, l'état reste inchangé et
        l'arrêt est retenté à l'évaluation suivante (tick de 60 s) ; la
        minuterie de chauffe manuelle éventuelle n'est annulée qu'après un
        arrêt transmis."""
        roomless_ids = {r["radiator_id"] for r in roomless}
        for radiator_id in list(self._roomless_last_sent):
            if radiator_id not in roomless_ids:
                del self._roomless_last_sent[radiator_id]
        if self.client is None:
            return
        for radiator in roomless:
            radiator_id = radiator["radiator_id"]
            last = self._roomless_last_sent.get(radiator_id)
            if not (
                radiator["heating"] or last is None or now - last >= REGULATION_RESEND
            ):
                continue
            try:
                await radiators_module.async_apply_regulation(
                    self.hass, self.client, radiator_id, heating=False, nature="manual"
                )
            except RFPlayerUnreachable:
                _LOGGER.warning(
                    "Dongle injoignable : impossible d'arrêter le radiateur "
                    "sans pièce %s ; nouvel essai à la prochaine évaluation",
                    radiator_id,
                )
            else:
                self._roomless_last_sent[radiator_id] = now
                radiators_module.cancel_auto_off(self.hass, radiator_id)

    async def _async_evaluate_room(
        self,
        room_id: str,
        area: ar.AreaEntry,
        room_radiators: list[dict[str, Any]],
        all_schedules: dict[str, Any],
        now: datetime,
    ) -> bool:
        state = self._rooms.setdefault(room_id, RoomRegulation())
        before = self._snapshot(state, room_radiators)
        settings = all_schedules["settings"]
        room_schedule = all_schedules["rooms"].get(
            room_id, schedule_module.empty_room_schedule()
        )

        # Spec 012 (FR-013a) : une consigne temporaire expirée, rendue
        # caduque par le mode vacances ou par le retrait de la sonde est
        # annulée ; la pièce revient à sa programmation.
        temporary = state.temporary_target
        if temporary is not None and (
            now >= temporary.until
            or settings["vacation_mode"]
            or area.temperature_entity_id is None
        ):
            state.temporary_target = None
        target = self.effective_target(room_id, room_schedule, settings, now)
        state.target_source = target.source

        if state.suspended_until is not None:
            if now < state.suspended_until:
                self._set_suspended_status(state, area)
                if self.client is not None:
                    await self._async_resend_manual(state, area, room_radiators, now)
                    room_radiators = await radiators_module.async_list_radiators(
                        self.hass, room_id
                    )
                return self._snapshot(state, room_radiators) != before
            # Fin de suspension : la régulation reprend la main (R6) et
            # annule les minuteries manuelles résiduelles — seulement si la
            # pièce a une sonde ; sinon la chauffe manuelle doit garder son
            # arrêt automatique d'1 h (spec 003 FR-020, principe I).
            if area.temperature_entity_id is not None:
                await radiators_module.async_cancel_room_auto_off(self.hass, room_id)
            state.suspended_until = None
            state.decision = Decision(
                any(r["heating"] for r in room_radiators), Reason.HYSTERESIS_HOLD
            )

        if self.client is None:
            state.decision = regulation.OFF
            state.status = STATUS_NOT_REGULATED
            state.reason = REASON_RFPLAYER_NOT_CONFIGURED
            return self._snapshot(state, room_radiators) != before

        health, measured = sensor_reading(self.hass, area.temperature_entity_id, now)
        self._track_heating(state, room_radiators, now)
        health, measured = self._silent_check(
            state, area.temperature_entity_id, health, measured, settings, now
        )
        self._track_off_peak(state, health, measured, now)
        inputs = RoomInputs(
            now=now,
            room_id=room_id,
            target=target.temperature,
            measured=measured,
            sensor=health,
            previous=state.decision,
        )
        policy = self._anticipation(room_id, state, inputs, health, now)
        ahead = self._ahead(
            room_id, state, room_schedule, settings, target.temperature, health, measured, now
        )
        applied = state.effective_mode == REGULATION_MODE_ANTICIPATED
        # Consigne de régulation : celle du créneau à venir pendant un
        # préchauffage appliqué ; la consigne planifiée ne change pas (FR-014).
        regulation_target = target.temperature
        target_ahead = ahead.target_ahead if applied else None
        if applied and ahead.preheat is not None:
            regulation_target = ahead.preheat.target
            # La consigne planifiée à la fin du retard est encore celle
            # d'avant le créneau : elle ne doit pas retenir le préchauffage.
            target_ahead = None
        state.regulation_target = (
            regulation_target if regulation_target != target.temperature else None
        )
        state.preheat = ahead.preheat
        state.projected = ahead.projected
        timed = state.predicted_peak is not None or applied
        inputs = RoomInputs(
            now=now,
            room_id=room_id,
            target=regulation_target,
            measured=measured,
            sensor=health,
            previous=state.decision,
            predicted_peak=state.predicted_peak,
            heating_since=state.heating_since if timed else None,
            off_since=state.off_since if timed else None,
            stored_peak=state.stored_peak if timed else None,
            projected=ahead.projected if applied else None,
            target_ahead=target_ahead,
            peak_passed=ahead.peak_passed,
        )
        decision = regulation.decide(inputs, policy)
        self._after_decision(room_id, state, inputs, decision, now)
        self._record_ahead(room_id, state, inputs, ahead, decision, now)

        if decision.reason == Reason.NO_SENSOR:
            # Pièce non régulée (FR-002 de la spec 008) : jamais de chauffe
            # hors suspension manuelle. Spec 011 (FR-002) : l'arrêt est
            # renvoyé à chaque période ; il est forcé quand la sonde vient
            # d'être retirée d'une pièce régulée.
            await self._async_send(
                state,
                room_radiators,
                False,
                now,
                force=state.status not in (None, STATUS_NOT_REGULATED),
            )
            for radiator in await radiators_module.async_list_radiators(
                self.hass, room_id
            ):
                if not radiator["heating"]:
                    radiators_module.cancel_auto_off(
                        self.hass, radiator["radiator_id"]
                    )
            state.decision = regulation.OFF
            state.status = STATUS_NOT_REGULATED
            state.reason = Reason.NO_SENSOR.value
            room_radiators = await radiators_module.async_list_radiators(
                self.hass, room_id
            )
            return self._snapshot(state, room_radiators) != before

        safety = decision.reason in _SAFETY_REASONS
        # Après un arrêt de sécurité, l'hystérésis repart de « arrêt » (FR-005).
        state.decision = regulation.OFF if safety else decision
        unreachable = await self._async_send(
            state, room_radiators, decision.heating, now
        )

        if safety:
            state.status, state.reason = STATUS_SAFETY_STOP, decision.reason.value
        elif unreachable:
            state.status, state.reason = STATUS_SAFETY_STOP, REASON_DONGLE_UNREACHABLE
        else:
            state.status = STATUS_HEATING if decision.heating else STATUS_IDLE
            state.reason = decision.reason.value

        room_radiators = await radiators_module.async_list_radiators(self.hass, room_id)
        self._track_heating(state, room_radiators, now)
        self._record_mode(room_id, state, now)
        return self._snapshot(state, room_radiators) != before

    # --- Sonde silencieuse (spec 016 US5, research R11) ---

    def silent_temperature(self, room_id: str) -> float | None:
        """Valeur tenue d'une sonde silencieuse (pour l'historique)."""
        state = self._rooms.get(room_id)
        return state.silent_value if state is not None else None

    def _silent_check(
        self,
        state: RoomRegulation,
        entity_id: str | None,
        health: SensorHealth,
        measured: float | None,
        settings: dict[str, Any],
        now: datetime,
    ) -> tuple[SensorHealth, float | None]:
        """Garde les mesures fraîches ; tient pour silencieuse une sonde
        muette d'une pièce à l'arrêt dont la température était stable."""
        state.silent_value = None
        if health == SensorHealth.OK and measured is not None:
            state.readings.append((now, measured))
            horizon = now - 2 * SILENT_TREND_WINDOW
            while state.readings and state.readings[0][0] < horizon:
                state.readings.pop(0)
            return health, measured
        if (
            health != SensorHealth.STALE
            or not settings.get("tolerate_silent_sensors", True)
            or state.last_heating
            or entity_id is None
        ):
            return health, measured
        sensor_state = self.hass.states.get(entity_id)
        if sensor_state is None:
            return health, measured
        last = sensors_module.last_heard(self.hass, sensor_state)
        if now - last > SILENT_MAX:
            return health, measured
        try:
            value = float(sensor_state.state)
        except ValueError:
            return health, measured
        window = [v for t, v in state.readings if last - SILENT_TREND_WINDOW <= t <= last + REGULATION_TICK]
        observed = [t for t, _ in state.readings if t <= last + REGULATION_TICK]
        if not window or not observed or last - observed[0] < SILENT_MIN_OBSERVED:
            return health, measured
        values = [*window, value]
        if max(values) - min(values) > SILENT_TREND_MAX + 1e-9:
            return health, measured
        state.silent_value = value
        return SensorHealth.SILENT, value

    # --- Arrêt anticipé (spec 016, contracts/regulation-policy.md) ---

    def _track_heating(
        self, state: RoomRegulation, room_radiators: list[dict[str, Any]], now: datetime
    ) -> None:
        """Mémorise les changements réels de chauffe de la pièce (charge de
        la stéatite, durées minimales) ; garde 8 h de transitions."""
        heating = any(r["heating"] for r in room_radiators)
        if state.last_heating is None:
            # Point de départ : il clôt la dernière chauffe de l'historique
            # (tous les radiateurs sont arrêtés au démarrage, FR-021).
            state.last_heating = heating
            state.transitions.append((int(now.timestamp()), heating))
            if heating:
                state.heating_since = now
            return
        if heating == state.last_heating:
            return
        state.last_heating = heating
        ts = int(now.timestamp())
        state.transitions.append((ts, heating))
        horizon = ts - int(LATENT_HISTORY.total_seconds())
        while len(state.transitions) > 1 and state.transitions[1][0] < horizon:
            state.transitions.pop(0)
        if heating:
            state.heating_since = now
            state.shadow_recorded = False
            state.shadow_start_recorded = False
            if state.pending_peak is not None and state.pending_peak.peak is None:
                state.pending_peak = None  # reprise avant le pic : non jugé
        else:
            state.off_since = now
        state.off_peak = state.off_peak_at = None

    # --- Pilotage anticipé (spec 017) ---

    def _track_off_peak(
        self,
        state: RoomRegulation,
        health: SensorHealth,
        measured: float | None,
        now: datetime,
    ) -> None:
        """Maximum mesuré depuis la dernière coupure (research R6)."""
        if state.last_heating:
            state.off_peak = state.off_peak_at = None
            return
        if health != SensorHealth.OK or measured is None:
            return
        if state.off_peak is None or measured > state.off_peak:
            state.off_peak, state.off_peak_at = measured, now

    def _peak_passed(
        self, state: RoomRegulation, measured: float, delay: timedelta, now: datetime
    ) -> bool:
        """Vrai quand la chaleur de la dernière chauffe est arrivée : la
        température a baissé de `PEAK_DECLINE` sous son maximum, ou ce
        maximum date de `PEAK_PLATEAU`. Jamais avant un retard complet
        après la coupure : jusque-là, la baisse de la sonde ne dit rien de
        la chaleur encore en route."""
        since = state.off_since or self.started_at
        if now - since >= PEAK_WAIT:
            return True
        if now - since < delay or state.off_peak is None or state.off_peak_at is None:
            return False
        return (
            measured <= state.off_peak - PEAK_DECLINE
            or now - state.off_peak_at >= PEAK_PLATEAU
        )

    def planned_rise(
        self,
        room_id: str,
        room_schedule: dict[str, Any],
        settings: dict[str, Any],
        now: datetime,
    ) -> tuple[datetime, float] | None:
        """Prochaine hausse prévue de la consigne planifiée dans
        `PREHEAT_MAX` (research R8) : début de créneau, ou retour au
        programme à l'échéance d'une consigne temporaire. Une consigne
        temporaire active au-delà de l'horizon masque les créneaux."""
        state = self._rooms.get(room_id)
        temporary = state.temporary_target if state is not None else None
        if temporary is not None and not settings["vacation_mode"] and now < temporary.until:
            if temporary.until - now > PREHEAT_MAX:
                return None
            until = dt_util.as_local(temporary.until)  # heure murale du programme
            after = schedule_target(room_schedule, settings, until).temperature
            return (until, after) if after > temporary.temperature else None
        return schedule_module.next_rise(room_schedule, settings, now, PREHEAT_MAX)

    def _ahead(
        self,
        room_id: str,
        state: RoomRegulation,
        room_schedule: dict[str, Any],
        settings: dict[str, Any],
        target: float,
        health: SensorHealth,
        measured: float | None,
        now: datetime,
    ) -> Ahead:
        """Projection, consigne à la fin du retard et préchauffage. Rien
        si le modèle d'arrêt n'est pas utilisable (FR-017) ; toute erreur
        laisse la pièce sur les règles de la spec 016."""
        if not state.anticipation_ready or health != SensorHealth.OK or measured is None:
            state.preheat_for = None
            return Ahead()
        try:
            from .thermal_learner import get_thermal_learner

            learner = get_thermal_learner(self.hass)
            model = learner.model(room_id) if learner is not None else None
            delay = getattr(model, "start_delay", None)
            ramp = getattr(model, "ramp_rate", None)
            if delay is None or not delay.ready:
                state.preheat_for = None
                return Ahead()
            lag = timedelta(minutes=delay.value)
            ts = now.timestamp()
            slope = thermal.cooling_slope([(t.timestamp(), v) for t, v in state.readings], ts)
            projected = None if slope is None else measured + slope * lag.total_seconds()
            target_ahead = self.effective_target(
                room_id, room_schedule, settings, now + lag
            ).temperature
            peak_passed = self._peak_passed(state, measured, lag, now)

            preheat = None
            rise = self.planned_rise(room_id, room_schedule, settings, now)
            if (
                rise is not None
                and ramp is not None
                and ramp.ready
                and rise[1] - target >= PREHEAT_MIN_RISE
            ):
                lead = timedelta(
                    seconds=thermal.lead_time(delay.value, ramp.value, measured, rise[1])
                )
                # Une fois commencé pour cette hausse, le préchauffage se
                # poursuit jusqu'au créneau (pas d'aller-retour si la pièce
                # monte plus vite que prévu).
                if state.preheat_for == rise or rise[0] - now <= lead:
                    state.preheat_for = rise
                    preheat = Preheat(
                        rise[1],
                        rise[0],
                        lead,
                        shadow=state.effective_mode != REGULATION_MODE_ANTICIPATED,
                    )
            if preheat is None:
                state.preheat_for = None
            return Ahead(projected, target_ahead, peak_passed, preheat)
        except Exception:  # noqa: BLE001 — repli sur les règles de la spec 016
            _LOGGER.exception("Pilotage anticipé indisponible pour %s", room_id)
            state.preheat_for = None
            return Ahead()

    def _record_ahead(
        self,
        room_id: str,
        state: RoomRegulation,
        inputs: RoomInputs,
        ahead: Ahead,
        decision: Decision,
        now: datetime,
    ) -> None:
        """Note dans l'historique les relances et préchauffages, appliqués
        ou fictifs (FR-014, FR-018), une fois chacun."""
        applied = state.effective_mode == REGULATION_MODE_ANTICIPATED
        if ahead.preheat is not None and state.preheat_recorded != ahead.preheat.at:
            state.preheat_recorded = ahead.preheat.at
            self._record_forecast(
                room_id,
                now,
                "preheat" if applied else "shadow_preheat",
                ahead.preheat.target,
                state,
            )
        if applied:
            if decision.reason == Reason.ANTICIPATED_START and ahead.projected is not None:
                self._record_forecast(room_id, now, "anticipated_start", ahead.projected, state)
            return
        if (
            state.effective_mode != REGULATION_MODE_OBSERVE
            or inputs.sensor != SensorHealth.OK
            or state.last_heating
            or state.shadow_start_recorded
            or ahead.projected is None
        ):
            return
        shadow = AnticipatedPolicy(min_on=MIN_ON, min_off=MIN_OFF, peak_aim=PEAK_AIM).decide(
            RoomInputs(
                now=now,
                room_id=room_id,
                target=inputs.target,
                measured=inputs.measured,
                sensor=inputs.sensor,
                previous=regulation.OFF,
                off_since=state.off_since,
                projected=ahead.projected,
                target_ahead=ahead.target_ahead,
                peak_passed=ahead.peak_passed,
            )
        )
        if shadow.reason == Reason.ANTICIPATED_START:
            state.shadow_start_recorded = True
            self._record_forecast(room_id, now, "shadow_start", ahead.projected, state)

    def _latent(self, room_id: str, state: RoomRegulation, now: datetime, tau: int) -> float | None:
        from .thermal_learner import get_thermal_learner

        learner = get_thermal_learner(self.hass)
        seed = learner.seed_transitions(room_id) if learner is not None else None
        ts = int(now.timestamp())
        history = int(LATENT_HISTORY.total_seconds())
        if seed is None and ts - int(self.started_at.timestamp()) < history:
            return None
        transitions = sorted([*(seed or []), *state.transitions])
        return thermal.latent(transitions, ts - history, ts, tau)

    def _anticipation(
        self,
        room_id: str,
        state: RoomRegulation,
        inputs: RoomInputs,
        health: SensorHealth,
        now: datetime,
    ) -> RegulationPolicy:
        """Mode effectif, pic prévu et politique à appliquer. Toute erreur
        replie sur l'hystérésis (FR-018) ; les garde-fous sonde passent
        avant dans `regulation.decide`."""
        requested = self._modes.get(room_id, REGULATION_MODE_CLASSIC)
        state.requested_mode = requested
        state.predicted_peak = None
        state.stored_peak = None
        state.charge = None
        state.anticipation_ready = False
        if requested == REGULATION_MODE_CLASSIC:
            state.effective_mode, state.fallback_reason = REGULATION_MODE_CLASSIC, None
            state.misses = 0
            state.pending_peak = None
            return self.policy
        try:
            from .thermal_learner import get_thermal_learner

            self._follow_peak(state, inputs, health, now)
            learner = get_thermal_learner(self.hass)
            model = learner.model(room_id) if learner is not None else None
            charge = None
            if model is not None and model.tau_min is not None:
                charge = self._latent(room_id, state, now, model.tau_min)
            state.charge = charge
            if health == SensorHealth.OK and state.last_heating:
                state.predicted_peak = thermal.predicted_peak(model, inputs.measured, charge)
            elif health == SensorHealth.OK and model is not None and model.ready:
                # Pièce à l'arrêt : même formule, pour la reprise (règle 4).
                state.stored_peak = thermal.predicted_peak(model, inputs.measured, charge)
            if model is None or not model.ready:
                reason = "learning_not_ready"
            elif charge is None:
                reason = "latent_unknown"
            elif state.misses >= MISSES_BEFORE_FALLBACK:
                reason = "misses"
            else:
                reason = None
        except Exception:  # noqa: BLE001 — repli sur l'hystérésis
            _LOGGER.exception("Arrêt anticipé indisponible pour %s ; régulation classique", room_id)
            state.predicted_peak = None
            state.stored_peak = None
            reason = "error"
        state.anticipation_ready = reason is None
        if reason is not None or requested != REGULATION_MODE_ANTICIPATED:
            state.stored_peak = None  # ne sert qu'à la règle anticipée
        if requested == REGULATION_MODE_OBSERVE:
            state.effective_mode, state.fallback_reason = REGULATION_MODE_OBSERVE, None
            return self.policy
        if reason is None:
            state.effective_mode, state.fallback_reason = REGULATION_MODE_ANTICIPATED, None
            return AnticipatedPolicy(min_on=MIN_ON, min_off=MIN_OFF, peak_aim=PEAK_AIM)
        state.effective_mode, state.fallback_reason = REGULATION_MODE_CLASSIC, reason
        return self.policy

    def _follow_peak(
        self, state: RoomRegulation, inputs: RoomInputs, health: SensorHealth, now: datetime
    ) -> None:
        """Suit le pic après une coupure jugée (research R6)."""
        pending = state.pending_peak
        if pending is None:
            return
        if health == SensorHealth.OK and inputs.measured is not None:
            measured = inputs.measured
            if pending.peak is None or measured > pending.peak:
                pending.peak, pending.peak_at = measured, now
            declined = measured <= pending.peak - PEAK_DECLINE
        else:
            declined = False  # sonde muette : seule la durée peut conclure
        plateau = pending.peak_at is not None and now - pending.peak_at >= PEAK_PLATEAU
        if not declined and not plateau and now - pending.cutoff < PEAK_WAIT:
            return
        if pending.peak is None:
            state.pending_peak = None
            return
        state.pending_peak = None
        if pending.kind == REGULATION_MODE_ANTICIPATED:
            if (
                pending.peak < pending.target - MISS_BELOW
                or pending.peak > pending.target + MISS_ABOVE
            ):
                state.misses += 1
            else:
                state.misses = 0
        elif abs(pending.peak - pending.predicted) <= CHECK_TOLERANCE:
            state.misses = 0

    def _after_decision(
        self,
        room_id: str,
        state: RoomRegulation,
        inputs: RoomInputs,
        decision: Decision,
        now: datetime,
    ) -> None:
        """Coupures anticipées réelles et simulées : enregistrement et suivi
        du pic (FR-003, FR-016, FR-020)."""
        if state.requested_mode == REGULATION_MODE_CLASSIC:
            return
        predicted = state.predicted_peak
        heating_now = bool(state.last_heating)
        if predicted is None or not heating_now:
            return
        if state.effective_mode == REGULATION_MODE_ANTICIPATED:
            if decision.reason == Reason.ANTICIPATED_STOP:
                self._record_forecast(room_id, now, "anticipated_cut", predicted, state)
            if not decision.heating:
                state.pending_peak = PendingPeak(
                    now, inputs.target, predicted, REGULATION_MODE_ANTICIPATED
                )
            return
        # Observation ou repli : la coupure anticipée est simulée.
        if not state.shadow_recorded:
            shadow = AnticipatedPolicy(min_on=MIN_ON, min_off=MIN_OFF, peak_aim=PEAK_AIM).decide(
                RoomInputs(
                    now=now,
                    room_id=room_id,
                    target=inputs.target,
                    measured=inputs.measured,
                    sensor=inputs.sensor,
                    previous=Decision(True, Reason.HYSTERESIS_HOLD),
                    predicted_peak=predicted,
                    heating_since=state.heating_since,
                    off_since=state.off_since,
                )
            )
            if shadow.reason == Reason.ANTICIPATED_STOP:
                state.shadow_recorded = True
                self._record_forecast(room_id, now, "shadow_cut", predicted, state)
        if not decision.heating:
            state.pending_peak = PendingPeak(now, inputs.target, predicted, "check")

    def _record_forecast(
        self, room_id: str, now: datetime, kind: str, predicted: float, state: RoomRegulation
    ) -> None:
        from .history_recorder import get_history_recorder

        recorder = get_history_recorder(self.hass)
        if recorder is None:
            return
        charge = state.charge if state.charge is not None else 0.0
        self.hass.async_create_task(
            recorder.async_record_forecast(room_id, int(now.timestamp()), kind, predicted, charge)
        )

    def _record_mode(self, room_id: str, state: RoomRegulation, now: datetime) -> None:
        current = (state.requested_mode, state.effective_mode, state.fallback_reason)
        if current == state.recorded_mode:
            return
        from .history_recorder import get_history_recorder

        recorder = get_history_recorder(self.hass)
        if recorder is None or recorder.store is None:
            return
        state.recorded_mode = current
        self.hass.async_create_task(
            recorder.async_record_regulation_mode(room_id, int(now.timestamp()), *current)
        )

    async def _async_send(
        self,
        state: RoomRegulation,
        room_radiators: list[dict[str, Any]],
        heating: bool,
        now: datetime,
        *,
        force: bool = False,
    ) -> bool:
        """Émet l'ordre vers chaque radiateur qui en a besoin (FR-012,
        FR-013). Retourne vrai si le dongle a été injoignable (FR-014)."""
        unreachable = False
        stopped = False
        for radiator in room_radiators:
            radiator_id = radiator["radiator_id"]
            last = state.last_sent.get(radiator_id)
            due = (
                force
                or radiator["heating"] != heating
                or last is None
                or now - last >= REGULATION_RESEND
            )
            if not due:
                continue
            changing = radiator["heating"] != heating
            try:
                await radiators_module.async_apply_regulation(
                    self.hass,
                    self.client,
                    radiator_id,
                    heating=heating,
                    nature="order" if changing else "resend",
                )
            except RFPlayerUnreachable:
                unreachable = True
                state.last_sent.pop(radiator_id, None)
                _LOGGER.warning(
                    "Dongle injoignable : ordre de régulation non transmis au "
                    "radiateur %s",
                    radiator_id,
                )
            else:
                state.last_sent[radiator_id] = now
                stopped = stopped or (changing and not heating)
        await self._async_repeat_stop(state, room_radiators, heating, stopped, now)
        return unreachable

    async def _async_repeat_stop(
        self,
        state: RoomRegulation,
        room_radiators: list[dict[str, Any]],
        heating: bool,
        stopped: bool,
        now: datetime,
    ) -> None:
        """Renvoie l'ordre d'arrêt une fois, `STOP_REPEAT_DELAY` après une
        coupure (spec 017, FR-021) : un arrêt perdu ne laisse plus chauffer
        jusqu'au renvoi périodique. Abandonné si la pièce est relancée ou
        si la file d'envoi reste occupée au-delà de `STOP_REPEAT_GIVE_UP`."""
        if heating:
            state.stop_repeat_at = None
            return
        if stopped:
            state.stop_repeat_at = now + STOP_REPEAT_DELAY
            return
        due = state.stop_repeat_at
        if due is None or now < due:
            return
        if now - due > STOP_REPEAT_GIVE_UP - STOP_REPEAT_DELAY:
            state.stop_repeat_at = None
            return
        if self.client is None or self.client.pending_orders:
            return  # file occupée : nouvel essai au passage suivant
        state.stop_repeat_at = None
        for radiator in room_radiators:
            try:
                await radiators_module.async_apply_regulation(
                    self.hass,
                    self.client,
                    radiator["radiator_id"],
                    heating=False,
                    nature="repeat",
                )
            except RFPlayerUnreachable:
                _LOGGER.warning(
                    "Dongle injoignable : arrêt non répété au radiateur %s",
                    radiator["radiator_id"],
                )

    async def async_retry_order(
        self, room_id: str, heating: bool, radiator_ids: list[str]
    ) -> bool:
        """Renvoie un ordre que le compteur dit non suivi (spec 018, FR-011,
        FR-012) aux radiateurs donnés dont c'est toujours l'ordre courant.
        Une marche n'est renvoyée que si elle est encore bornée (même règle
        que `_async_resend_manual`). Vrai si un ordre au moins a été remis."""
        async with self._lock:
            state = self._rooms.get(room_id)
            area = ar.async_get(self.hass).async_get_area(room_id)
            if self.client is None or state is None or area is None:
                return False
            regulated = area.temperature_entity_id is not None
            now = dt_util.now()
            sent = False
            for radiator in await radiators_module.async_list_radiators(self.hass, room_id):
                radiator_id = radiator["radiator_id"]
                if radiator_id not in radiator_ids or radiator["heating"] != heating:
                    continue
                if heating and not (
                    regulated or radiators_module.has_auto_off(self.hass, radiator_id)
                ):
                    continue
                try:
                    await radiators_module.async_apply_regulation(
                        self.hass, self.client, radiator_id, heating=heating, nature="retry"
                    )
                except RFPlayerUnreachable:
                    _LOGGER.warning(
                        "Dongle injoignable : ordre non suivi non renvoyé au radiateur %s",
                        radiator_id,
                    )
                else:
                    state.last_sent[radiator_id] = now
                    sent = True
            if sent and not heating:
                state.stop_repeat_at = None  # le renvoi tient lieu de répétition
            return sent

    async def _async_resend_manual(
        self,
        state: RoomRegulation,
        area: ar.AreaEntry,
        room_radiators: list[dict[str, Any]],
        now: datetime,
    ) -> None:
        """Pièce suspendue (spec 011, FR-002, research R2/R3) : renvoie à
        chaque radiateur dû son état transmis, sans décision de régulation.
        « Marche » n'est renvoyé que pour une chauffe encore bornée : une
        minuterie d'arrêt automatique active, ou une pièce régulée (qui
        reprend la main à la fin de la suspension). Sinon : arrêt."""
        regulated = area.temperature_entity_id is not None
        for radiator in room_radiators:
            radiator_id = radiator["radiator_id"]
            last = state.last_sent.get(radiator_id)
            if last is not None and now - last < REGULATION_RESEND:
                continue
            heating = radiator["heating"] and (
                regulated or radiators_module.has_auto_off(self.hass, radiator_id)
            )
            try:
                await radiators_module.async_apply_regulation(
                    self.hass, self.client, radiator_id, heating=heating, nature="manual"
                )
            except RFPlayerUnreachable:
                state.last_sent.pop(radiator_id, None)
                _LOGGER.warning(
                    "Dongle injoignable : ordre manuel non renvoyé au radiateur %s",
                    radiator_id,
                )
            else:
                state.last_sent[radiator_id] = now

    @staticmethod
    def _snapshot(
        state: RoomRegulation, room_radiators: list[dict[str, Any]]
    ) -> tuple[Any, ...]:
        return (
            state.status,
            state.reason,
            state.suspended_until,
            state.temporary_target,
            state.target_source,
            tuple(sorted((r["radiator_id"], r["heating"]) for r in room_radiators)),
            state.requested_mode,
            state.effective_mode,
            state.fallback_reason,
            None if state.predicted_peak is None else round(state.predicted_peak, 1),
        )

    @callback
    def _fire(self, room_ids: list[str]) -> None:
        self.hass.bus.async_fire(EVENT_REGULATION_UPDATED, {"room_ids": room_ids})
