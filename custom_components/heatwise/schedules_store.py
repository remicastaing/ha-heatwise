"""Stockage de la programmation Heatwise (spec 005).

Persiste les paramètres généraux et la programmation de chaque pièce
dans un `Store` Heatwise dédié, `heatwise.schedules` (cf.
`data-model.md`). La logique de modification elle-même (peinture,
copies, parité...) vit dans `schedule.py`, module pur ; ce module ne
fait qu'orchestrer chargement, verrouillage, sauvegarde et l'émission de
l'événement `heatwise_schedule_updated`.
"""
from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers.storage import Store

from . import schedule as schedule_module
from . import sensors as sensors_module
from .const import (
    DOMAIN,
    EVENT_SCHEDULE_UPDATED,
    HISTORY_INTERVAL_DEFAULT,
    HISTORY_INTERVAL_MAX,
    HISTORY_INTERVAL_MIN,
    ORDER_CHECK_MODES,
    ORDER_CHECK_OBSERVE,
    RADIATOR_POWER_MAX,
    RADIATOR_POWER_MIN,
    REGULATION_MODE_CLASSIC,
    REGULATION_MODES,
)

STORAGE_VERSION = 1
STORAGE_KEY = f"{DOMAIN}.schedules"

_LOCK_KEY = f"{DOMAIN}_schedules_lock"


def _store(hass: HomeAssistant) -> Store:
    return Store(hass, STORAGE_VERSION, STORAGE_KEY)


def _default_settings() -> dict[str, Any]:
    return {
        "default_temperature": schedule_module.DEFAULT_TEMPERATURE,
        "vacation_mode": False,
        "history_interval": HISTORY_INTERVAL_DEFAULT,
        # Spec 013 : source de température extérieure (enregistrement seul).
        "outdoor_entity_id": None,
        # Spec 016 (US5) : sonde muette tolérée à température stable.
        "tolerate_silent_sensors": True,
        # Spec 018 : compteur qui vérifie les ordres, et réaction.
        "power_entity_id": None,
        "order_check_mode": ORDER_CHECK_OBSERVE,
        # Spec 019 : index du compteur, appareils mesurés, radiateurs que
        # Heatwise ne pilote pas.
        "energy_entity_ids": [],
        "measured_entity_ids": [],
        "unmanaged_heaters": [],
    }


class InvalidHistoryIntervalError(ValueError):
    """Fréquence d'historique hors bornes ou non entière (spec 010,
    FR-011)."""


def validate_history_interval(value: Any) -> None:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not HISTORY_INTERVAL_MIN <= value <= HISTORY_INTERVAL_MAX
    ):
        raise InvalidHistoryIntervalError(
            "La fréquence doit être un nombre entier de minutes entre "
            f"{HISTORY_INTERVAL_MIN} et {HISTORY_INTERVAL_MAX}."
        )


class InvalidSettingError(ValueError):
    """Valeur de paramètre général invalide (spec 016 : booléen attendu)."""


class InvalidOutdoorSourceError(ValueError):
    """Source extérieure inexistante ou d'un type non accepté (spec 013,
    research R4)."""


class InvalidPowerSourceError(ValueError):
    """Capteur de puissance inexistant ou d'un autre type (spec 018)."""


class InvalidEnergySettingError(ValueError):
    """Réglage du suivi de consommation invalide (spec 019)."""


def _clean_heaters(hass: HomeAssistant, heaters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    areas = ar.async_get(hass)
    cleaned: list[dict[str, Any]] = []
    names: set[str] = set()
    for heater in heaters:
        name, power, room_id = heater["name"].strip(), heater["power_w"], heater.get("room_id")
        if not name or name.casefold() in names:
            raise InvalidEnergySettingError("Chaque radiateur doit avoir un nom distinct.")
        if (
            not isinstance(power, int)
            or isinstance(power, bool)
            or not RADIATOR_POWER_MIN <= power <= RADIATOR_POWER_MAX
        ):
            raise InvalidEnergySettingError(
                "La puissance doit être un nombre entier entre "
                f"{RADIATOR_POWER_MIN} et {RADIATOR_POWER_MAX} W."
            )
        if room_id is not None and areas.async_get_area(room_id) is None:
            raise InvalidEnergySettingError("Pièce introuvable.")
        names.add(name.casefold())
        cleaned.append({"name": name, "power_w": power, "room_id": room_id})
    return cleaned


def _check_energy_sources(
    hass: HomeAssistant, current: dict[str, Any], changes: dict[str, Any]
) -> None:
    """Capteurs d'énergie, chacun dans un seul rôle. Un capteur déjà choisi
    reste accepté même s'il a disparu."""
    keys = ("energy_entity_ids", "measured_entity_ids")
    chosen = {key: current[key] if changes.get(key) is None else changes[key] for key in keys}
    known = {entity_id for key in keys for entity_id in current[key]}
    for entity_id in (e for key in keys for e in chosen[key]):
        if entity_id not in known and not sensors_module.is_energy_source(
            hass.states.get(entity_id)
        ):
            raise InvalidEnergySettingError("Choisissez des capteurs d'énergie existants.")
    if set(chosen[keys[0]]) & set(chosen[keys[1]]):
        raise InvalidEnergySettingError(
            "Un capteur ne peut pas être à la fois un index du compteur et un appareil."
        )


def validate_outdoor_source(hass: HomeAssistant, entity_id: Any) -> None:
    if not isinstance(entity_id, str) or not sensors_module.is_outdoor_source(
        hass.states.get(entity_id)
    ):
        raise InvalidOutdoorSourceError(
            "Choisissez un capteur de température ou une entité météo existante."
        )


async def _async_load(hass: HomeAssistant) -> dict[str, Any]:
    data = await _store(hass).async_load()
    if data is None:
        data = {"settings": _default_settings(), "rooms": {}}
    settings = data.setdefault("settings", _default_settings())
    # Paramètres ajoutés après coup (spec 010 : `history_interval`) :
    # complétés clé par clé pour les installations existantes.
    for key, value in _default_settings().items():
        settings.setdefault(key, value)
    data.setdefault("rooms", {})
    # Spec 016 (research R7) : clé facultative, absente = tout classique.
    data.setdefault("regulation_modes", {})
    return data


def _lock(hass: HomeAssistant) -> asyncio.Lock:
    """Verrou unique protégeant les mutations du Store (chargement →
    calcul → sauvegarde), pour qu'une requête n'écrase jamais une
    autre (`data-model.md` R8)."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    lock = domain_data.get(_LOCK_KEY)
    if lock is None:
        lock = asyncio.Lock()
        domain_data[_LOCK_KEY] = lock
    return lock


async def async_get_settings(hass: HomeAssistant) -> dict[str, Any]:
    data = await _async_load(hass)
    return dict(data["settings"])


async def async_get_room_schedule(hass: HomeAssistant, room_id: str) -> dict[str, Any]:
    """Programmation d'une pièce, ou une programmation vide si la pièce
    n'a encore rien enregistré."""
    data = await _async_load(hass)
    entry = data["rooms"].get(room_id)
    if entry is None:
        return schedule_module.empty_room_schedule()
    return schedule_module.copy_room_schedule(entry)


async def async_get_all(hass: HomeAssistant) -> dict[str, Any]:
    """Paramètres et programmations de toutes les pièces connues du
    Store (pour `rooms.py`, qui calcule `target_temperature` en une
    seule lecture pour toutes les pièces)."""
    data = await _async_load(hass)
    return {
        "settings": dict(data["settings"]),
        "rooms": {
            room_id: schedule_module.copy_room_schedule(entry)
            for room_id, entry in data["rooms"].items()
        },
    }


async def async_mutate_rooms(
    hass: HomeAssistant,
    room_ids: list[str],
    fn: Callable[[dict[str, dict[str, Any]]], Awaitable[dict[str, dict[str, Any]]]]
    | Callable[[dict[str, dict[str, Any]]], dict[str, dict[str, Any]]],
) -> dict[str, dict[str, Any]]:
    """Modifie atomiquement la programmation d'une ou plusieurs pièces.

    Sous verrou : charge le Store, passe à `fn` un dict `{room_id:
    RoomSchedule}` (copie profonde, programmation vide si absente) pour
    chaque `room_id` de `room_ids`, attend le dict modifié en retour,
    l'écrit et sauvegarde, puis émet `heatwise_schedule_updated` avec
    `{"room_ids": room_ids}`. Si `fn` lève, rien n'est sauvegardé ni
    émis.
    """
    async with _lock(hass):
        data = await _async_load(hass)
        current = {
            room_id: schedule_module.copy_room_schedule(data["rooms"][room_id])
            if room_id in data["rooms"]
            else schedule_module.empty_room_schedule()
            for room_id in room_ids
        }
        result = fn(current)
        if asyncio.iscoroutine(result):
            result = await result

        for room_id, room_schedule in result.items():
            data["rooms"][room_id] = room_schedule
        await _store(hass).async_save(data)

    hass.bus.async_fire(EVENT_SCHEDULE_UPDATED, {"room_ids": room_ids})
    return {room_id: schedule_module.copy_room_schedule(result[room_id]) for room_id in room_ids}


async def async_remove_rooms(hass: HomeAssistant, room_ids: list[str]) -> list[str]:
    """Retire la programmation des pièces données (spec 009 : pièce
    supprimée). Ne sauvegarde et n'émet `heatwise_schedule_updated` que
    si au moins une entrée existait ; retourne les `room_id` retirés."""
    async with _lock(hass):
        data = await _async_load(hass)
        removed = [room_id for room_id in room_ids if room_id in data["rooms"]]
        modes = [room_id for room_id in room_ids if room_id in data["regulation_modes"]]
        if not removed and not modes:
            return []
        for room_id in removed:
            del data["rooms"][room_id]
        for room_id in modes:
            del data["regulation_modes"][room_id]
        await _store(hass).async_save(data)
        if not removed:
            return []

    hass.bus.async_fire(EVENT_SCHEDULE_UPDATED, {"room_ids": removed})
    return removed


async def async_update_settings(hass: HomeAssistant, **changes: Any) -> dict[str, Any]:
    """Modifie un ou plusieurs paramètres généraux (FR-010 à FR-011,
    FR-022). Valide `default_temperature` si fourni (FR-008) et
    `history_interval` (spec 010, FR-011). Émet
    `heatwise_schedule_updated` avec `{"room_ids": None}` (concerne
    toute la maison)."""
    if "default_temperature" in changes and changes["default_temperature"] is not None:
        schedule_module.validate_temperature(changes["default_temperature"])
    if "history_interval" in changes and changes["history_interval"] is not None:
        validate_history_interval(changes["history_interval"])
    if changes.get("tolerate_silent_sensors") is not None and not isinstance(
        changes["tolerate_silent_sensors"], bool
    ):
        raise InvalidSettingError("tolerate_silent_sensors doit valoir vrai ou faux.")
    if (
        changes.get("order_check_mode") is not None
        and changes["order_check_mode"] not in ORDER_CHECK_MODES
    ):
        raise InvalidSettingError("Mode de vérification des ordres inconnu.")
    # Specs 013 et 018 : `""` efface la source (stockée `None`),
    # contrairement aux autres champs où `None` signifie « non modifié ».
    cleared = [
        key for key in ("outdoor_entity_id", "power_entity_id") if changes.get(key) == ""
    ]
    for key in cleared:
        del changes[key]
    if changes.get("outdoor_entity_id") is not None:
        validate_outdoor_source(hass, changes["outdoor_entity_id"])
    if changes.get("power_entity_id") is not None and not sensors_module.is_power_source(
        hass.states.get(changes["power_entity_id"])
    ):
        raise InvalidPowerSourceError("Choisissez un capteur de puissance existant.")
    if changes.get("unmanaged_heaters") is not None:
        changes["unmanaged_heaters"] = _clean_heaters(hass, changes["unmanaged_heaters"])

    async with _lock(hass):
        data = await _async_load(hass)
        _check_energy_sources(hass, data["settings"], changes)
        for key, value in changes.items():
            if value is not None:
                data["settings"][key] = value
        for key in cleared:
            data["settings"][key] = None
        await _store(hass).async_save(data)
        settings = dict(data["settings"])

    hass.bus.async_fire(EVENT_SCHEDULE_UPDATED, {"room_ids": None})
    return settings


# --- Mode de régulation par pièce (spec 016, research R7) ---


class InvalidRegulationModeError(ValueError):
    """Mode de régulation inconnu."""


async def async_get_regulation_modes(hass: HomeAssistant) -> dict[str, str]:
    """Modes non classiques, par pièce."""
    data = await _async_load(hass)
    return dict(data["regulation_modes"])


async def async_get_regulation_mode(hass: HomeAssistant, room_id: str) -> str:
    data = await _async_load(hass)
    return data["regulation_modes"].get(room_id, REGULATION_MODE_CLASSIC)


async def async_set_regulation_mode(hass: HomeAssistant, room_id: str, mode: str) -> None:
    """Enregistre le mode d'une pièce ; `classic` retire l'entrée."""
    if mode not in REGULATION_MODES:
        raise InvalidRegulationModeError(mode)
    async with _lock(hass):
        data = await _async_load(hass)
        if mode == REGULATION_MODE_CLASSIC:
            data["regulation_modes"].pop(room_id, None)
        else:
            data["regulation_modes"][room_id] = mode
        await _store(hass).async_save(data)
