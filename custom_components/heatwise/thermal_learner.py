"""Apprentissage thermique des pièces dans Home Assistant (spec 016).

Relit l'historique Heatwise de chaque pièce ayant une sonde et au moins
un radiateur, et y applique `thermal.learn` (module pur), dans
l'exécuteur, au démarrage puis toutes les `LEARNING_REFRESH` (research
R4). Les modèles ne sont pas persistés : l'historique est la source de
vérité. Une base indisponible ou une erreur de calcul donne un modèle
« en cours » avec la raison ; jamais d'exception vers la régulation.

Il fournit aussi au régulateur les transitions de chauffe des 8 heures
précédant son démarrage, pour connaître la charge de la stéatite dès le
redémarrage de Home Assistant (research R2).
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import logging
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import radiators as radiators_module
from . import thermal
from .const import (
    DOMAIN,
    EVENT_THERMAL_LEARNING_UPDATED,
    LATENT_HISTORY,
    LEARNING_REFRESH,
    SIGNAL_RADIATORS_CHANGED,
)
from .history_recorder import get_history_recorder
from .thermal import LearnedValue, RoomThermalModel

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_KEY = f"{DOMAIN}.thermal"


def get_thermal_learner(hass: HomeAssistant) -> ThermalLearner | None:
    return hass.data.get(DOMAIN, {}).get("thermal_learner")


def _created(area: ar.AreaEntry) -> str:
    return area.created_at.isoformat()


def _radio_ids(radiator_ids: list[str]) -> list[int]:
    """Identités radio des radiateurs d'une pièce (clé de la table
    `emission`)."""
    return [int(i) for i in radiator_ids if str(i).isdigit()]


class ThermalLearner:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._models: dict[str, RoomThermalModel] = {}
        self._seed: dict[str, list[tuple[int, bool]]] = {}
        self._seed_until: int | None = None
        self._store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._radiators: dict[str, dict[str, Any]] = {}
        # Spec 017 (research R3) : dernière valeur prête du retard et de la
        # vitesse de montée de chaque pièce, gardée au-delà de la fenêtre.
        self._learned: dict[str, dict[str, dict[str, Any]]] = {}
        self._unsubs: list[Any] = []

    # --- Cycle de vie ---

    async def async_start(self, regulator_started: datetime | None = None) -> None:
        data = await self._store.async_load() or {}
        self._radiators = dict(data.get("radiators", {}))
        self._learned = {
            room_id: dict(values) for room_id, values in data.get("learned", {}).items()
        }
        await self._async_load_seed(regulator_started or dt_util.utcnow())
        await self.async_refresh()
        self._unsubs = [
            async_track_time_interval(self.hass, self._async_on_interval, LEARNING_REFRESH),
            async_dispatcher_connect(
                self.hass, SIGNAL_RADIATORS_CHANGED, self._on_radiators_changed
            ),
            # Sonde associée ou retirée, pièce créée ou supprimée.
            self.hass.bus.async_listen("area_registry_updated", self._on_radiators_changed),
        ]

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    async def _async_on_interval(self, _now: datetime) -> None:
        await self.async_refresh()

    @callback
    def _on_radiators_changed(self, *_args: Any) -> None:
        self.hass.async_create_task(self.async_refresh())

    # --- Lecture ---

    def model(self, room_id: str) -> RoomThermalModel | None:
        return self._models.get(room_id)

    def seed_transitions(self, room_id: str) -> list[tuple[int, bool]] | None:
        """Transitions de chauffe des 8 h précédant le démarrage du
        régulateur ; `None` si l'historique n'a pas pu être lu."""
        if self._seed_until is None:
            return None
        return self._seed.get(room_id, [])

    @property
    def seed_until(self) -> int | None:
        return self._seed_until

    # --- Calcul ---

    async def _async_load_seed(self, until: datetime) -> None:
        recorder = get_history_recorder(self.hass)
        store = recorder.store if recorder is not None else None
        if store is None:
            return
        end = int(until.timestamp())
        start = end - int(LATENT_HISTORY.total_seconds())
        areas = [(a.id, _created(a)) for a in ar.async_get(self.hass).async_list_areas()]

        def _read() -> dict[str, list[tuple[int, bool]]]:
            seed: dict[str, list[tuple[int, bool]]] = {}
            for room_id, created in areas:
                series = store.find_active_series(room_id, created)
                if series is None:
                    continue
                rows = store.read_cycle_inputs(series, start, end).regulation
                seed[room_id] = thermal.heating_transitions(rows)
            return seed

        try:
            self._seed = await self.hass.async_add_executor_job(_read)
        except Exception:  # noqa: BLE001 — l'apprentissage ne bloque jamais
            _LOGGER.exception("Lecture des chauffes récentes impossible")
            return
        self._seed_until = end

    async def async_refresh(self, room_ids: list[str] | None = None) -> None:
        hass = self.hass
        now = int(dt_util.utcnow().timestamp())
        by_room: dict[str, list[str]] = {}
        for radiator in await radiators_module.async_list_radiators(hass):
            if radiator["room_id"] is not None:
                by_room.setdefault(radiator["room_id"], []).append(radiator["radiator_id"])
        rooms = [
            area
            for area in ar.async_get(hass).async_list_areas()
            if area.id in by_room
            and area.temperature_entity_id is not None
            and (room_ids is None or area.id in room_ids)
        ]
        since = await self._async_track_radiators(by_room, now)

        recorder = get_history_recorder(hass)
        store = recorder.store if recorder is not None else None
        models: dict[str, RoomThermalModel] = {}
        if store is None:
            for area in rooms:
                models[area.id] = RoomThermalModel.empty("history_unavailable", now)
        else:
            start = now - thermal.WINDOW - int(LATENT_HISTORY.total_seconds())
            jobs = [
                (area.id, _created(area), since.get(area.id), _radio_ids(by_room[area.id]))
                for area in rooms
            ]

            def _learn() -> dict[str, RoomThermalModel]:
                result: dict[str, RoomThermalModel] = {}
                for room_id, created, room_since, radio_ids in jobs:
                    series = store.find_active_series(room_id, created)
                    if series is None:
                        result[room_id] = RoomThermalModel.empty("not_enough_cycles", now)
                        continue
                    inputs = store.read_cycle_inputs(
                        series, start, now + 1, radiator_ids=radio_ids
                    )
                    result[room_id] = thermal.learn(inputs, now, since=room_since)
                return result

            try:
                models = await hass.async_add_executor_job(_learn)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Apprentissage thermique impossible")
                models = {
                    area.id: RoomThermalModel.empty("history_unavailable", now)
                    for area in rooms
                }

        models = await self._async_keep_learned(models, room_ids is None)
        if room_ids is None:
            for room_id in list(self._models):
                if room_id not in models:
                    del self._models[room_id]
        self._models.update(models)
        hass.bus.async_fire(EVENT_THERMAL_LEARNING_UPDATED, {"room_ids": sorted(models)})

    async def _async_save(self) -> None:
        await self._store.async_save(
            {"radiators": self._radiators, "learned": self._learned}
        )

    async def _async_keep_learned(
        self, models: dict[str, RoomThermalModel], all_rooms: bool
    ) -> dict[str, RoomThermalModel]:
        """Mémorise le retard et la vitesse de montée prêts ; quand le
        recalcul ne l'est plus faute de cycles, sert la valeur gardée,
        marquée `stale` (FR-004)."""
        changed = False
        result: dict[str, RoomThermalModel] = {}
        for room_id, model in models.items():
            kept = self._learned.get(room_id, {})
            updates: dict[str, LearnedValue] = {}
            for key in ("start_delay", "ramp_rate"):
                value: LearnedValue | None = getattr(model, key)
                if value is not None and value.ready:
                    entry = {
                        "value": value.value,
                        "cycles": value.cycles,
                        "updated_at": value.updated_at,
                    }
                    stored = kept.get(key)
                    if stored is None or (stored["value"], stored["cycles"]) != (
                        entry["value"], entry["cycles"]
                    ):
                        self._learned.setdefault(room_id, {})[key] = entry
                        changed = True
                elif key in kept and (value is None or value.reason == "not_enough_cycles"):
                    stored = kept[key]
                    updates[key] = LearnedValue(
                        stored["value"],
                        stored["cycles"],
                        thermal.STATUS_READY,
                        None,
                        stored["updated_at"],
                        stale=True,
                    )
            result[room_id] = replace(model, **updates) if updates else model
        if all_rooms:
            for room_id in list(self._learned):
                if room_id not in models:
                    del self._learned[room_id]
                    changed = True
        if changed:
            await self._async_save()
        return result

    async def _async_track_radiators(
        self, by_room: dict[str, list[str]], now: int
    ) -> dict[str, int]:
        """Mémorise l'ensemble des radiateurs de chaque pièce ; un
        changement remet l'apprentissage de la pièce à zéro (FR-017). La
        première observation d'une pièce ne pénalise pas son historique."""
        changed = False
        for room_id, ids in by_room.items():
            current = sorted(ids)
            known = self._radiators.get(room_id)
            if known is None:
                self._radiators[room_id] = {"ids": current, "since": None}
                changed = True
            elif known["ids"] != current:
                self._radiators[room_id] = {"ids": current, "since": now}
                self._learned.pop(room_id, None)
                changed = True
        for room_id in list(self._radiators):
            if room_id not in by_room:
                del self._radiators[room_id]
                changed = True
        if changed:
            await self._async_save()
        return {
            room_id: entry["since"]
            for room_id, entry in self._radiators.items()
            if entry.get("since") is not None
        }
