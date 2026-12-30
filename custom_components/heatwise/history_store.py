"""Base SQLite de l'historique des mesures (spec 010, research R1, R4).

Toutes les méthodes sont **synchrones** et ne doivent être appelées que
dans l'exécuteur (`hass.async_add_executor_job`), jamais dans la boucle
(principe V). Une connexion unique, protégée par un verrou, sert tous
les appels. Schéma : `data-model.md`.

Températures stockées en centièmes de °C, humidité en dixièmes de %,
instants en secondes epoch UTC (research R9).
"""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import sqlite3
import threading

from .heater_estimate import PowerStep
from .history import MeasurementPoint, RegulationState
from .order_check import FAILURES, OrderCheckRow
from .thermal import CycleInputs, Emission, RegulationRow

SCHEMA_VERSION = 7

_SCHEMA = """
CREATE TABLE IF NOT EXISTS series (
    id INTEGER PRIMARY KEY,
    room_id TEXT NOT NULL,
    area_created_at TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    deleted_at INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS series_active
    ON series (room_id) WHERE deleted_at IS NULL;
CREATE TABLE IF NOT EXISTS measurements (
    series_id INTEGER NOT NULL,
    start INTEGER NOT NULL,
    duration INTEGER NOT NULL,
    temperature INTEGER,
    humidity INTEGER,
    PRIMARY KEY (series_id, start)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS regulation (
    series_id INTEGER NOT NULL,
    at INTEGER NOT NULL,
    target INTEGER NOT NULL,
    heating INTEGER NOT NULL,
    status TEXT NOT NULL,
    reason TEXT,
    PRIMARY KEY (series_id, at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS outdoor (
    start INTEGER PRIMARY KEY,
    duration INTEGER NOT NULL,
    temperature INTEGER
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS radio_quota (
    at INTEGER PRIMARY KEY,
    remaining_ms INTEGER NOT NULL,
    sent_frames INTEGER NOT NULL,
    discarded_frames INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS regulation_mode (
    series_id INTEGER NOT NULL,
    at INTEGER NOT NULL,
    requested TEXT NOT NULL,
    effective TEXT NOT NULL,
    reason TEXT,
    PRIMARY KEY (series_id, at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS forecast (
    series_id INTEGER NOT NULL,
    at INTEGER NOT NULL,
    kind TEXT NOT NULL,
    predicted_peak INTEGER NOT NULL,
    latent INTEGER NOT NULL,
    PRIMARY KEY (series_id, at, kind)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS emission (
    radiator_id INTEGER NOT NULL,
    requested_at INTEGER NOT NULL,
    at INTEGER,
    heating INTEGER NOT NULL,
    nature TEXT NOT NULL,
    PRIMARY KEY (radiator_id, requested_at, nature)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS order_check (
    series_id INTEGER NOT NULL,
    at INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    heating INTEGER NOT NULL,
    radiators TEXT NOT NULL,
    expected INTEGER NOT NULL,
    measured INTEGER,
    result TEXT NOT NULL,
    reason TEXT,
    PRIMARY KEY (series_id, at, attempt)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS energy_source (
    id INTEGER PRIMARY KEY,
    entity_id TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS energy_index (
    source_id INTEGER NOT NULL,
    at INTEGER NOT NULL,
    wh INTEGER NOT NULL,
    PRIMARY KEY (source_id, at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS power_step (
    at INTEGER PRIMARY KEY,
    before INTEGER NOT NULL,
    after INTEGER NOT NULL
) WITHOUT ROWID;
"""


def _to_int(value: float | None, scale: int) -> int | None:
    return None if value is None else round(value * scale)


def _to_float(value: float | None, scale: int) -> float | None:
    return None if value is None else value / scale


def _state(row: tuple) -> RegulationState:
    target, heating, status, reason = row
    return RegulationState(target / 100, bool(heating), status, reason)


class HistoryStore:
    def __init__(self, path: str | Path) -> None:
        self._lock = threading.Lock()
        self._path = Path(path)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def export_copy(self, dest: str | Path) -> None:
        """Copie cohérente et autonome de la base, journal WAL compris (spec
        013). Une connexion de lecture dédiée évite de prendre le verrou : les
        écritures de l'historique continuent pendant la copie."""
        source = sqlite3.connect(f"{self._path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            target = sqlite3.connect(str(dest))
            try:
                source.backup(target)
                target.execute("PRAGMA journal_mode=DELETE")
            finally:
                target.close()
        finally:
            source.close()

    # --- Séries (research R4) ---

    def find_active_series(self, room_id: str, area_created_at: str) -> int | None:
        """Série active de cette vie de pièce, sans en créer."""
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM series WHERE room_id = ? AND area_created_at = ?"
                " AND deleted_at IS NULL",
                (room_id, area_created_at),
            ).fetchone()
        return row[0] if row else None

    def active_series(self, room_id: str, area_created_at: str, now: int) -> int:
        """Série active de la pièce ; une série d'une vie antérieure
        (autre `area_created_at`) est détachée et une nouvelle est créée."""
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT id, area_created_at FROM series"
                " WHERE room_id = ? AND deleted_at IS NULL",
                (room_id,),
            ).fetchone()
            if row is not None:
                if row[1] == area_created_at:
                    return row[0]
                self._conn.execute(
                    "UPDATE series SET deleted_at = ? WHERE id = ?", (now, row[0])
                )
            cursor = self._conn.execute(
                "INSERT INTO series (room_id, area_created_at, created_at)"
                " VALUES (?, ?, ?)",
                (room_id, area_created_at, now),
            )
            return cursor.lastrowid

    def detach_missing(self, existing: dict[str, str], now: int) -> list[str]:
        """Détache les séries actives dont la zone n'existe plus ou a été
        recréée (`existing` : `room_id → area_created_at`). Aucune ligne
        n'est effacée (FR-006, FR-014). Retourne les `room_id` détachés."""
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT id, room_id, area_created_at FROM series WHERE deleted_at IS NULL"
            ).fetchall()
            detached = [
                (series_id, room_id)
                for series_id, room_id, created in rows
                if existing.get(room_id) != created
            ]
            self._conn.executemany(
                "UPDATE series SET deleted_at = ? WHERE id = ?",
                [(now, series_id) for series_id, _ in detached],
            )
        return [room_id for _, room_id in detached]

    # --- Écriture ---

    def write_measurement(self, series_id: int, point: MeasurementPoint) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO measurements VALUES (?, ?, ?, ?, ?)",
                (
                    series_id,
                    point.start,
                    point.duration,
                    _to_int(point.temperature, 100),
                    _to_int(point.humidity, 10),
                ),
            )

    def write_regulation(self, series_id: int, at: int, state: RegulationState) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO regulation VALUES (?, ?, ?, ?, ?, ?)",
                (
                    series_id,
                    at,
                    round(state.target * 100),
                    int(state.heating),
                    state.status,
                    state.reason,
                ),
            )

    def last_regulation(self, series_id: int) -> RegulationState | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT target, heating, status, reason FROM regulation"
                " WHERE series_id = ? ORDER BY at DESC LIMIT 1",
                (series_id,),
            ).fetchone()
        return _state(row) if row else None

    # --- Lecture (research R6) ---

    def max_duration(self, series_id: int, start: int, end: int) -> int | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(duration) FROM measurements"
                " WHERE series_id = ? AND start >= ? AND start < ?",
                (series_id, start, end),
            ).fetchone()
        return row[0]

    def read_measurements(
        self, series_id: int, start: int, end: int, bucket: int
    ) -> dict[int, tuple[float | None, float | None]]:
        """Cases `{début de case: (temp, hum)}` : moyenne des points qui y
        commencent, pondérée par leur durée ; `None` si aucune valeur."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT start - (start % :bucket) AS case_start,
                       SUM(temperature * duration) * 1.0
                         / SUM(CASE WHEN temperature IS NOT NULL THEN duration END),
                       SUM(humidity * duration) * 1.0
                         / SUM(CASE WHEN humidity IS NOT NULL THEN duration END)
                FROM measurements
                WHERE series_id = :series AND start >= :start AND start < :end
                GROUP BY case_start
                """,
                {"bucket": bucket, "series": series_id, "start": start, "end": end},
            ).fetchall()
        return {
            case_start: (_to_float(temperature, 100), _to_float(humidity, 10))
            for case_start, temperature, humidity in rows
        }

    # --- Température extérieure (spec 013, research R1) ---

    def write_outdoor(self, point: MeasurementPoint) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO outdoor VALUES (?, ?, ?)",
                (point.start, point.duration, _to_int(point.temperature, 100)),
            )

    def read_outdoor(self, start: int, end: int, bucket: int) -> dict[int, float | None]:
        """Cases `{début de case: temp}` : moyenne des points qui y
        commencent, pondérée par leur durée ; `None` si aucune valeur."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT start - (start % :bucket) AS case_start,
                       SUM(temperature * duration) * 1.0
                         / SUM(CASE WHEN temperature IS NOT NULL THEN duration END)
                FROM outdoor
                WHERE start >= :start AND start < :end
                GROUP BY case_start
                """,
                {"bucket": bucket, "start": start, "end": end},
            ).fetchall()
        return {case_start: _to_float(temperature, 100) for case_start, temperature in rows}

    # --- Quota d'émission radio du dongle (spec 015, research R3) ---

    def write_radio_quota(
        self, at: int, remaining_ms: int, sent_frames: int, discarded_frames: int
    ) -> None:
        """Relevé d'une minute : compteurs bruts du dongle (les trames par
        minute sont calculées à la lecture)."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO radio_quota VALUES (?, ?, ?, ?)",
                (at, remaining_ms, sent_frames, discarded_frames),
            )

    def read_radio_quota(self, start: int, end: int) -> list[tuple[int, int, int, int]]:
        """Relevés de `[start, end)`, par minute croissante."""
        with self._lock:
            return self._conn.execute(
                "SELECT at, remaining_ms, sent_frames, discarded_frames"
                " FROM radio_quota WHERE at >= ? AND at < ? ORDER BY at",
                (start, end),
            ).fetchall()

    def read_regulation(
        self, series_id: int, start: int, end: int
    ) -> list[tuple[int, RegulationState]]:
        """Changements de `[start, end)`, précédés du dernier état
        antérieur à `start`, ramené à `start`."""
        with self._lock:
            before = self._conn.execute(
                "SELECT target, heating, status, reason FROM regulation"
                " WHERE series_id = ? AND at < ? ORDER BY at DESC LIMIT 1",
                (series_id, start),
            ).fetchone()
            rows = self._conn.execute(
                "SELECT at, target, heating, status, reason FROM regulation"
                " WHERE series_id = ? AND at >= ? AND at < ? ORDER BY at",
                (series_id, start, end),
            ).fetchall()
        changes = [(row[0], _state(row[1:])) for row in rows]
        if before is not None and not (changes and changes[0][0] == start):
            changes.insert(0, (start, _state(before)))
        return changes

    # --- Arrêt anticipé (spec 016, research R8) ---

    def write_regulation_mode(
        self, series_id: int, at: int, requested: str, effective: str, reason: str | None
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO regulation_mode VALUES (?, ?, ?, ?, ?)",
                (series_id, at, requested, effective, reason),
            )

    def last_regulation_mode(
        self, series_id: int
    ) -> tuple[int, str, str, str | None] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT at, requested, effective, reason FROM regulation_mode"
                " WHERE series_id = ? ORDER BY at DESC LIMIT 1",
                (series_id,),
            ).fetchone()
        return tuple(row) if row else None

    def read_regulation_modes(
        self, series_id: int, start: int, end: int
    ) -> list[tuple[int, str, str, str | None]]:
        """Changements de `[start, end)`, précédés de la dernière ligne
        antérieure à `start` (à son instant réel)."""
        with self._lock:
            before = self._conn.execute(
                "SELECT at, requested, effective, reason FROM regulation_mode"
                " WHERE series_id = ? AND at < ? ORDER BY at DESC LIMIT 1",
                (series_id, start),
            ).fetchone()
            rows = self._conn.execute(
                "SELECT at, requested, effective, reason FROM regulation_mode"
                " WHERE series_id = ? AND at >= ? AND at < ? ORDER BY at",
                (series_id, start, end),
            ).fetchall()
        return [tuple(row) for row in ([before] if before else []) + rows]

    def write_forecast(
        self, series_id: int, at: int, kind: str, predicted_peak: float, latent: float
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO forecast VALUES (?, ?, ?, ?, ?)",
                (series_id, at, kind, round(predicted_peak * 100), round(latent * 1000)),
            )

    def read_forecasts(
        self, series_id: int, start: int, end: int
    ) -> list[tuple[int, str, float, float]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT at, kind, predicted_peak, latent FROM forecast"
                " WHERE series_id = ? AND at >= ? AND at < ? ORDER BY at, kind",
                (series_id, start, end),
            ).fetchall()
        return [(at, kind, peak / 100, latent / 1000) for at, kind, peak, latent in rows]

    # --- Émissions radio (spec 017, research R10) ---

    def write_emission(
        self,
        radiator_id: int,
        requested_at: int,
        at: int | None,
        heating: bool,
        nature: str,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO emission VALUES (?, ?, ?, ?, ?)",
                (radiator_id, requested_at, at, int(heating), nature),
            )

    def read_emissions(
        self,
        radiator_ids: Sequence[int],
        start: int,
        end: int,
        nature: str | None = None,
    ) -> list[tuple[int, int, int | None, bool, str]]:
        """`(radiateur, demandé à, émis à | None, chauffe, nature)` des ordres
        demandés sur `[start, end)`, triés par heure de demande."""
        ids = [int(i) for i in radiator_ids]
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        query = (
            "SELECT radiator_id, requested_at, at, heating, nature FROM emission"
            f" WHERE radiator_id IN ({marks}) AND requested_at >= ? AND requested_at < ?"
        )
        params: list = [*ids, start, end]
        if nature is not None:
            query += " AND nature = ?"
            params.append(nature)
        with self._lock:
            rows = self._conn.execute(query + " ORDER BY requested_at", params).fetchall()
        return [(r, q, a, bool(h), n) for r, q, a, h, n in rows]

    # --- Ordres vérifiés au compteur (spec 018, research R7) ---

    def write_order_check(self, series_id: int, row: OrderCheckRow) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO order_check VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    series_id,
                    row.at,
                    row.attempt,
                    int(row.heating),
                    ",".join(row.radiators),
                    row.expected,
                    row.measured,
                    row.result,
                    row.reason,
                ),
            )

    def read_order_checks(self, series_id: int, start: int, end: int) -> list[OrderCheckRow]:
        """Verdicts de `[start, end)`, par instant croissant."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT at, attempt, heating, radiators, expected, measured, result, reason"
                " FROM order_check WHERE series_id = ? AND at >= ? AND at < ?"
                " ORDER BY at, attempt",
                (series_id, start, end),
            ).fetchall()
        return [
            OrderCheckRow(at, attempt, bool(heating), tuple(ids.split(",")), *rest)
            for at, attempt, heating, ids, *rest in rows
        ]

    # --- Consommation (spec 019) ---

    def write_energy_index(self, at: int, values: dict[str, float]) -> None:
        """Index cumulés (Wh) relevés au même instant, par capteur."""
        with self._lock, self._conn:
            for entity_id, wh in values.items():
                self._conn.execute(
                    "INSERT OR IGNORE INTO energy_source (entity_id) VALUES (?)", (entity_id,)
                )
                self._conn.execute(
                    "INSERT OR REPLACE INTO energy_index"
                    " SELECT id, ?, ? FROM energy_source WHERE entity_id = ?",
                    (at, round(wh), entity_id),
                )

    def read_energy_index(self, entity_id: str, start: int, end: int) -> list[tuple[int, int]]:
        """Relevés `(instant, Wh)` de `[start, end]`, avec le dernier d'avant
        et le premier d'après pour encadrer la période."""
        with self._lock:
            source = self._conn.execute(
                "SELECT id FROM energy_source WHERE entity_id = ?", (entity_id,)
            ).fetchone()
            if source is None:
                return []
            query = "SELECT at, wh FROM energy_index WHERE source_id = ? AND "
            before = self._conn.execute(
                query + "at < ? ORDER BY at DESC LIMIT 1", (*source, start)
            ).fetchall()
            inside = self._conn.execute(
                query + "at >= ? AND at <= ? ORDER BY at", (*source, start, end)
            ).fetchall()
            after = self._conn.execute(
                query + "at > ? ORDER BY at LIMIT 1", (*source, end)
            ).fetchall()
        return before + inside + after

    def first_energy_index(self, entity_ids: Sequence[str]) -> int | None:
        """Instant du plus ancien relevé des capteurs donnés."""
        with self._lock:
            firsts = [
                self._conn.execute(
                    "SELECT MIN(at) FROM energy_index WHERE source_id ="
                    " (SELECT id FROM energy_source WHERE entity_id = ?)",
                    (entity_id,),
                ).fetchone()[0]
                for entity_id in entity_ids
            ]
        return min((at for at in firsts if at is not None), default=None)

    def write_power_step(self, step: PowerStep) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO power_step VALUES (?, ?, ?)",
                tuple(round(value) for value in step),
            )

    def read_power_steps(self, start: int, end: int) -> list[PowerStep]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT at, before, after FROM power_step"
                " WHERE at >= ? AND at < ? ORDER BY at",
                (start, end),
            ).fetchall()
        return [PowerStep(*row) for row in rows]

    def read_temperatures(
        self, series_id: int | None, start: int, end: int
    ) -> list[tuple[int, int, float]]:
        """`(début, durée, °C)` d'une pièce, ou de l'extérieur (`None`)."""
        if series_id is None:
            query, params = "SELECT start, duration, temperature FROM outdoor WHERE", ()
        else:
            query = "SELECT start, duration, temperature FROM measurements WHERE series_id = ? AND"
            params = (series_id,)
        with self._lock:
            rows = self._conn.execute(
                query + " start >= ? AND start < ? AND temperature IS NOT NULL ORDER BY start",
                (*params, start, end),
            ).fetchall()
        return [(at, duration, value / 100) for at, duration, value in rows]

    def read_cycle_inputs(
        self,
        series_id: int,
        start: int,
        end: int,
        radiator_ids: Sequence[int] = (),
    ) -> CycleInputs:
        """Entrées de l'apprentissage sur `[start, end)` : mesures brutes,
        changements de régulation (précédés de l'état antérieur ramené à
        `start`), trames jetées cumulées du dongle et ordres de changement
        d'état émis vers les radiateurs donnés."""
        with self._lock:
            measurements = self._conn.execute(
                "SELECT start, duration, temperature FROM measurements"
                " WHERE series_id = ? AND start >= ? AND start < ? ORDER BY start",
                (series_id, start, end),
            ).fetchall()
            radio = self._conn.execute(
                "SELECT at, discarded_frames FROM radio_quota"
                " WHERE at >= ? AND at < ? ORDER BY at",
                (start, end),
            ).fetchall()
        regulation = [
            RegulationRow(at, state.target, state.heating, state.status, state.reason)
            for at, state in self.read_regulation(series_id, start, end)
        ]
        return CycleInputs(
            measurements=[(s, d, _to_float(t, 100)) for s, d, t in measurements],
            regulation=regulation,
            radio=[(at, count) for at, count in radio],
            emissions=[
                Emission(at, requested, heating)
                for _, requested, at, heating, _ in self.read_emissions(
                    radiator_ids, start, end, nature="order"
                )
            ],
            unfollowed=[
                (row.at, row.heating)
                for row in self.read_order_checks(series_id, start, end)
                if row.attempt == 1 and row.result in FAILURES
            ],
        )
