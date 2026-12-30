"""Suivi de la consommation électrique (spec 019).

Relève toutes les 5 min les index d'énergie choisis (compteur, appareils
mesurés) et, au fil de l'eau, les sauts de puissance de la maison. La
répartition d'une période — chauffage par pièce, appareils, radiateurs
estimés, reste — est calculée à la lecture, dans l'exécuteur.

Lecture seule : aucun ordre, aucun effet sur la régulation (principe I).
Une seule instance, dans `hass.data[DOMAIN]["energy"]`, démarrée après
l'historique dont elle partage la base.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import logging
from typing import Any, NamedTuple

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers.event import async_track_state_change_event, async_track_utc_time_change
from homeassistant.util import dt as dt_util

from . import radiators as radiators_module
from . import schedules_store
from . import sensors as sensors_module
from .const import CALIBRATION_PERIOD, DOMAIN, ENERGY_RECORD_MINUTES, EVENT_SCHEDULE_UPDATED
from .consumption import (
    Interval,
    calibration,
    energy_between,
    factor_hours,
    heating_factors,
    period_edges,
)
from .heater_estimate import (
    RUN_MAX,
    Heater,
    KnownChange,
    PowerStep,
    StepDetector,
    estimate_runs,
)
from .history_recorder import HistoryUnavailableError, get_history_recorder
from .history_store import HistoryStore

_LOGGER = logging.getLogger(__name__)

# Émissions lues avant la période : l'ordre en cours est renvoyé toutes les
# 20 min et un récepteur muet coupe après 1 h.
_LEAD = 2 * 3600


def get_energy_recorder(hass: HomeAssistant) -> EnergyRecorder | None:
    return hass.data.get(DOMAIN, {}).get("energy")


class _Room(NamedTuple):
    room_id: str
    name: str
    created: str
    powers: dict[str, int | None]  # radiateur → puissance nominale


class _Request(NamedTuple):
    edges: list[int]
    now: int
    settings: dict[str, Any]
    rooms: list[_Room]
    created: dict[str, str]  # pièce → date de création
    names: dict[str, str]  # capteur → nom affiché


class EnergyRecorder:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._sources: list[str] = []
        self._meter: str | None = None
        self._devices: list[str] = []
        self._detector = StepDetector()
        self._unsubs: list[Callable[[], None]] = []
        self._power_unsub: Callable[[], None] | None = None

    # --- Cycle de vie ---

    async def async_start(self) -> None:
        hass = self.hass
        self._unsubs = [
            hass.bus.async_listen(EVENT_SCHEDULE_UPDATED, self._on_settings_updated),
            async_track_utc_time_change(
                hass,
                self._async_record_index,
                minute=range(0, 60, ENERGY_RECORD_MINUTES),
                second=0,
            ),
            # Un compteur à puissance constante ne publie plus rien : la
            # demi-minute confirme le niveau atteint.
            async_track_utc_time_change(hass, self._on_power, second=30),
        ]
        await self._async_load_settings()

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._power_unsub is not None:
            self._power_unsub()
            self._power_unsub = None

    @callback
    def _on_settings_updated(self, event: Event) -> None:
        if event.data.get("room_ids") is None:
            self.hass.async_create_task(self._async_load_settings())

    async def _async_load_settings(self) -> None:
        settings = await schedules_store.async_get_settings(self.hass)
        self._sources = [*settings["energy_entity_ids"], *settings["measured_entity_ids"]]
        meter = settings["power_entity_id"]
        devices = sensors_module.measured_power_entities(self.hass, settings)
        if (meter, devices) == (self._meter, self._devices):
            return
        self._meter, self._devices = meter, devices
        if self._power_unsub is not None:
            self._power_unsub()
            self._power_unsub = None
        self._detector = StepDetector()
        if meter is not None:
            self._power_unsub = async_track_state_change_event(
                self.hass, [meter, *devices], self._on_power
            )
            self._on_power()

    # --- Relevés ---

    async def _async_write(self, write: Callable[..., None], *args: Any) -> None:
        try:
            await self.hass.async_add_executor_job(write, *args)
        except Exception:  # noqa: BLE001 — le suivi ne gêne jamais Heatwise
            _LOGGER.exception("Écriture du suivi de consommation impossible")

    def _store(self) -> HistoryStore | None:
        recorder = get_history_recorder(self.hass)
        return recorder.store if recorder is not None else None

    async def _async_record_index(self, _now: datetime) -> None:
        store = self._store()
        values = {}
        for entity_id in self._sources:
            value = sensors_module.energy_value(self.hass.states.get(entity_id))
            if value:  # 0 : index pas encore lu au démarrage
                values[entity_id] = value
        if store is not None and values:
            at = int(dt_util.utcnow().timestamp())
            await self._async_write(store.write_energy_index, at, values)

    @callback
    def _on_power(self, _event: Event | datetime | None = None) -> None:
        if self._meter is None:
            return
        value = sensors_module.net_power(
            self.hass, self.hass.states.get(self._meter), self._devices
        )
        step = self._detector.feed(dt_util.utcnow().timestamp(), value)
        store = self._store()
        if step is not None and store is not None:
            self.hass.async_create_task(self._async_write(store.write_power_step, step))

    # --- Lecture ---

    async def async_consumption(self, period: str, offset: int) -> dict[str, Any]:
        """Répartition d'une période (contracts/websocket-api.md)."""
        hass = self.hass
        store = self._store()
        if store is None:
            raise HistoryUnavailableError
        settings = await schedules_store.async_get_settings(hass)
        areas = {area.id: area for area in ar.async_get(hass).async_list_areas()}
        by_room: dict[str, dict[str, int | None]] = {}
        for radiator in await radiators_module.async_list_radiators(hass):
            if radiator["room_id"] in areas:
                by_room.setdefault(radiator["room_id"], {})[radiator["radiator_id"]] = (
                    radiator["power_w"]
                )
        created = {area_id: area.created_at.isoformat() for area_id, area in areas.items()}
        names = {
            e: state.name if (state := hass.states.get(e)) is not None else e
            for e in settings["energy_entity_ids"]
        } | {e: sensors_module.device_name(hass, e) for e in settings["measured_entity_ids"]}
        request = _Request(
            period_edges(period, offset, dt_util.now()),
            int(dt_util.utcnow().timestamp()),
            settings,
            [_Room(r, areas[r].name, created[r], powers) for r, powers in by_room.items()],
            created,
            names,
        )
        try:
            result = await hass.async_add_executor_job(_read, store, request)
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("Lecture de la consommation impossible")
            raise HistoryUnavailableError from err
        return {"period": period, "offset": offset, **result}


def _iso(at: float) -> str:
    return dt_util.utc_from_timestamp(at).isoformat()


def _kwh(wh: float | None) -> float | None:
    return None if wh is None else round(wh / 1000, 3)


def _add(columns: list[list[float | None]], size: int) -> list[float | None]:
    """Somme par case ; `None` là où aucune colonne n'a de valeur."""
    out: list[float | None] = [None] * size
    for column in columns:
        for i, value in enumerate(column):
            if value is not None:
                out[i] = (out[i] or 0.0) + value
    return out


def _total(column: list[float | None]) -> float:
    return sum(value or 0.0 for value in column)


def _read(store: HistoryStore, request: _Request) -> dict[str, Any]:
    """Calcul complet d'une période, dans l'exécuteur."""
    edges, now, settings = request.edges, request.now, request.settings
    start, end = edges[0], edges[-1]
    meters, devices = settings["energy_entity_ids"], settings["measured_entity_ids"]
    points = {e: store.read_energy_index(e, start, end) for e in [*meters, *devices]}
    first = store.first_energy_index(meters)
    last = max((points[e][-1][0] for e in meters if points[e]), default=None)

    # Tout s'arrête au dernier relevé récent du compteur, pour comparer des
    # durées égales ; de même la case du tout premier relevé commence à lui.
    limit = min(now, end)
    if last is not None and 0 <= limit - last <= 3 * ENERGY_RECORD_MINUTES * 60:
        limit = last
    cuts = [e for e in edges if e < limit]
    if limit > start:
        cuts.append(limit)
    if first is not None and start < first < limit and first not in cuts:
        cuts = sorted([*cuts, first])
    pieces = max(0, len(cuts) - 1)
    skipped = {i for i in range(pieces) if cuts[i + 1] == first and cuts[i + 1] not in edges}

    def _keep(column: list) -> list:
        return [None if i in skipped else v for i, v in enumerate(column)]

    by_source = {e: _keep(energy_between(points[e], cuts)) if pieces else [] for e in points}
    total = _add([by_source[e] for e in meters], pieces)

    rooms, heating_columns, known = [], [], []
    for room in request.rooms:
        row, column, changes = _read_room(store, room, cuts, start, limit, now, _keep)
        rooms.append(row)
        known += changes
        if column is not None:
            heating_columns.append(column)
    heating = _add([*heating_columns, _keep([0.0] * pieces)], pieces)

    heaters, estimated_columns = _read_heaters(store, request, cuts, start, limit, known, _keep)
    estimated = _add([*estimated_columns, _keep([0.0] * pieces)], pieces)
    measured = _add([*(by_source[e] for e in devices), _keep([0.0] * pieces)], pieces)

    outdoor = store.read_temperatures(None, start, end)
    buckets = []
    for a, b in zip(edges, edges[1:]):
        inside = [i for i in range(pieces) if a <= cuts[i] < b and i not in skipped]
        temperatures = [(d, t) for at, d, t in outdoor if a <= at < b]
        buckets.append(
            {
                "start": _iso(a),
                **_split(inside, total, heating, estimated, measured),
                "outdoor": _mean(temperatures),
            }
        )
    covered = [i for i in range(pieces) if total[i] is not None]
    compared = _split(covered, total, heating, estimated, measured)
    share = None
    if compared["total"]:
        share = round(
            min(1.0, (compared["heating"] + compared["estimated"]) / compared["total"]), 3
        )
    return {
        "start": _iso(start),
        "end": _iso(end),
        "recorded_since": None if first is None else _iso(first),
        "buckets": buckets,
        "totals": {
            "total": compared["total"],
            "heating": _kwh(_total(heating)),
            "estimated": _kwh(_total(estimated)),
            "devices": _kwh(_total(measured)),
            "other": compared["other"],
            "share": share,
            "outdoor": _mean([(d, t) for _, d, t in outdoor]),
        },
        "rooms": sorted(rooms, key=lambda r: (-(r["kwh"] or 0), r["name"].casefold())),
        "heaters": heaters,
        "devices": [
            {"entity_id": e, "name": request.names[e], "kwh": _kwh(_total(by_source[e]))}
            for e in devices
        ],
        "indexes": [
            {"entity_id": e, "name": request.names[e], "kwh": _kwh(_total(by_source[e]))}
            for e in meters
        ],
    }


def _split(inside: list[int], total, heating, estimated, measured) -> dict[str, float | None]:
    """Répartition d'un groupe de tranches ; `None` pour ce qui est à venir
    et, sans relevé du compteur, pour le total et le reste."""
    if not inside:
        return dict.fromkeys(("total", "heating", "estimated", "devices", "other"))
    parts = [sum(c[i] or 0.0 for i in inside) for c in (heating, estimated, measured)]
    whole = None
    if all(total[i] is not None for i in inside):
        whole = sum(total[i] for i in inside)
    return {
        "total": _kwh(whole),
        "heating": _kwh(parts[0]),
        "estimated": _kwh(parts[1]),
        "devices": _kwh(parts[2]),
        "other": None if whole is None else _kwh(max(0.0, whole - sum(parts))),
    }


def _mean(values: list[tuple[int, float]]) -> float | None:
    weight = sum(d for d, _ in values)
    return round(sum(d * t for d, t in values) / weight, 1) if weight else None


def _read_room(store, room: _Room, cuts, start, limit, now, keep):
    """Ligne d'une pièce, son énergie par tranche et ses changements d'ordre."""
    series = store.find_active_series(room.room_id, room.created)
    since = min(start - _LEAD, now - int(CALIBRATION_PERIOD.total_seconds()))
    checks = [] if series is None else store.read_order_checks(series, since, now + 1)
    ratio = calibration(
        c for c in checks if c.at >= now - CALIBRATION_PERIOD.total_seconds()
    )
    known_powers = [p for p in room.powers.values() if p is not None]
    changes: list[KnownChange] = []
    columns = []
    for radiator_id, power in room.powers.items():
        emissions = sorted(
            (at, on)
            for _, _, at, on, _ in store.read_emissions(
                [int(radiator_id)], start - max(_LEAD, RUN_MAX), limit
            )
            if at is not None
        )
        previous = None
        for at, on in emissions:
            if on != previous:
                changes.append(KnownChange(at, on, (*known_powers, sum(known_powers))))
            previous = on
        if power is None:
            continue
        intervals = heating_factors(
            [e for e in emissions if e[0] >= start - _LEAD],
            [c for c in checks if radiator_id in c.radiators],
            limit,
        )
        watts = power * (ratio or 1.0)
        columns.append([h * watts for h in factor_hours(intervals, cuts)])
    if None in room.powers.values():
        # Pièce incomplète : signalée, et laissée dans le reste (FR-009).
        row = {"room_id": room.room_id, "name": room.name, "kwh": None, "basis": "missing"}
        return row, None, changes
    column = keep(_add(columns, max(0, len(cuts) - 1)))
    row = {
        "room_id": room.room_id,
        "name": room.name,
        "kwh": _kwh(_total(column)),
        "basis": "nominal" if ratio is None else "measured",
    }
    return row, column, changes


def _read_heaters(store, request: _Request, cuts, start, limit, known, keep):
    """Radiateurs non pilotés : lignes et énergie estimée par tranche."""
    settings = request.settings["unmanaged_heaters"]
    if not settings:
        return [], []
    lead = start - RUN_MAX
    heaters = []
    for heater in settings:
        room_id = heater["room_id"]
        series = (
            store.find_active_series(room_id, request.created[room_id])
            if room_id in request.created
            else None
        )
        temperatures = (
            [] if series is None
            else [(at, t) for at, _, t in store.read_temperatures(series, lead - 3600, limit)]
        )
        heaters.append(Heater(heater["name"], heater["power_w"], temperatures))
    steps: list[PowerStep] = store.read_power_steps(lead, max(limit, lead))
    runs = estimate_runs(steps, heaters, known, limit)
    rows, columns = [], []
    for heater in heaters:
        found = [r for r in runs[heater.name] if r[1] > start]
        hours = factor_hours([Interval(a, b, 1.0) for a, b in found], cuts)
        column = keep([h * heater.power for h in hours])
        columns.append(column)
        rows.append({"name": heater.name, "kwh": _kwh(_total(column)), "runs": len(found)})
    return rows, columns
