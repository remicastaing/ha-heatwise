"""Vérification des ordres de chauffe au compteur (spec 018).

S'abonne aux émissions radio réelles (spec 017) et au capteur de puissance
choisi dans les paramètres. Après chaque changement d'ordre, rend un
verdict (`order_check.judge`), l'écrit dans l'historique et, en mode
renvoi seulement, demande au régulateur un renvoi unique puis alerte si
le second essai échoue aussi.

Ne décide jamais d'un ordre : seul le régulateur émet, et uniquement
l'ordre courant (principe I). Une seule instance, dans
`hass.data[DOMAIN]["order_checker"]`.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
import logging
from typing import Any, NamedTuple

from homeassistant.components import persistent_notification
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from . import radiators as radiators_module
from . import schedules_store
from . import sensors as sensors_module
from .const import (
    DOMAIN,
    EVENT_SCHEDULE_UPDATED,
    ORDER_CHECK_RESEND,
    SIGNAL_RADIATORS_CHANGED,
)
from .history_recorder import get_history_recorder
from .order_check import (
    BEFORE,
    FAILURES,
    FOLLOWED,
    NOT_FOLLOWED,
    UNKNOWN,
    VERDICT_DELAY,
    Judgement,
    OrderCheckRow,
    judge,
)
from .rfplayer_client import EmissionEvent

_LOGGER = logging.getLogger(__name__)

KEEP_SECONDS = 300  # mesures et changements d'ordre gardés en mémoire


@dataclass(eq=False)
class _Check:
    """Vérification ouverte : ordres de même sens d'une même pièce."""

    room_id: str
    heating: bool
    attempt: int
    first: float
    last: float
    radiators: list[str]
    # Second essai : seule la puissance qui n'avait pas suivi est attendue.
    missing: int | None = None
    unsub: Callable[[], None] | None = field(default=None, repr=False)


class _Retry(NamedTuple):
    """Ordre non suivi dont la prochaine émission sera vérifiée."""

    heating: bool
    radiators: tuple[str, ...]
    missing: int


class OrderChecker:
    def __init__(self, hass: HomeAssistant, regulator: Any) -> None:
        self.hass = hass
        self.regulator = regulator
        self._entity_id: str | None = None
        # Spec 019 : puissances publiées par les appareils mesurés, retirées.
        self._devices: list[str] = []
        self._resend = False
        self._radiators: dict[str, dict[str, Any]] = {}
        self._samples: list[tuple[float, float | None]] = []
        self._open: dict[str, _Check] = {}
        self._changes: list[_Check] = []
        self._retries: dict[str, _Retry] = {}
        # Dernier ordre émis, et chauffe réelle supposée (None = pas sûre).
        self._commanded: dict[str, bool] = {}
        self._drawing: dict[str, bool | None] = {}
        self._alerts: set[str] = set()
        self._unsubs: list[Callable[[], None]] = []
        self._meter_unsub: Callable[[], None] | None = None

    # --- Cycle de vie ---

    async def async_start(self) -> None:
        hass = self.hass
        self._unsubs = [
            hass.bus.async_listen(EVENT_SCHEDULE_UPDATED, self._on_settings_updated),
            async_dispatcher_connect(
                hass, SIGNAL_RADIATORS_CHANGED, self._on_radiators_changed
            ),
        ]
        await self._async_load_radiators()
        await self._async_load_settings()

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._watch(None)

    @callback
    def _on_radiators_changed(self) -> None:
        self.hass.async_create_task(self._async_load_radiators())

    @callback
    def _on_settings_updated(self, event: Event) -> None:
        if event.data.get("room_ids") is None:
            self.hass.async_create_task(self._async_load_settings())

    async def _async_load_radiators(self) -> None:
        self._radiators = {
            r["radiator_id"]: r
            for r in await radiators_module.async_list_radiators(self.hass)
            if r["room_id"] is not None
        }

    async def _async_load_settings(self) -> None:
        settings = await schedules_store.async_get_settings(self.hass)
        self._resend = settings["order_check_mode"] == ORDER_CHECK_RESEND
        devices = sensors_module.measured_power_entities(self.hass, settings)
        if (settings["power_entity_id"], devices) != (self._entity_id, self._devices):
            self._devices = devices
            self._watch(settings["power_entity_id"])

    @callback
    def _watch(self, entity_id: str | None) -> None:
        """Change de compteur : mesures et vérifications repartent de zéro."""
        if self._meter_unsub is not None:
            self._meter_unsub()
            self._meter_unsub = None
        for check in self._open.values():
            if check.unsub is not None:
                check.unsub()
        self._open.clear()
        self._changes.clear()
        self._retries.clear()
        self._samples.clear()
        self._entity_id = entity_id
        if entity_id is None:
            return
        self._sample()
        self._meter_unsub = async_track_state_change_event(
            self.hass, [entity_id, *self._devices], self._on_power
        )

    # --- Mesures ---

    @callback
    def _on_power(self, _event: Event) -> None:
        self._sample()

    @callback
    def _sample(self) -> None:
        now = dt_util.utcnow().timestamp()
        meter = self.hass.states.get(self._entity_id) if self._entity_id else None
        self._samples.append((now, sensors_module.net_power(self.hass, meter, self._devices)))
        # La valeur en cours au début de la période reste utile.
        while len(self._samples) > 1 and self._samples[1][0] < now - KEEP_SECONDS:
            del self._samples[0]

    def _measures(self, check: _Check) -> list[tuple[float, float | None]]:
        """Mesures connues, ou rien si le compteur s'est tu."""
        state = self.hass.states.get(self._entity_id) if self._entity_id else None
        if state is None or state.last_reported.timestamp() < check.last - BEFORE:
            return []
        return self._samples

    # --- Émissions (research R3) ---

    @callback
    def on_emission(self, event: EmissionEvent) -> None:
        """Rappel du client radio, sans E/S."""
        radiator_id = str(event.transmitter_id)
        radiator = self._radiators.get(radiator_id)
        if event.at is None or radiator is None:
            return
        before = self._commanded.get(radiator_id, False)
        self._commanded[radiator_id] = event.heating
        if self._entity_id is None:
            return
        room_id = radiator["room_id"]
        changed = before != event.heating
        current = self._open.get(room_id)

        if current is not None and current.heating == event.heating:
            if changed and current.attempt == 1:
                current.radiators.append(radiator_id)
            elif current.attempt == 1 or radiator_id not in current.radiators:
                return
            current.last = event.at
            self._schedule(current)
            return

        retry = self._retries.get(room_id)
        if changed:
            check = _Check(room_id, event.heating, 1, event.at, event.at, [radiator_id])
        elif retry and retry.heating == event.heating and radiator_id in retry.radiators:
            check = _Check(
                room_id, event.heating, 2, event.at, event.at,
                list(retry.radiators), retry.missing,
            )
        else:
            return
        self._retries.pop(room_id, None)
        if current is not None:
            self._supersede(current)
        self._changes = [c for c in self._changes if c.last > event.at - KEEP_SECONDS]
        self._changes.append(check)
        self._open[room_id] = check
        self._schedule(check)

    @callback
    def _schedule(self, check: _Check) -> None:
        if check.unsub is not None:
            check.unsub()

        async def _due(_now: datetime) -> None:
            check.unsub = None
            await self._async_finish(check)

        check.unsub = async_call_later(self.hass, VERDICT_DELAY, _due)

    @callback
    def _supersede(self, check: _Check) -> None:
        """Ordre inverse avant le verdict : rien ne peut être conclu."""
        if check.unsub is not None:
            check.unsub()
            check.unsub = None
        self._open.pop(check.room_id, None)
        powers = self._powers(check)
        if powers is None:
            return
        verdict = Judgement(UNKNOWN, "superseded")
        self._remember(check, verdict)
        self.hass.async_create_task(self._async_record(check, powers, verdict))

    # --- Verdict ---

    def _powers(self, check: _Check) -> list[int] | None:
        """Puissances attendues ; `None` si un radiateur de la pièce n'a
        pas la sienne (FR-003)."""
        room = [r for r in self._radiators.values() if r["room_id"] == check.room_id]
        if any(r["power_w"] is None for r in room):
            return None
        if check.missing is not None:
            return [check.missing]
        powers = [r["power_w"] for r in room if r["radiator_id"] in check.radiators]
        return powers or None

    def _judge(self, check: _Check, powers: list[int]) -> Judgement:
        confirmed = True
        if not check.heating and check.attempt == 1:
            states = [self._drawing.get(r, False) for r in check.radiators]
            if all(state is False for state in states):
                return Judgement(UNKNOWN, "not_heating")
            confirmed = all(state is True for state in states)
        others = [c for c in self._changes if c is not check]
        previous = [c.last for c in others if c.first < check.first]
        following = [c.first for c in others if c.first >= check.first]
        return judge(
            self._measures(check),
            check.first,
            check.last,
            check.heating,
            powers,
            confirmed=confirmed,
            previous=max(previous, default=None),
            following=min(following, default=None),
        )

    def _remember(self, check: _Check, verdict: Judgement) -> None:
        """Chauffe réelle supposée après le verdict (research R4)."""
        drawing: bool | None
        if verdict.result == FOLLOWED:
            drawing = check.heating
        elif verdict.result == NOT_FOLLOWED:
            drawing = not check.heating
        elif verdict.result == UNKNOWN and not check.heating:
            drawing = False  # arrêt répété à 3 min puis toutes les 20 min
        else:
            drawing = None
        for radiator_id in check.radiators:
            self._drawing[radiator_id] = drawing

    async def _async_finish(self, check: _Check) -> None:
        if self._open.get(check.room_id) is not check:
            return
        del self._open[check.room_id]
        powers = self._powers(check)
        if powers is None:
            return
        verdict = self._judge(check, powers)
        self._remember(check, verdict)
        failed = verdict.result in FAILURES
        if failed and check.attempt == 1:
            # Avant tout `await` : l'émission suivante doit être vérifiée.
            self._retries[check.room_id] = _Retry(
                check.heating, tuple(check.radiators), verdict.missing
            )
        await self._async_record(check, powers, verdict)

        if verdict.result == FOLLOWED:
            self._dismiss(check.room_id)
        elif failed and self._resend:
            if check.attempt == 1:
                await self.regulator.async_retry_order(
                    check.room_id, check.heating, list(check.radiators)
                )
            else:
                self._alert(check)

    async def _async_record(
        self, check: _Check, powers: list[int], verdict: Judgement
    ) -> None:
        _LOGGER.debug("Ordre vérifié au compteur : %s, %s", check, verdict)
        recorder = get_history_recorder(self.hass)
        if recorder is None:
            return
        await recorder.async_record_order_check(
            check.room_id,
            OrderCheckRow(
                round(check.first),
                check.attempt,
                check.heating,
                tuple(check.radiators),
                sum(powers),
                verdict.measured,
                verdict.result,
                verdict.reason,
            ),
        )

    # --- Alerte (research R6) ---

    @callback
    def _alert(self, check: _Check) -> None:
        area = ar.async_get(self.hass).async_get_area(check.room_id)
        room = area.name if area is not None else check.room_id
        names = ", ".join(
            self._radiators[r]["name"] for r in check.radiators if r in self._radiators
        )
        at = dt_util.as_local(dt_util.utc_from_timestamp(check.first)).strftime("%H:%M")
        order = "de marche" if check.heating else "d'arrêt"
        self._alerts.add(check.room_id)
        persistent_notification.async_create(
            self.hass,
            f"L'ordre {order} renvoyé à {at} ({names}) ne semble pas suivi : la "
            "puissance du compteur n'a pas changé comme attendu. Vérifiez le voyant "
            "du radiateur.",
            title=f"Heatwise — {room} : ordre non suivi",
            notification_id=self._notification_id(check.room_id),
        )

    @callback
    def _dismiss(self, room_id: str) -> None:
        if room_id in self._alerts:
            self._alerts.discard(room_id)
            persistent_notification.async_dismiss(
                self.hass, self._notification_id(room_id)
            )

    @staticmethod
    def _notification_id(room_id: str) -> str:
        return f"{DOMAIN}_order_{room_id}"
