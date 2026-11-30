"""Quota d'émission radio du dongle : relevé par minute, état courant et
historique (spec 015, research R2 à R8).

Le dongle ne peut émettre que 36 s par heure sur la fréquence des
radiateurs et jette sans prévenir les trames au-delà (docs/rfplayer-x2d.md,
« Quota radio du dongle »). Chaque minute, à la seconde 30 (décalée du
relevé des pièces), le `QuotaMonitor` lit le quota restant et les compteurs
de trames émises et jetées (`STATUS`, sans émission radio), garde l'état
courant pour le panneau, l'écrit dans la base d'historique et émet
`heatwise_radio_quota_updated`.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import logging
import math
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_utc_time_change
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    EVENT_RADIO_QUOTA_UPDATED,
    HISTORY_PERIOD_STEPS,
    HISTORY_PERIODS,
    QUOTA_CAPACITY_MS,
)
from .history import grid_bounds
from .history_recorder import HistoryUnavailableError, get_history_recorder
from .history_store import HistoryStore
from .rfplayer_client import (
    ORDER_COST_MS,
    QUOTA_REFILL_MS_PER_S,
    QuotaStatus,
    RFPlayerClient,
)

_LOGGER = logging.getLogger(__name__)

# Seconde du relevé dans chaque minute (le relevé des pièces est à 0).
POLL_SECOND = 30
# Au-delà, l'état courant est « indisponible » : deux lectures manquées
# (research R7).
STALE_SECONDS = 150
# Périodes proposées par le panneau (FR-011).
QUOTA_PERIODS = ("24h", "7d")

StoreGetter = Callable[[], HistoryStore | None]


def get_quota_monitor(hass: HomeAssistant) -> QuotaMonitor | None:
    return hass.data.get(DOMAIN, {}).get("radio_quota")


def _iso(ts: int | float) -> str:
    return dt_util.utc_from_timestamp(ts).isoformat()


def _recorder_store(hass: HomeAssistant) -> StoreGetter:
    def _get() -> HistoryStore | None:
        recorder = get_history_recorder(hass)
        return None if recorder is None else recorder.store

    return _get


class QuotaMonitor:
    def __init__(
        self,
        hass: HomeAssistant,
        client: RFPlayerClient | None,
        *,
        store_getter: StoreGetter | None = None,
    ) -> None:
        self.hass = hass
        self.client = client
        self._store_getter = store_getter or _recorder_store(hass)
        self._last: tuple[float, QuotaStatus] | None = None
        self._unsub: Callable[[], None] | None = None

    async def async_start(self) -> None:
        if self.client is None:
            return
        self._unsub = async_track_utc_time_change(
            self.hass, self._async_on_tick, second=POLL_SECOND
        )

    async def async_stop(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    async def _async_on_tick(self, _now: datetime) -> None:
        await self.async_poll()

    async def async_poll(self) -> None:
        """Un relevé : lecture, état courant, base, événement."""
        if self.client is None:
            return
        status = await self.client.async_read_quota()
        now = dt_util.utcnow().timestamp()
        if status is not None:
            self._last = (now, status)
            await self._async_write(int(now) - int(now) % 60, status)
        self.hass.bus.async_fire(EVENT_RADIO_QUOTA_UPDATED, self.state())

    async def _async_write(self, at: int, status: QuotaStatus) -> None:
        store = self._store_getter()
        if store is None:
            return
        try:
            await self.hass.async_add_executor_job(
                store.write_radio_quota,
                at,
                round(status.remaining_ms),
                status.sent_frames,
                status.discarded_frames,
            )
        except Exception:  # noqa: BLE001 — l'historique ne bloque jamais Heatwise
            _LOGGER.exception("Écriture du relevé de quota radio impossible")

    def state(self) -> dict[str, Any]:
        """État courant (contracts/websocket-api.md)."""
        now = dt_util.utcnow().timestamp()
        fresh = self._last is not None and now - self._last[0] <= STALE_SECONDS
        remaining = self._last[1].remaining_ms if fresh else None
        return {
            "available": fresh,
            "read_at": None if self._last is None else _iso(self._last[0]),
            "remaining_ms": None if remaining is None else round(remaining),
            "capacity_ms": QUOTA_CAPACITY_MS,
            "order_cost_ms": round(ORDER_COST_MS),
            "pending_orders": 0 if self.client is None else self.client.pending_orders,
            "wait_seconds": (
                None
                if remaining is None
                else math.ceil(max(0.0, ORDER_COST_MS - remaining) / QUOTA_REFILL_MS_PER_S)
            ),
        }

    # --- Historique (US2) ---

    async def async_get_history(self, period: str) -> dict[str, Any]:
        store = self._store_getter()
        if store is None:
            raise HistoryUnavailableError
        period_seconds = int(HISTORY_PERIODS[period].total_seconds())
        bucket = HISTORY_PERIOD_STEPS[period]
        now = int(dt_util.utcnow().timestamp())
        start, end = grid_bounds(now, period_seconds, bucket)
        try:
            # Une minute de plus avant `start` : delta de la première case.
            rows = await self.hass.async_add_executor_job(
                store.read_radio_quota, start - 60, end
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("Lecture de l'historique du quota radio impossible")
            raise HistoryUnavailableError from err
        remaining, sent, discarded = quota_series(rows, start, end, bucket)
        return {
            "period": period,
            "start": _iso(start),
            "end": _iso(end),
            "bucket_seconds": bucket,
            "remaining_ms": remaining,
            "sent": sent,
            "discarded": discarded,
        }


def quota_series(
    rows: list[tuple[int, int, int, int]], start: int, end: int, bucket: int
) -> tuple[list[int | None], list[int | None], list[int | None]]:
    """Grille `[start, end)` par cases de `bucket` secondes : quota restant
    minimum, trames émises et jetées sommées (research R4, R5).

    Trames d'une minute = écart avec le relevé de la minute précédente ; un
    compteur qui baisse (dongle redémarré) compte depuis zéro ; après un
    trou, la première minute n'a pas d'écart. Case sans relevé : `None`.
    """
    cases: dict[int, list[int | None]] = {}
    previous: tuple[int, int, int, int] | None = None
    for row in rows:
        at, remaining, sent_total, discarded_total = row
        if previous is not None and at - previous[0] == 60:
            sent = sent_total - previous[2] if sent_total >= previous[2] else sent_total
            discarded = (
                discarded_total - previous[3]
                if discarded_total >= previous[3]
                else discarded_total
            )
        else:
            sent = discarded = None
        previous = row
        if not start <= at < end:
            continue
        case = cases.setdefault(at - at % bucket, [remaining, None, None])
        case[0] = min(case[0], remaining)
        if sent is not None:
            case[1] = (case[1] or 0) + sent
            case[2] = (case[2] or 0) + discarded

    grid = [cases.get(case_start) for case_start in range(start, end, bucket)]
    return (
        [None if c is None else c[0] for c in grid],
        [None if c is None else c[1] for c in grid],
        [None if c is None else c[2] for c in grid],
    )
