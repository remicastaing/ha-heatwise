"""Sondes de température et d'hygrométrie associées aux pièces (spec 006).

L'association pièce ↔ sonde est stockée uniquement dans les champs
natifs de l'Area Home Assistant (`temperature_entity_id`,
`humidity_entity_id`) : Heatwise ne tient aucun registre propre (cf.
specs/006-heatwise-sondes/research.md, R1). Ce module lit les registres
HA pour proposer les capteurs, applique les règles d'unicité (R5) et la
règle de péremption (R6), et écrit l'association.

Il n'importe pas `rooms.py` (R6bis) : les fonctions d'écriture ne
renvoient rien, c'est `websocket_api.py` qui assemble la pièce.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import math
from typing import Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import OUTDOOR_DEVICE_CLASS, ZHA_DOMAIN
from .regulation import SensorHealth

KIND_TEMPERATURE = "temperature"
KIND_HUMIDITY = "humidity"
_KINDS = (KIND_TEMPERATURE, KIND_HUMIDITY)
_DEVICE_CLASS_BATTERY = "battery"

# Au-delà de ce délai sans nouvelle mesure, une sonde est considérée
# indisponible (spec 006, clarification Q2). Seule source de cette règle :
# le panneau ne la recalcule pas, et la future régulation la réutilisera.
STALE_AFTER = timedelta(minutes=60)


class RoomNotFoundError(Exception):
    """La pièce (Area) n'existe pas."""


class SensorNotFoundError(Exception):
    """Le capteur de température n'existe pas ou n'en est pas un."""


class HumidityNotFoundError(Exception):
    """Le capteur d'humidité n'existe pas ou n'en est pas un."""


class AlreadyUsedError(Exception):
    """Le capteur est déjà associé à une autre pièce (`room_name`)."""

    def __init__(self, room_name: str) -> None:
        super().__init__(room_name)
        self.room_name = room_name


class SensorAlreadyUsedError(AlreadyUsedError):
    """Le capteur de température est déjà celui d'une autre pièce."""


class HumidityAlreadyUsedError(AlreadyUsedError):
    """Le capteur d'humidité est déjà celui d'une autre pièce."""


SENSOR_ERRORS = (
    RoomNotFoundError,
    SensorNotFoundError,
    HumidityNotFoundError,
    AlreadyUsedError,
)


def sensor_error(err: Exception) -> tuple[str, str]:
    """Code et message d'une erreur d'association (contrat spec 006),
    partagés par `set_room_sensor` et l'appairage (spec 007)."""
    if isinstance(err, RoomNotFoundError):
        return "room_not_found", "Pièce introuvable."
    if isinstance(err, SensorNotFoundError):
        return "sensor_not_found", "Ce capteur de température n'existe pas."
    if isinstance(err, HumidityNotFoundError):
        return "humidity_not_found", "Ce capteur d'humidité n'existe pas."
    if isinstance(err, SensorAlreadyUsedError):
        return "sensor_already_used", f"Cette sonde est déjà associée à {err.room_name}."
    if isinstance(err, HumidityAlreadyUsedError):
        return (
            "humidity_already_used",
            f"Ce capteur d'humidité est déjà associé à {err.room_name}.",
        )
    raise err


def sensor_kind(state: State | None) -> str | None:
    if state is None or state.domain != "sensor":
        return None
    device_class = state.attributes.get("device_class")
    return device_class if device_class in _KINDS else None


def _device_id(hass: HomeAssistant, entity_id: str) -> str | None:
    entry = er.async_get(hass).async_get(entity_id)
    return entry.device_id if entry is not None else None


def _is_battery(hass: HomeAssistant, entry: er.RegistryEntry) -> bool:
    state = hass.states.get(entry.entity_id)
    if state is not None:
        return state.attributes.get("device_class") == _DEVICE_CLASS_BATTERY
    return (entry.device_class or entry.original_device_class) == _DEVICE_CLASS_BATTERY


@callback
def battery_entity_for(hass: HomeAssistant, entity_id: str) -> str | None:
    """Capteur de pile de l'appareil portant `entity_id`, ou `None` (R3)."""
    device_id = _device_id(hass, entity_id)
    if device_id is None:
        return None
    entries = er.async_entries_for_device(er.async_get(hass), device_id)
    candidates = sorted(
        entry.entity_id
        for entry in entries
        if entry.domain == "sensor" and _is_battery(hass, entry)
    )
    return candidates[0] if candidates else None


def _zha_last_seen(hass: HomeAssistant, entity_id: str) -> datetime | None:
    """Dernière trame que ZHA a reçue de l'appareil portant l'entité.

    ZHA ne met l'état d'une entité à jour que si la valeur change : une
    sonde qui répète la même température ne fait pas bouger
    `last_reported` (constat du 2026-12-02, specs/016 research R11bis).
    La date de sa dernière trame se lit dans l'objet de la passerelle,
    que la commande `zha/devices` expose aussi (`last_seen`). Rien n'est
    importé de ZHA ; cette structure interne n'étant pas garantie, toute
    surprise rend `None` et la règle retombe sur `last_reported`.
    """
    zha = hass.data.get(ZHA_DOMAIN)
    if zha is None:
        return None
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None or entry.device_id is None:
        return None
    device = dr.async_get(hass).async_get(entry.device_id)
    if device is None:
        return None
    ieees = {
        identifier[1]
        for identifier in device.identifiers
        if len(identifier) == 2 and identifier[0] == ZHA_DOMAIN
    }
    if not ieees:
        return None
    try:
        devices = zha.gateway_proxy.gateway.devices
        seen = next(
            (found.last_seen for ieee, found in devices.items() if str(ieee) in ieees),
            None,
        )
        return None if seen is None else dt_util.utc_from_timestamp(float(seen))
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return None


def last_heard(hass: HomeAssistant, state: State) -> datetime:
    """Dernière preuve de vie de la sonde : sa dernière mesure écrite dans
    Home Assistant ou, si elle est plus récente, la dernière trame que ZHA
    a reçue de son appareil (même valeur, état inchangé)."""
    seen = _zha_last_seen(hass, state.entity_id)
    if seen is None or seen <= state.last_reported:
        return state.last_reported
    return seen


def is_stale(hass: HomeAssistant, state: State | None, now: datetime) -> bool:
    """Vrai si la sonde ne s'est plus manifestée depuis plus de
    `STALE_AFTER` (`last_heard`).

    Un état `unavailable` ou `unknown` n'est pas « périmé » : il est
    traité à part (indisponible / en attente, research R6).
    """
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return False
    return now - last_heard(hass, state) > STALE_AFTER


def _rooms_using(hass: HomeAssistant, kind: str) -> dict[str, ar.AreaEntry]:
    """Index `entity_id → Area` des capteurs d'un `kind` déjà associés."""
    field = "temperature_entity_id" if kind == KIND_TEMPERATURE else "humidity_entity_id"
    return {
        getattr(area, field): area
        for area in ar.async_get(hass).async_list_areas()
        if getattr(area, field) is not None
    }


@callback
def list_sensor_candidates(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Capteurs de température et d'humidité proposables (R2)."""
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    area_registry = ar.async_get(hass)
    used = {kind: _rooms_using(hass, kind) for kind in _KINDS}

    candidates = []
    for state in hass.states.async_all("sensor"):
        kind = sensor_kind(state)
        if kind is None:
            continue
        entry = entity_registry.async_get(state.entity_id)
        device_id = entry.device_id if entry is not None else None
        area_id = entry.area_id if entry is not None else None
        if area_id is None and device_id is not None:
            device = device_registry.async_get(device_id)
            area_id = device.area_id if device is not None else None
        area = area_registry.async_get_area(area_id) if area_id is not None else None
        used_by = used[kind].get(state.entity_id)
        candidates.append(
            {
                "entity_id": state.entity_id,
                "name": state.name,
                "kind": kind,
                "state": state.state,
                "unit": state.attributes.get("unit_of_measurement"),
                "device_id": device_id,
                "area_id": area.id if area is not None else None,
                "area_name": area.name if area is not None else None,
                "used_by_room_id": used_by.id if used_by is not None else None,
                "used_by_room_name": used_by.name if used_by is not None else None,
            }
        )
    return sorted(candidates, key=lambda c: (c["name"].casefold(), c["entity_id"]))


def _check_not_used(
    hass: HomeAssistant, kind: str, entity_id: str, room_id: str, error: type[AlreadyUsedError]
) -> None:
    other = _rooms_using(hass, kind).get(entity_id)
    if other is not None and other.id != room_id:
        raise error(other.name)


@callback
def async_set_room_sensor(
    hass: HomeAssistant,
    room_id: str,
    temperature_entity_id: str,
    humidity_entity_id: str | None = None,
) -> None:
    """Associe une sonde à une pièce (FR-007, FR-008, FR-009).

    Tout est validé avant la moindre écriture : une erreur ne modifie
    rien.
    """
    area_registry = ar.async_get(hass)
    if area_registry.async_get_area(room_id) is None:
        raise RoomNotFoundError(room_id)
    if sensor_kind(hass.states.get(temperature_entity_id)) != KIND_TEMPERATURE:
        raise SensorNotFoundError(temperature_entity_id)
    if (
        humidity_entity_id is not None
        and sensor_kind(hass.states.get(humidity_entity_id)) != KIND_HUMIDITY
    ):
        raise HumidityNotFoundError(humidity_entity_id)
    _check_not_used(hass, KIND_TEMPERATURE, temperature_entity_id, room_id, SensorAlreadyUsedError)
    if humidity_entity_id is not None:
        _check_not_used(hass, KIND_HUMIDITY, humidity_entity_id, room_id, HumidityAlreadyUsedError)

    try:
        area_registry.async_update(
            room_id,
            temperature_entity_id=temperature_entity_id,
            humidity_entity_id=humidity_entity_id,
        )
    except ValueError as err:
        raise SensorNotFoundError(temperature_entity_id) from err

    # Range l'appareil de la sonde dans la pièce (clarification Q3).
    device_id = _device_id(hass, temperature_entity_id)
    if device_id is not None:
        dr.async_get(hass).async_update_device(device_id, area_id=room_id)


@callback
def async_clear_room_sensor(hass: HomeAssistant, room_id: str) -> None:
    """Dissocie la sonde d'une pièce (FR-016). L'appareil reste rangé où il est."""
    area_registry = ar.async_get(hass)
    if area_registry.async_get_area(room_id) is None:
        raise RoomNotFoundError(room_id)
    area_registry.async_update(
        room_id, temperature_entity_id=None, humidity_entity_id=None
    )


# --- Source de température extérieure (spec 013, research R2, R4) ---

_WEATHER = "weather"


def is_outdoor_source(state: State | None) -> bool:
    """Vrai pour une entité météo ou un capteur de température."""
    if state is None:
        return False
    if state.domain == _WEATHER:
        return True
    return (
        state.domain == "sensor"
        and state.attributes.get("device_class") == OUTDOOR_DEVICE_CLASS
    )


# --- Puissance du compteur (spec 018) ---

# Classe du capteur → genre proposé. La puissance apparente passe d'abord :
# un Linky ne donne pas la puissance active, ZHA l'expose à 0.
_POWER_KINDS = {"apparent_power": "apparent", "power": "active"}
_POWER_FACTORS = {"kW": 1000.0, "kVA": 1000.0, "MW": 1e6, "mW": 1e-3, "mVA": 1e-3}


def is_power_source(state: State | None) -> bool:
    return (
        state is not None
        and state.domain == "sensor"
        and state.attributes.get("device_class") in _POWER_KINDS
    )


def power_value(state: State | None) -> float | None:
    """Puissance en W ou VA ; `None` si elle n'est pas lisible."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    try:
        value = float(state.state)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    return value * _POWER_FACTORS.get(state.attributes.get("unit_of_measurement"), 1.0)


@callback
def list_power_sources(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Capteurs de puissance proposables, puissance apparente d'abord."""
    sources = []
    for state in hass.states.async_all("sensor"):
        if not is_power_source(state):
            continue
        value = power_value(state)
        sources.append(
            {
                "entity_id": state.entity_id,
                "name": state.name,
                "kind": _POWER_KINDS[state.attributes["device_class"]],
                "power": None if value is None else round(value),
            }
        )
    return sorted(
        sources, key=lambda s: (s["kind"] == "active", s["name"].casefold(), s["entity_id"])
    )


# --- Énergie (spec 019) ---

_ENERGY_FACTORS = {"Wh": 1.0, "kWh": 1000.0, "MWh": 1e6}


def is_energy_source(state: State | None) -> bool:
    return (
        state is not None
        and state.domain == "sensor"
        and state.attributes.get("device_class") == "energy"
    )


def energy_value(state: State | None) -> float | None:
    """Énergie cumulée en Wh ; `None` si elle n'est pas lisible."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    factor = _ENERGY_FACTORS.get(state.attributes.get("unit_of_measurement", "kWh"))
    try:
        value = float(state.state)
    except ValueError:
        return None
    return value * factor if factor is not None and math.isfinite(value) else None


@callback
def list_energy_sources(hass: HomeAssistant) -> list[dict[str, Any]]:
    sources = []
    for state in hass.states.async_all("sensor"):
        if is_energy_source(state):
            value = energy_value(state)
            sources.append(
                {
                    "entity_id": state.entity_id,
                    "name": state.name,
                    "kwh": None if value is None else round(value / 1000, 3),
                }
            )
    return sorted(sources, key=lambda s: (s["name"].casefold(), s["entity_id"]))


@callback
def device_name(hass: HomeAssistant, entity_id: str) -> str:
    """Nom de l'appareil d'un capteur, sinon le sien."""
    entry = er.async_get(hass).async_get(entity_id)
    if entry is not None and entry.device_id is not None:
        device = dr.async_get(hass).async_get(entry.device_id)
        if device is not None and (device.name_by_user or device.name):
            return device.name_by_user or device.name
    state = hass.states.get(entity_id)
    return state.name if state is not None else entity_id


@callback
def linked_power_entity(hass: HomeAssistant, entity_id: str) -> str | None:
    """Capteur de puissance du même appareil qu'un capteur d'énergie."""
    registry = er.async_get(hass)
    entry = registry.async_get(entity_id)
    if entry is None or entry.device_id is None:
        return None
    return next(
        (
            other.entity_id
            for other in sorted(
                er.async_entries_for_device(registry, entry.device_id),
                key=lambda e: e.entity_id,
            )
            if other.domain == "sensor"
            and (other.device_class or other.original_device_class) == "power"
        ),
        None,
    )


@callback
def measured_power_entities(hass: HomeAssistant, settings: dict[str, Any]) -> list[str]:
    """Puissances à retirer de celle de la maison (research R6)."""
    found = [linked_power_entity(hass, e) for e in settings["measured_entity_ids"]]
    return [e for e in dict.fromkeys(found) if e and e != settings["power_entity_id"]]


@callback
def net_power(hass: HomeAssistant, meter: State | None, devices: list[str]) -> float | None:
    """Puissance de la maison sans les appareils qui publient la leur ; un
    appareil illisible compte pour 0."""
    value = power_value(meter)
    if value is None:
        return None
    return value - sum(power_value(hass.states.get(e)) or 0.0 for e in devices)


def _outdoor_value(state: State) -> tuple[Any, str | None]:
    """Valeur brute et unité : température courante d'une entité météo
    (jamais la prévision), état d'un capteur."""
    if state.domain == _WEATHER:
        return state.attributes.get("temperature"), state.attributes.get("temperature_unit")
    return state.state, state.attributes.get("unit_of_measurement")


def _to_celsius(value: float, unit: str | None) -> float:
    if unit is None or unit == "°C":
        return value
    try:
        return TemperatureConverter.convert(value, unit, "°C")
    except Exception:  # noqa: BLE001 — unité inconnue : valeur supposée en °C
        return value


def outdoor_reading(
    hass: HomeAssistant, entity_id: str | None, now: datetime
) -> tuple[SensorHealth, float | None]:
    """Classe la source extérieure avec les règles des sondes des pièces
    (péremption 1 h comprise) ; valeur en °C. Jamais lue par la
    régulation (FR-007)."""
    if entity_id is None:
        return SensorHealth.NONE, None
    state = hass.states.get(entity_id)
    if state is None:
        return SensorHealth.MISSING, None
    if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return SensorHealth.UNAVAILABLE, None
    raw, unit = _outdoor_value(state)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return SensorHealth.INVALID, None
    if is_stale(hass, state, now):
        return SensorHealth.STALE, None
    return SensorHealth.OK, _to_celsius(value, unit)


@callback
def list_outdoor_sources(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Sources extérieures proposables : capteurs de température puis
    entités météo, chacun trié par nom (contracts/websocket-api.md)."""
    used = _rooms_using(hass, KIND_TEMPERATURE)
    now = dt_util.utcnow()
    sources = []
    for state in hass.states.async_all(("sensor", _WEATHER)):
        if not is_outdoor_source(state):
            continue
        health, value = outdoor_reading(hass, state.entity_id, now)
        room = used.get(state.entity_id)
        sources.append(
            {
                "entity_id": state.entity_id,
                "name": state.name,
                "kind": "weather" if state.domain == _WEATHER else "sensor",
                "temperature": value if health is SensorHealth.OK else None,
                "room_id": room.id if room is not None else None,
            }
        )
    return sorted(
        sources,
        key=lambda s: (s["kind"] == "weather", s["name"].casefold(), s["entity_id"]),
    )
