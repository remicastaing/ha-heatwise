"""Commandes websocket du panneau Heatwise.

Toutes les commandes sont réservées aux administrateurs (cf.
contracts/websocket-api.md, specs 002 à 006).
"""
from __future__ import annotations

import logging
import math
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from . import pairing as pairing_module
from . import radiators as radiators_module
from . import rooms as rooms_module
from . import schedule as schedule_module
from . import schedules_store
from . import sensors as sensors_module
from .const import (
    DOMAIN,
    HISTORY_PERIODS,
    ORDER_CHECK_MODES,
    ORDER_CHECK_PERIOD,
    QUOTA_CAPACITY_MS,
)
from .consumption import PERIODS as CONSUMPTION_PERIODS
from .energy_recorder import get_energy_recorder
from .history_recorder import HistoryUnavailableError, get_history_recorder
from .order_check import summarize
from .radio_quota import QUOTA_PERIODS, get_quota_monitor
from .regulation import SensorHealth
from .regulator import (
    TEMPORARY_TARGET_ERRORS,
    RoomWithoutRadiatorError,
    get_regulator,
    parse_temporary_end,
    temporary_target_error,
)
from .rfplayer_client import (
    ORDER_COST_MS,
    RFPlayerClient,
    RFPlayerQuotaExceeded,
    RFPlayerUnreachable,
)
from .rooms import InvalidRoomNameError


_LOGGER = logging.getLogger(__name__)


def _client(hass: HomeAssistant) -> RFPlayerClient | None:
    return hass.data.get(DOMAIN, {}).get("client")


_NAME_TAKEN = "Une pièce porte déjà ce nom."


def _room_exists(hass: HomeAssistant, room_id: str) -> bool:
    return ar.async_get(hass).async_get_area(room_id) is not None


@websocket_api.websocket_command({"type": "heatwise/list_rooms"})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_list_rooms(hass, connection, msg):
    connection.send_result(
        msg["id"],
        {
            "rooms": await rooms_module.list_rooms(hass),
            "orphan_radiators": await rooms_module.async_list_orphan_radiators(hass),
        },
    )


@websocket_api.websocket_command({"type": "heatwise/create_room", "name": str})
@websocket_api.require_admin
@callback
def handle_create_room(hass, connection, msg):
    try:
        room = rooms_module.create_room(hass, msg["name"])
    except InvalidRoomNameError:
        connection.send_error(msg["id"], "invalid_name", "Le nom est obligatoire.")
        return
    except rooms_module.RoomNameTakenError:
        connection.send_error(msg["id"], "name_taken", _NAME_TAKEN)
        return
    connection.send_result(msg["id"], {"room": room})


# --- Renommer et supprimer une pièce (spec 009) ---


@websocket_api.websocket_command(
    {"type": "heatwise/rename_room", "room_id": str, "name": str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_rename_room(hass, connection, msg):
    try:
        room = await rooms_module.async_rename_room(hass, msg["room_id"], msg["name"])
    except rooms_module.RoomNotFoundError:
        connection.send_error(msg["id"], "room_not_found", "Pièce introuvable.")
        return
    except InvalidRoomNameError:
        connection.send_error(msg["id"], "invalid_name", "Le nom est obligatoire.")
        return
    except rooms_module.RoomNameTakenError:
        connection.send_error(msg["id"], "name_taken", _NAME_TAKEN)
        return
    connection.send_result(msg["id"], {"room": room})


@websocket_api.websocket_command({"type": "heatwise/delete_room", "room_id": str})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_delete_room(hass, connection, msg):
    try:
        await rooms_module.async_delete_room(hass, msg["room_id"])
    except rooms_module.RoomNotFoundError:
        connection.send_error(msg["id"], "room_not_found", "Pièce introuvable.")
        return
    except rooms_module.RoomHasRadiatorsError as err:
        connection.send_error(
            msg["id"],
            "room_has_radiators",
            "Supprimez d'abord les radiateurs de la pièce : "
            f"{', '.join(err.names)}.",
        )
        return
    connection.send_result(msg["id"], {"deleted": True})


@websocket_api.websocket_command(
    {"type": "heatwise/pair_radiator", "room_id": str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_pair_radiator(hass, connection, msg):
    if ar.async_get(hass).async_get_area(msg["room_id"]) is None:
        connection.send_error(msg["id"], "room_not_found", "Pièce introuvable.")
        return

    client = _client(hass)
    if client is None:
        connection.send_error(
            msg["id"], "rfplayer_not_configured", "Aucun port RFPlayer configuré."
        )
        return

    try:
        transmitter_id = await radiators_module.async_allocate_transmitter_id(hass)
    except radiators_module.NoTransmitterIdAvailableError:
        connection.send_error(
            msg["id"],
            "no_transmitter_id_available",
            "Plus aucune identité radio disponible.",
        )
        return

    try:
        await client.async_pair(transmitter_id)
    except RFPlayerQuotaExceeded as err:
        # Quota d'émission du dongle épuisé : l'association serait jetée.
        connection.send_error(
            msg["id"],
            "rfplayer_quota_exceeded",
            "Le dongle a atteint sa limite d'émission radio ; réessayez dans "
            f"{math.ceil(err.wait)} s.",
        )
        return
    except RFPlayerUnreachable:
        connection.send_error(
            msg["id"], "rfplayer_unreachable", "Le dongle RFPlayer est injoignable."
        )
        return

    connection.send_result(msg["id"], {"transmitter_id": transmitter_id})


@websocket_api.websocket_command(
    {
        "type": "heatwise/confirm_radiator_pairing",
        vol.Required("transmitter_id"): vol.All(int, vol.Range(min=0, max=255)),
        "room_id": str,
        "success": bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_confirm_radiator_pairing(hass, connection, msg):
    if not msg["success"]:
        connection.send_result(msg["id"], {"acknowledged": True})
        return

    area = ar.async_get(hass).async_get_area(msg["room_id"])
    if area is None:
        connection.send_error(msg["id"], "room_not_found", "Pièce introuvable.")
        return

    default_name = await radiators_module.compute_default_name(
        hass, area.name or msg["room_id"]
    )
    connection.send_result(msg["id"], {"default_name": default_name})


@websocket_api.websocket_command(
    {
        "type": "heatwise/save_radiator",
        vol.Required("transmitter_id"): vol.All(int, vol.Range(min=0, max=255)),
        "room_id": str,
        "name": str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_save_radiator(hass, connection, msg):
    try:
        radiator = await radiators_module.async_save_radiator(
            hass,
            msg["transmitter_id"],
            msg["room_id"],
            msg["name"],
            client=_client(hass),
        )
    except radiators_module.InvalidRadiatorNameError:
        connection.send_error(msg["id"], "invalid_name", "Le nom est obligatoire.")
        return
    except radiators_module.RadiatorNameAlreadyUsedError:
        connection.send_error(
            msg["id"], "name_already_used", "Ce nom est déjà utilisé par un radiateur."
        )
        return
    except radiators_module.TransmitterIdAlreadyUsedError:
        connection.send_error(
            msg["id"],
            "transmitter_id_already_used",
            "Cette identité radio est déjà attribuée à un radiateur.",
        )
        return

    connection.send_result(msg["id"], {"radiator": radiator})


@websocket_api.websocket_command(
    {
        "type": "heatwise/abandon_radiator_pairing",
        vol.Required("transmitter_id"): vol.All(int, vol.Range(min=0, max=255)),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_abandon_radiator_pairing(hass, connection, msg):
    # Spec 014 (FR-007) : arrêt puis dissociation, en best-effort — ne pas
    # bloquer l'abandon sur l'injoignabilité du dongle (FR-012 de la spec
    # 003 : rien n'a de toute façon été persisté).
    await radiators_module.async_abandon_pairing(
        hass, _client(hass), msg["transmitter_id"]
    )
    connection.send_result(msg["id"], {"acknowledged": True})


@websocket_api.websocket_command(
    {
        "type": "heatwise/test_radiator_heating",
        vol.Required("transmitter_id"): vol.All(int, vol.Range(min=0, max=255)),
        "heating": bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_test_radiator_heating(hass, connection, msg):
    """Test de chauffe d'un radiateur appairé mais pas encore enregistré
    (spec 014, contracts/websocket-api.md)."""
    client = _client(hass)
    transmitter_id = msg["transmitter_id"]
    try:
        if msg["heating"]:
            expires_in, delay = await radiators_module.async_start_heating_test(
                hass, client, transmitter_id
            )
        else:
            delay = await radiators_module.async_stop_heating_test(
                hass, client, transmitter_id
            )
            expires_in = 0
    except radiators_module.RFPlayerNotConfiguredError:
        connection.send_error(
            msg["id"], "rfplayer_not_configured", "Aucun port RFPlayer configuré."
        )
        return
    except RFPlayerUnreachable:
        connection.send_error(
            msg["id"], "rfplayer_unreachable", "Le dongle RFPlayer est injoignable."
        )
        return
    except radiators_module.TransmitterIdAlreadyUsedError:
        connection.send_error(
            msg["id"],
            "transmitter_id_already_used",
            "Cette identité radio est déjà attribuée à un radiateur.",
        )
        return
    connection.send_result(
        msg["id"],
        {
            "heating": msg["heating"],
            "expires_in": round(expires_in),
            "delay": round(delay),
        },
    )


@websocket_api.websocket_command({"type": "heatwise/list_radiators", "room_id": str})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_list_radiators(hass, connection, msg):
    radiators = await radiators_module.async_list_radiators(hass, msg["room_id"])
    # Spec 018 : dernier verdict du compteur et décomptes de chaque radiateur.
    recorder = get_history_recorder(hass)
    since = int((dt_util.utcnow() - ORDER_CHECK_PERIOD).timestamp())
    rows = (
        [] if recorder is None else await recorder.async_order_checks(msg["room_id"], since)
    )
    for radiator in radiators:
        radiator["check"] = summarize(rows, radiator["radiator_id"])
    connection.send_result(msg["id"], {"radiators": radiators})


@websocket_api.websocket_command(
    {
        "type": "heatwise/set_radiator_power",
        "radiator_id": str,
        vol.Required("power_w"): vol.Any(None, int),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_set_radiator_power(hass, connection, msg):
    try:
        radiator = await radiators_module.async_set_radiator_power(
            hass, msg["radiator_id"], msg["power_w"]
        )
    except radiators_module.RadiatorNotFoundError:
        connection.send_error(msg["id"], "radiator_not_found", "Radiateur introuvable.")
        return
    except radiators_module.InvalidRadiatorPowerError as err:
        connection.send_error(msg["id"], "invalid_power", str(err))
        return
    connection.send_result(msg["id"], {"radiator": radiator})


@websocket_api.websocket_command(
    {
        "type": "heatwise/delete_radiator",
        "radiator_id": str,
        vol.Optional("force", default=False): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_delete_radiator(hass, connection, msg):
    client = _client(hass)
    try:
        result = await radiators_module.async_delete_radiator(
            hass, client, msg["radiator_id"], force=msg["force"]
        )
    except radiators_module.RadiatorNotFoundError:
        connection.send_error(msg["id"], "radiator_not_found", "Radiateur introuvable.")
        return
    except radiators_module.RFPlayerNotConfiguredError:
        connection.send_error(
            msg["id"], "rfplayer_not_configured", "Aucun port RFPlayer configuré."
        )
        return
    except RFPlayerUnreachable:
        connection.send_error(
            msg["id"], "rfplayer_unreachable", "Le dongle RFPlayer est injoignable."
        )
        return

    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {
        "type": "heatwise/set_radiator_heating",
        "radiator_id": str,
        "heating": bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_set_radiator_heating(hass, connection, msg):
    client = _client(hass)
    regulator = get_regulator(hass)
    try:
        if regulator is not None:
            # Spec 008 (FR-015) : l'ordre manuel suspend la régulation de
            # la pièce 1 h, sous le verrou du Regulator (analyse I1).
            radiator = await regulator.async_manual_heating(
                msg["radiator_id"], heating=msg["heating"]
            )
        else:
            radiator = await radiators_module.async_set_heating(
                hass, client, msg["radiator_id"], heating=msg["heating"]
            )
    except radiators_module.RadiatorNotFoundError:
        connection.send_error(msg["id"], "radiator_not_found", "Radiateur introuvable.")
        return
    except radiators_module.RadiatorWithoutRoomError:
        connection.send_error(
            msg["id"],
            "radiator_without_room",
            "Ce radiateur n'est rattaché à aucune pièce.",
        )
        return
    except radiators_module.RFPlayerNotConfiguredError:
        connection.send_error(
            msg["id"], "rfplayer_not_configured", "Aucun port RFPlayer configuré."
        )
        return
    except RFPlayerUnreachable:
        connection.send_error(
            msg["id"], "rfplayer_unreachable", "Le dongle RFPlayer est injoignable."
        )
        return

    connection.send_result(msg["id"], {"radiator": radiator})


# Magasins d'intégrations qui créent une entité `update` par dépôt installé
# et offrent la commande websocket `<domaine>/repository/refresh` : HACS, et
# l'intégration native `marketplace` de Home Assistant qui l'a remplacé.
STORE_PLATFORMS = ("hacs", "marketplace")


def _find_hacs_update_entity(
    hass: HomeAssistant, documentation: str | None, name: str
) -> er.RegistryEntry | None:
    """Entité `update` qui annonce les versions de Heatwise (spec 011,
    research R6), quelle que soit l'intégration qui la fournit : HACS, ou
    l'intégration native `marketplace` de Home Assistant qui l'a remplacé
    (constat en production en 0.0.17). Pour ces deux magasins, son
    `unique_id` est l'identifiant du dépôt. `None` si aucune.

    Critères, du plus sûr au moins sûr, d'après ce que HACS 2.x publie
    réellement (hacs/entity.py, hacs/update.py ; constat en production en
    0.0.14 : ni `title`, ni URL GitHub sur l'appareil, dont la
    `configuration_url` vaut `homeassistant://hacs/repository/<id>`) :
    1. `release_url` sous l'URL du dépôt (= `documentation` du manifeste) ;
    2. icône `entity_picture` du domaine Heatwise ;
    3. nom de l'appareil HACS (= nom affiché du dépôt) égal au nom de
       l'intégration ;
    puis, par compatibilité, l'URL de l'appareil ou l'attribut `title`."""
    device_registry = dr.async_get(hass)
    candidates = sorted(
        (
            entry
            for entry in er.async_get(hass).entities.values()
            if entry.domain == "update" and entry.platform != DOMAIN
        ),
        # Une entité de magasin d'abord, à critère égal (actualisation possible).
        key=lambda entry: (entry.platform not in STORE_PLATFORMS, entry.entity_id),
    )
    repository = (documentation or "").rstrip("/").lower()
    # Icône d'une entité `update` : `brands.home-assistant.io/_/<domaine>/`
    # (HACS) ou `/api/brands/integration/<domaine>/` (relevé en production).
    icon_suffixes = (f"/_/{DOMAIN}/icon.png", f"/integration/{DOMAIN}/icon.png")

    def attributes(entry: er.RegistryEntry) -> dict[str, Any]:
        state = hass.states.get(entry.entity_id)
        return dict(state.attributes) if state is not None else {}

    def device_of(entry: er.RegistryEntry) -> dr.DeviceEntry | None:
        return device_registry.async_get(entry.device_id) if entry.device_id else None

    def by_release_url(entry: er.RegistryEntry) -> bool:
        url = str(attributes(entry).get("release_url") or "").lower()
        return bool(repository) and (url == repository or url.startswith(f"{repository}/"))

    def by_icon(entry: er.RegistryEntry) -> bool:
        picture = str(attributes(entry).get("entity_picture") or "").split("?")[0]
        return picture.endswith(icon_suffixes)

    def by_device_name(entry: er.RegistryEntry) -> bool:
        # Seulement pour un magasin : ailleurs, un appareil peut s'appeler
        # « Heatwise » sans annoncer les versions de l'intégration.
        device = device_of(entry)
        return (
            entry.platform in STORE_PLATFORMS
            and device is not None
            and (device.name_by_user or device.name) == name
        )

    def by_device_url(entry: er.RegistryEntry) -> bool:
        device = device_of(entry)
        url = (device.configuration_url or "") if device else ""
        return bool(repository) and url.rstrip("/").lower() == repository

    def by_title(entry: er.RegistryEntry) -> bool:
        return attributes(entry).get("title") == name

    for matches in (by_release_url, by_icon, by_device_name, by_device_url, by_title):
        for entry in candidates:
            if matches(entry):
                return entry
    return None


@websocket_api.websocket_command({"type": "heatwise/get_info"})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_get_info(hass, connection, msg):
    """Version en cours d'exécution et entité de mise à jour HACS (spec
    011, FR-012, FR-013). La version est celle du manifeste chargé au
    démarrage : elle diffère de `installed_version` de l'entité HACS
    tant que Home Assistant n'a pas redémarré après une mise à jour."""
    integration = await async_get_integration(hass, DOMAIN)
    entry = _find_hacs_update_entity(hass, integration.documentation, integration.name)
    connection.send_result(
        msg["id"],
        {
            "version": str(integration.version) if integration.version else None,
            "update_entity_id": entry.entity_id if entry else None,
            "update_platform": entry.platform if entry else None,
            # Identifiant du dépôt dans le magasin (HACS ou Marketplace) : le
            # panneau lui demande de relire le dépôt
            # (`<update_platform>/repository/refresh`).
            "store_repository_id": (
                entry.unique_id if entry and entry.platform in STORE_PLATFORMS else None
            ),
        },
    )


@websocket_api.websocket_command(
    {
        "type": "heatwise/set_room_manual_heating",
        "room_id": str,
        "heating": bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_set_room_manual_heating(hass, connection, msg):
    """« Chauffer 1 h » / « Arrêter la chauffe » d'une pièce (spec 011,
    contracts/websocket-api.md)."""
    room_id = msg["room_id"]
    if not _room_exists(hass, room_id):
        connection.send_error(msg["id"], "room_not_found", "Pièce introuvable.")
        return
    regulator = get_regulator(hass)
    try:
        if regulator is None:
            raise radiators_module.RFPlayerNotConfiguredError()
        if msg["heating"]:
            failed = await regulator.async_room_manual_heating(room_id)
        else:
            failed = await regulator.async_end_room_manual_heating(room_id)
    except RoomWithoutRadiatorError:
        connection.send_error(
            msg["id"], "room_without_radiator", "Cette pièce n'a aucun radiateur."
        )
        return
    except radiators_module.RFPlayerNotConfiguredError:
        connection.send_error(
            msg["id"], "rfplayer_not_configured", "Aucun port RFPlayer configuré."
        )
        return
    except RFPlayerUnreachable:
        connection.send_error(
            msg["id"], "rfplayer_unreachable", "Le dongle RFPlayer est injoignable."
        )
        return

    room = await rooms_module.async_get_room(hass, room_id)
    connection.send_result(msg["id"], {"room": room, "failed_radiator_ids": failed})


# --- Consigne temporaire (spec 012) ---


@websocket_api.websocket_command(
    {
        "type": "heatwise/set_temporary_target",
        "room_id": str,
        vol.Required("temperature"): vol.Coerce(float),
        vol.Optional("duration_minutes"): int,
        vol.Optional("until"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_set_temporary_target(hass, connection, msg):
    room_id = msg["room_id"]
    if not _room_exists(hass, room_id):
        connection.send_error(msg["id"], "room_not_found", "Pièce introuvable.")
        return
    try:
        regulator = get_regulator(hass)
        if regulator is None:
            raise radiators_module.RFPlayerNotConfiguredError()
        duration, until = parse_temporary_end(msg.get("duration_minutes"), msg.get("until"))
        await regulator.async_set_temporary_target(
            room_id, msg["temperature"], duration=duration, until=until, origin="panel"
        )
    except TEMPORARY_TARGET_ERRORS as err:
        code, message = temporary_target_error(err)
        connection.send_error(msg["id"], code, message)
        return
    connection.send_result(msg["id"], {"room": await rooms_module.async_get_room(hass, room_id)})


@websocket_api.websocket_command(
    {"type": "heatwise/clear_temporary_target", "room_id": str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_clear_temporary_target(hass, connection, msg):
    room_id = msg["room_id"]
    if not _room_exists(hass, room_id):
        connection.send_error(msg["id"], "room_not_found", "Pièce introuvable.")
        return
    regulator = get_regulator(hass)
    if regulator is not None:
        await regulator.async_clear_temporary_target(room_id)
    connection.send_result(msg["id"], {"room": await rooms_module.async_get_room(hass, room_id)})


# --- Mode de régulation (spec 016, contracts/websocket-api.md) ---


@websocket_api.websocket_command(
    {"type": "heatwise/set_room_regulation_mode", "room_id": str, "mode": str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_set_room_regulation_mode(hass, connection, msg):
    room_id = msg["room_id"]
    if not _room_exists(hass, room_id):
        connection.send_error(msg["id"], "room_not_found", "Pièce introuvable.")
        return
    try:
        await schedules_store.async_set_regulation_mode(hass, room_id, msg["mode"])
    except schedules_store.InvalidRegulationModeError:
        connection.send_error(
            msg["id"], "invalid_mode", "Mode inconnu : classic, observe ou anticipated."
        )
        return
    regulator = get_regulator(hass)
    if regulator is not None:
        await regulator.async_evaluate([room_id])
    connection.send_result(msg["id"], {"room": await rooms_module.async_get_room(hass, room_id)})


# --- Programmation (spec 005) ---


@websocket_api.websocket_command({"type": "heatwise/get_schedule", "room_id": str})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_get_schedule(hass, connection, msg):
    if not _room_exists(hass, msg["room_id"]):
        connection.send_error(msg["id"], "room_not_found", "Pièce introuvable.")
        return

    room_schedule = await schedules_store.async_get_room_schedule(hass, msg["room_id"])
    settings = await schedules_store.async_get_settings(hass)
    now = dt_util.now()
    program, week_number = schedule_module.active_program(
        room_schedule, settings["vacation_mode"], now
    )
    connection.send_result(
        msg["id"],
        {
            "schedule": room_schedule,
            "settings": settings,
            "active": {
                "program": program,
                "weekday": now.weekday(),
                "minute": now.hour * 60 + now.minute,
                "week_number": week_number,
            },
        },
    )


@websocket_api.websocket_command(
    {
        "type": "heatwise/edit_schedule",
        "room_id": str,
        vol.Required("program"): vol.In(schedule_module.PROGRAMS),
        vol.Required("operations"): vol.All(
            [
                {
                    vol.Required("day"): int,
                    vol.Required("start"): int,
                    vol.Required("end"): int,
                    vol.Required("temperature"): vol.Any(None, vol.Coerce(float)),
                }
            ],
            vol.Length(min=1),
        ),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_edit_schedule(hass, connection, msg):
    if not _room_exists(hass, msg["room_id"]):
        connection.send_error(msg["id"], "room_not_found", "Pièce introuvable.")
        return

    def _apply(current: dict) -> dict:
        current[msg["room_id"]] = schedule_module.apply_operations(
            current[msg["room_id"]], msg["program"], msg["operations"]
        )
        return current

    try:
        result = await schedules_store.async_mutate_rooms(hass, [msg["room_id"]], _apply)
    except schedule_module.ProgramNotFoundError:
        connection.send_error(
            msg["id"], "program_not_found", "Programme non disponible pour cette pièce."
        )
        return
    except schedule_module.InvalidSlotError as err:
        connection.send_error(msg["id"], "invalid_slot", str(err))
        return
    except schedule_module.InvalidTemperatureError as err:
        connection.send_error(msg["id"], "invalid_temperature", str(err))
        return

    connection.send_result(msg["id"], {"schedule": result[msg["room_id"]]})


@websocket_api.websocket_command(
    {
        "type": "heatwise/copy_days",
        "room_id": str,
        vol.Required("program"): vol.In(schedule_module.PROGRAMS),
        vol.Required("source_day"): int,
        vol.Required("target_days"): vol.All([int], vol.Length(min=1)),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_copy_days(hass, connection, msg):
    if not _room_exists(hass, msg["room_id"]):
        connection.send_error(msg["id"], "room_not_found", "Pièce introuvable.")
        return

    def _copy(current: dict) -> dict:
        current[msg["room_id"]] = schedule_module.copy_days(
            current[msg["room_id"]], msg["program"], msg["source_day"], msg["target_days"]
        )
        return current

    try:
        result = await schedules_store.async_mutate_rooms(hass, [msg["room_id"]], _copy)
    except schedule_module.ProgramNotFoundError:
        connection.send_error(
            msg["id"], "program_not_found", "Programme non disponible pour cette pièce."
        )
        return
    except schedule_module.InvalidSlotError as err:
        connection.send_error(msg["id"], "invalid_slot", str(err))
        return

    connection.send_result(msg["id"], {"schedule": result[msg["room_id"]]})


@websocket_api.websocket_command(
    {
        "type": "heatwise/copy_program",
        "room_id": str,
        vol.Required("source"): vol.In(schedule_module.PROGRAMS),
        vol.Required("target"): vol.In(schedule_module.PROGRAMS),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_copy_program(hass, connection, msg):
    if not _room_exists(hass, msg["room_id"]):
        connection.send_error(msg["id"], "room_not_found", "Pièce introuvable.")
        return

    def _copy(current: dict) -> dict:
        current[msg["room_id"]] = schedule_module.copy_program(
            current[msg["room_id"]], msg["source"], msg["target"]
        )
        return current

    try:
        result = await schedules_store.async_mutate_rooms(hass, [msg["room_id"]], _copy)
    except schedule_module.InvalidCopyError as err:
        connection.send_error(msg["id"], "invalid_copy", str(err))
        return
    except schedule_module.ProgramNotFoundError:
        connection.send_error(
            msg["id"], "program_not_found", "Programme non disponible pour cette pièce."
        )
        return

    connection.send_result(msg["id"], {"schedule": result[msg["room_id"]]})


@websocket_api.websocket_command(
    {
        "type": "heatwise/set_parity",
        "room_id": str,
        vol.Required("enabled"): bool,
        vol.Optional("keep"): vol.In(["even", "odd"]),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_set_parity(hass, connection, msg):
    if not _room_exists(hass, msg["room_id"]):
        connection.send_error(msg["id"], "room_not_found", "Pièce introuvable.")
        return

    def _set(current: dict) -> dict:
        current[msg["room_id"]] = schedule_module.set_parity(
            current[msg["room_id"]], msg["enabled"], msg.get("keep")
        )
        return current

    try:
        result = await schedules_store.async_mutate_rooms(hass, [msg["room_id"]], _set)
    except schedule_module.KeepRequiredError:
        connection.send_error(
            msg["id"],
            "keep_required",
            "Indiquez laquelle des deux semaines conserver (« keep »).",
        )
        return

    connection.send_result(msg["id"], {"schedule": result[msg["room_id"]]})


@websocket_api.websocket_command(
    {
        "type": "heatwise/copy_room_schedule",
        "room_id": str,
        vol.Required("target_room_ids"): vol.All([str], vol.Length(min=1)),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_copy_room_schedule(hass, connection, msg):
    room_id = msg["room_id"]
    target_room_ids = [
        target_id for target_id in msg["target_room_ids"] if target_id != room_id
    ]

    if not _room_exists(hass, room_id):
        connection.send_error(msg["id"], "room_not_found", "Pièce introuvable.")
        return
    for target_id in target_room_ids:
        if not _room_exists(hass, target_id):
            connection.send_error(msg["id"], "room_not_found", "Pièce cible introuvable.")
            return

    if not target_room_ids:
        connection.send_result(msg["id"], {"copied": 0})
        return

    source_schedule = await schedules_store.async_get_room_schedule(hass, room_id)

    def _copy(current: dict) -> dict:
        for target_id in target_room_ids:
            current[target_id] = schedule_module.copy_room_schedule(source_schedule)
        return current

    await schedules_store.async_mutate_rooms(hass, target_room_ids, _copy)
    connection.send_result(msg["id"], {"copied": len(target_room_ids)})


@websocket_api.websocket_command({"type": "heatwise/get_settings"})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_get_settings(hass, connection, msg):
    settings = await schedules_store.async_get_settings(hass)
    connection.send_result(
        msg["id"],
        {
            "settings": settings,
            # Spec 013 : choix de la source de température extérieure.
            "outdoor_sources": sensors_module.list_outdoor_sources(hass),
            # Spec 013 US4 : température extérieure actuelle (barre d'outils).
            "outdoor": _current_outdoor(hass, settings["outdoor_entity_id"]),
            # Spec 018 : choix du compteur qui vérifie les ordres.
            "power_sources": sensors_module.list_power_sources(hass),
            # Spec 019 : index du compteur et appareils mesurés.
            "energy_sources": sensors_module.list_energy_sources(hass),
        },
    )


def _current_outdoor(hass, entity_id: str | None) -> dict[str, float | None] | None:
    if entity_id is None:
        return None
    health, value = sensors_module.outdoor_reading(hass, entity_id, dt_util.utcnow())
    return {"temperature": round(value, 1) if health is SensorHealth.OK else None}


@websocket_api.websocket_command(
    {
        "type": "heatwise/update_settings",
        vol.Optional("default_temperature"): vol.Coerce(float),
        vol.Optional("vacation_mode"): bool,
        # Validé par `schedules_store` (entier 1–60) pour répondre
        # `invalid_history_interval` plutôt qu'une erreur de format (spec 010).
        vol.Optional("history_interval"): vol.Any(int, float),
        # Spec 013 : `""` efface la source extérieure.
        vol.Optional("outdoor_entity_id"): str,
        # Spec 016 (US5) : tolérer les sondes silencieuses.
        vol.Optional("tolerate_silent_sensors"): bool,
        # Spec 018 : `""` retire le compteur.
        vol.Optional("power_entity_id"): str,
        vol.Optional("order_check_mode"): vol.In(ORDER_CHECK_MODES),
        # Spec 019 : listes complètes, validées par `schedules_store`.
        vol.Optional("energy_entity_ids"): [str],
        vol.Optional("measured_entity_ids"): [str],
        vol.Optional("unmanaged_heaters"): [
            {
                vol.Required("name"): str,
                vol.Required("power_w"): int,
                vol.Required("room_id"): vol.Any(None, str),
            }
        ],
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_update_settings(hass, connection, msg):
    # Les deux champs sont optionnels au schéma : un payload sans aucun
    # d'eux le validerait quand même, il faut donc ce contrôle explicite
    # (FR-011/FR-022 : au moins un champ à modifier).
    changes = {
        key: msg[key]
        for key in (
            "default_temperature",
            "vacation_mode",
            "history_interval",
            "outdoor_entity_id",
            "tolerate_silent_sensors",
            "power_entity_id",
            "order_check_mode",
            "energy_entity_ids",
            "measured_entity_ids",
            "unmanaged_heaters",
        )
        if key in msg
    }
    if not changes:
        connection.send_error(
            msg["id"], "invalid_format", "Au moins un champ à modifier est requis."
        )
        return

    try:
        settings = await schedules_store.async_update_settings(hass, **changes)
    except schedule_module.InvalidTemperatureError as err:
        connection.send_error(msg["id"], "invalid_temperature", str(err))
        return
    except schedules_store.InvalidHistoryIntervalError as err:
        connection.send_error(msg["id"], "invalid_history_interval", str(err))
        return
    except schedules_store.InvalidOutdoorSourceError as err:
        connection.send_error(msg["id"], "invalid_outdoor_source", str(err))
        return
    except schedules_store.InvalidPowerSourceError as err:
        connection.send_error(msg["id"], "invalid_power_source", str(err))
        return
    except schedules_store.InvalidEnergySettingError as err:
        connection.send_error(msg["id"], "invalid_energy_setting", str(err))
        return

    connection.send_result(msg["id"], {"settings": settings})


# --- Historique (spec 010) ---


@websocket_api.websocket_command(
    {
        "type": "heatwise/get_room_history",
        "room_id": str,
        "period": vol.In(list(HISTORY_PERIODS)),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_get_room_history(hass, connection, msg):
    area = ar.async_get(hass).async_get_area(msg["room_id"])
    if area is None:
        connection.send_error(msg["id"], "room_not_found", "Pièce introuvable.")
        return
    recorder = get_history_recorder(hass)
    try:
        if recorder is None:
            raise HistoryUnavailableError
        history = await recorder.async_get_room_history(area, msg["period"])
    except HistoryUnavailableError:
        connection.send_error(
            msg["id"], "history_unavailable", "Historique indisponible."
        )
        return
    connection.send_result(msg["id"], history)


# --- Sondes (spec 006) ---


@websocket_api.websocket_command({"type": "heatwise/list_sensors"})
@websocket_api.require_admin
@callback
def handle_list_sensors(hass, connection, msg):
    connection.send_result(
        msg["id"],
        {
            "sensors": sensors_module.list_sensor_candidates(hass),
            # Spec 007 : le bouton « Appairer une nouvelle sonde » n'est
            # proposé que si ZHA est chargé.
            "pairing_available": pairing_module.pairing_available(hass),
        },
    )


@websocket_api.websocket_command(
    {
        "type": "heatwise/set_room_sensor",
        "room_id": str,
        "temperature_entity_id": str,
        vol.Optional("humidity_entity_id", default=None): vol.Any(str, None),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_set_room_sensor(hass, connection, msg):
    try:
        sensors_module.async_set_room_sensor(
            hass, msg["room_id"], msg["temperature_entity_id"], msg["humidity_entity_id"]
        )
    except sensors_module.SENSOR_ERRORS as err:
        connection.send_error(msg["id"], *sensors_module.sensor_error(err))
        return

    connection.send_result(
        msg["id"], {"room": await rooms_module.async_get_room(hass, msg["room_id"])}
    )


@websocket_api.websocket_command(
    {"type": "heatwise/clear_room_sensor", "room_id": str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_clear_room_sensor(hass, connection, msg):
    try:
        sensors_module.async_clear_room_sensor(hass, msg["room_id"])
    except sensors_module.RoomNotFoundError:
        connection.send_error(msg["id"], "room_not_found", "Pièce introuvable.")
        return

    connection.send_result(
        msg["id"], {"room": await rooms_module.async_get_room(hass, msg["room_id"])}
    )


# --- Appairage d'une sonde Zigbee (spec 007) ---


@websocket_api.websocket_command({"type": "heatwise/pair_sensor", "room_id": str})
@websocket_api.require_admin
@websocket_api.async_response
async def handle_pair_sensor(hass, connection, msg):
    """Abonnement : ouvre l'appairage Zigbee et relaie les événements de
    la session (contrat spec 007). Le désabonnement — ou la fermeture de
    la connexion — arrête la session et referme le réseau."""
    if not _room_exists(hass, msg["room_id"]):
        connection.send_error(msg["id"], "room_not_found", "Pièce introuvable.")
        return

    session = pairing_module.SensorPairingSession(
        hass,
        msg["room_id"],
        lambda event: connection.send_message(
            websocket_api.event_message(msg["id"], event)
        ),
        connection.context(msg),
    )

    @callback
    def _unsubscribe() -> None:
        hass.async_create_task(session.async_stop())

    connection.subscriptions[msg["id"]] = _unsubscribe
    try:
        await session.async_start()
    except pairing_module.PairingUnavailableError as err:
        connection.subscriptions.pop(msg["id"], None)
        connection.send_error(
            msg["id"],
            "pairing_unavailable",
            f"Impossible d'ouvrir l'appairage Zigbee : {err}",
        )
        return
    connection.send_result(msg["id"])
    session.emit_waiting()



# --- Spec 015 : quota d'émission radio du dongle (contracts/websocket-api.md) ---

_NO_QUOTA = {
    "available": False,
    "read_at": None,
    "remaining_ms": None,
    "capacity_ms": QUOTA_CAPACITY_MS,
    "order_cost_ms": round(ORDER_COST_MS),
    "pending_orders": 0,
    "wait_seconds": None,
}


@websocket_api.websocket_command(
    {
        "type": "heatwise/get_consumption",
        vol.Required("period"): vol.In(CONSUMPTION_PERIODS),
        vol.Optional("offset", default=0): vol.All(int, vol.Range(min=-600, max=0)),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_get_consumption(hass, connection, msg):
    """Consommation d'une période et part du chauffage (spec 019)."""
    energy = get_energy_recorder(hass)
    try:
        if energy is None:
            raise HistoryUnavailableError
        result = await energy.async_consumption(msg["period"], msg["offset"])
    except HistoryUnavailableError:
        connection.send_error(msg["id"], "history_unavailable", "Historique indisponible.")
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({"type": "heatwise/get_radio_quota"})
@websocket_api.require_admin
@callback
def handle_get_radio_quota(hass, connection, msg):
    monitor = get_quota_monitor(hass)
    connection.send_result(msg["id"], _NO_QUOTA if monitor is None else monitor.state())


@websocket_api.websocket_command(
    {
        "type": "heatwise/get_radio_quota_history",
        "period": vol.In(list(QUOTA_PERIODS)),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_get_radio_quota_history(hass, connection, msg):
    monitor = get_quota_monitor(hass)
    try:
        if monitor is None:
            raise HistoryUnavailableError
        history = await monitor.async_get_history(msg["period"])
    except HistoryUnavailableError:
        connection.send_error(
            msg["id"], "history_unavailable", "Historique indisponible."
        )
        return
    connection.send_result(msg["id"], history)

# Diagnostic (2026-11-30) : envoie une commande brute au dongle, pour essayer
# d'autres trames que celles de Heatwise (mode d'un arrêt, BURST…). Réservé
# aux administrateurs ; une seule ligne `ZIA++…`, passée par la même file
# d'envoi espacée que les autres commandes.
RAW_COMMAND_MAX_LENGTH = 120


@websocket_api.websocket_command(
    {"type": "heatwise/send_rfplayer_command", "command": str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def handle_send_rfplayer_command(hass, connection, msg):
    command = msg["command"].strip()
    if (
        not command.startswith("ZIA++")
        or len(command) > RAW_COMMAND_MAX_LENGTH
        or any(c in command for c in "\r\n")
    ):
        connection.send_error(
            msg["id"],
            "invalid_command",
            "Une seule commande `ZIA++…` de 120 caractères au plus.",
        )
        return

    client = _client(hass)
    if client is None:
        connection.send_error(
            msg["id"], "rfplayer_not_configured", "Aucun port RFPlayer configuré."
        )
        return
    try:
        await client.async_send(command)
    except RFPlayerUnreachable:
        connection.send_error(
            msg["id"], "rfplayer_unreachable", "Le dongle RFPlayer est injoignable."
        )
        return
    _LOGGER.info("Commande de diagnostic envoyée au dongle RFPlayer : %s", command)
    connection.send_result(msg["id"], {"sent": command})


def async_register_commands(hass: HomeAssistant) -> None:
    """Enregistre les commandes websocket du panneau Heatwise."""
    websocket_api.async_register_command(hass, handle_list_rooms)
    websocket_api.async_register_command(hass, handle_send_rfplayer_command)
    websocket_api.async_register_command(hass, handle_get_consumption)
    websocket_api.async_register_command(hass, handle_get_radio_quota)
    websocket_api.async_register_command(hass, handle_get_radio_quota_history)
    websocket_api.async_register_command(hass, handle_rename_room)
    websocket_api.async_register_command(hass, handle_delete_room)
    websocket_api.async_register_command(hass, handle_create_room)
    websocket_api.async_register_command(hass, handle_pair_radiator)
    websocket_api.async_register_command(hass, handle_confirm_radiator_pairing)
    websocket_api.async_register_command(hass, handle_save_radiator)
    websocket_api.async_register_command(hass, handle_abandon_radiator_pairing)
    websocket_api.async_register_command(hass, handle_test_radiator_heating)
    websocket_api.async_register_command(hass, handle_list_radiators)
    websocket_api.async_register_command(hass, handle_set_radiator_power)
    websocket_api.async_register_command(hass, handle_set_radiator_heating)
    websocket_api.async_register_command(hass, handle_set_room_manual_heating)
    websocket_api.async_register_command(hass, handle_get_info)
    websocket_api.async_register_command(hass, handle_delete_radiator)
    websocket_api.async_register_command(hass, handle_get_schedule)
    websocket_api.async_register_command(hass, handle_set_temporary_target)
    websocket_api.async_register_command(hass, handle_clear_temporary_target)
    websocket_api.async_register_command(hass, handle_set_room_regulation_mode)
    websocket_api.async_register_command(hass, handle_edit_schedule)
    websocket_api.async_register_command(hass, handle_copy_days)
    websocket_api.async_register_command(hass, handle_copy_program)
    websocket_api.async_register_command(hass, handle_set_parity)
    websocket_api.async_register_command(hass, handle_copy_room_schedule)
    websocket_api.async_register_command(hass, handle_get_settings)
    websocket_api.async_register_command(hass, handle_update_settings)
    websocket_api.async_register_command(hass, handle_get_room_history)
    websocket_api.async_register_command(hass, handle_list_sensors)
    websocket_api.async_register_command(hass, handle_set_room_sensor)
    websocket_api.async_register_command(hass, handle_pair_sensor)
    websocket_api.async_register_command(hass, handle_clear_room_sensor)
