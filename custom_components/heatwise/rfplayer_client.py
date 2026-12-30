"""Connexion série asynchrone au dongle RFPlayer.

Ce module s'occupe uniquement de l'E/S (connexion série via
`serialx`, qui remplace `pyserial-asyncio` dans Home Assistant) ; l'encodage des commandes reste dans `x2d_protocol.py`
(pur, sans E/S, cf. `docs/rfplayer-x2d.md`). Le protocole X2D n'a aucun
accusé de réception : une écriture réussie prouve seulement que l'ordre a
été remis au dongle, pas que le radiateur l'a reçu — la confirmation reste
visuelle (voyants du récepteur), cf. `research.md` de la spec 003
(« Disponibilité du dongle »).
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import logging
import time

import serialx

from . import x2d_protocol

_LOGGER = logging.getLogger(__name__)

BAUDRATE = 115200
IO_TIMEOUT = 5  # secondes
# Une commande reçue pendant une émission la coupe (constaté le 2026-11-30 :
# éclair rouge court, radiateur sans réaction) : deux commandes radio sont
# espacées d'au moins ce délai (verrou FIFO de `_async_write`).
TRANSMIT_SECONDS = 3.0

# Quota d'émission du dongle (cf. docs/rfplayer-x2d.md, « Quota radio ») :
# sur 868,35 MHz, 1 % du temps, soit 36 s d'émission par heure, rechargé
# d'environ 10 ms par seconde. Quota épuisé : le dongle JETTE les trames
# sans erreur sur la liaison série (un ordre partiel ne fait rien).
QUOTA_REFILL_MS_PER_S = 10.0
# Coût d'un ordre X2DGAS (3 trames × BURST) : mesuré ≈ 2,2 s en BURST 3 ;
# estimé ≈ 0,75 s en BURST 1, arrondi avec de la marge.
ORDER_COST_MS = 1000.0
# Coût d'une association (une trame × BURST), avec de la marge.
ASSOC_COST_MS = 500.0
# Attente du quota restant demandé au dongle (`STATUS`).
STATUS_TIMEOUT = 3.0
STATUS_FREQUENCY = "868350Khz"
# Marge ajoutée à l'attente de recharge avant de relire le quota.
QUOTA_RETRY_MARGIN = 1.0


@dataclass(frozen=True)
class QuotaStatus:
    """Réponse à `STATUS` pour la fréquence des radiateurs (868,35 MHz) :
    quota d'émission restant et compteurs cumulés du dongle (spec 015)."""

    remaining_ms: float
    sent_frames: int
    discarded_frames: int


class RFPlayerUnreachable(Exception):
    """Levée quand une commande n'a pas pu être remise au dongle."""


class RFPlayerQuotaExceeded(Exception):
    """Levée quand une association ne peut pas partir tout de suite : le
    quota d'émission du dongle est épuisé. `wait` : secondes à attendre."""

    def __init__(self, wait: float) -> None:
        super().__init__(f"quota d'émission épuisé, réessayer dans {wait:.0f} s")
        self.wait = wait


@dataclass(frozen=True)
class EmissionEvent:
    """Émission effective d'un ordre de chauffe, ou son abandon (spec 017,
    contracts/radio-emission.md). Instants en secondes epoch."""

    transmitter_id: int
    heating: bool
    nature: str  # "order" | "resend" | "repeat" | "manual" | "retry"
    requested_at: float
    at: float | None  # None = ordre abandonné sans avoir été émis


class RFPlayerClient:
    """Connexion série asynchrone à un dongle RFPlayer.

    Se reconnecte paresseusement : `async_send` (ré)ouvre la connexion si
    besoin avant d'écrire. La construction et `async_connect()` ne lèvent
    jamais d'exception (le dongle peut être absent au démarrage de Home
    Assistant, cf. `research.md`) ; seule une commande qui échoue lève
    `RFPlayerUnreachable`.

    Les ordres aux radiateurs passent par une file unique réglée sur le
    quota d'émission du dongle (`async_send_to`).
    """

    def __init__(self, port: str) -> None:
        self._port = port
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task | None = None
        self._send_lock = asyncio.Lock()
        self._next_send_at = 0.0
        self._status_waiter: asyncio.Future[QuotaStatus] | None = None
        # Lecture `STATUS` en cours, partagée (single-flight, spec 015 R1).
        self._status_read: asyncio.Task[QuotaStatus | None] | None = None
        # File unique : clé (identité, "heat" | "dissoc") -> (commande,
        # prioritaire). L'ordre d'insertion est l'ordre d'arrivée.
        self._queue: dict[
            tuple[int, str], tuple[str, bool, tuple[bool, str, float] | None]
        ] = {}
        # Spec 017 : appelé à chaque émission effective d'un ordre de chauffe
        # ou à son abandon ; sans E/S, ses exceptions sont journalisées.
        self.on_emission: Callable[[EmissionEvent], None] | None = None
        self._flush_task: asyncio.Task | None = None
        # Dernier ordre de chauffe émis par identité : un ordre identique
        # est un renvoi (non prioritaire), un ordre différent un changement.
        self._last_heat: dict[int, str] = {}

    async def async_connect(self) -> None:
        """Tente d'ouvrir la connexion. Échec journalisé, jamais levé :
        la reconnexion sera retentée à la prochaine commande envoyée."""
        try:
            await self._async_ensure_open()
        except RFPlayerUnreachable:
            _LOGGER.warning("Dongle RFPlayer injoignable sur %s", self._port)

    async def async_close(self) -> None:
        """Ferme la connexion et abandonne les ordres en attente (arrêt
        de l'intégration : le démarrage suivant arrête tous les
        radiateurs, et les renvois périodiques rattrapent le reste)."""
        task, self._flush_task = self._flush_task, None
        self._queue.clear()
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await self._async_disconnect()

    async def _async_disconnect(self) -> None:
        writer, self._writer = self._writer, None
        self._reader = None
        task, self._reader_task = self._reader_task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:  # pragma: no cover - fermeture best-effort
                pass

    async def _async_ensure_open(self) -> asyncio.StreamWriter:
        if self._writer is None or self._writer.is_closing():
            try:
                async with asyncio.timeout(IO_TIMEOUT):
                    self._reader, self._writer = await serialx.open_serial_connection(
                        url=self._port, baudrate=BAUDRATE
                    )
                    # Le répéteur, actif par défaut au démarrage du dongle,
                    # réémet ce qu'il capte et consomme le quota d'émission.
                    self._writer.write(b"ZIA++REPEATER OFF\r")
                    await self._writer.drain()
            except (OSError, serialx.SerialException, asyncio.TimeoutError) as err:
                self._reader = None
                self._writer = None
                raise RFPlayerUnreachable(str(err)) from err
            if self._reader is not None:
                self._reader_task = asyncio.get_running_loop().create_task(
                    self._async_read_replies(self._reader)
                )
        return self._writer

    async def _async_read_replies(self, reader: asyncio.StreamReader) -> None:
        """Lit en continu ce que renvoie le dongle : sans lecture, ses
        réponses s'accumulent dans les tampons. Journalisé pour le
        diagnostic ; une erreur du dongle (`ERROR`) est un avertissement.
        Repère aussi le quota restant dans la réponse à `STATUS`."""
        buffer = b""
        in_frequency = False
        try:
            while True:
                chunk = await reader.read(1024)
                if not chunk:
                    return
                buffer += chunk.replace(b"\n", b"\r")
                *lines, buffer = buffer.split(b"\r")
                for line in lines:
                    text = line.decode(errors="replace").strip()
                    if not text:
                        continue
                    if "ERROR" in text.upper():
                        _LOGGER.warning("Réponse du dongle RFPlayer : %s", text)
                    else:
                        _LOGGER.debug("Réponse du dongle RFPlayer : %s", text)
                    if text.startswith("Frequency:"):
                        in_frequency = STATUS_FREQUENCY in text
                    elif in_frequency and "remainDC:" in text:
                        in_frequency = False
                        self._resolve_status(text)
        except (OSError, serialx.SerialException) as err:
            _LOGGER.debug("Lecture du dongle RFPlayer interrompue : %s", err)

    def _resolve_status(self, text: str) -> None:
        waiter = self._status_waiter
        if waiter is None or waiter.done():
            return
        try:
            waiter.set_result(
                QuotaStatus(
                    remaining_ms=float(_field(text, "remainDC").removesuffix("ms")),
                    sent_frames=int(_field(text, "sentFrames")),
                    discarded_frames=int(_field(text, "discFrames")),
                )
            )
        except (IndexError, ValueError):
            _LOGGER.debug("Quota du dongle illisible : %s", text)

    async def _async_write(self, command: str, *, radio: bool) -> None:
        # Chaque appelant attend son tour (asyncio.Lock sert dans l'ordre
        # d'arrivée) puis, pour une commande radio, la fin de l'émission
        # précédente.
        async with self._send_lock:
            loop = asyncio.get_running_loop()
            if radio:
                delay = self._next_send_at - loop.time()
                if delay > 0:
                    await asyncio.sleep(delay)
            writer = await self._async_ensure_open()
            _LOGGER.debug("Commande envoyée au dongle RFPlayer : %s", command)
            try:
                async with asyncio.timeout(IO_TIMEOUT):
                    writer.write(f"{command}\r".encode())
                    await writer.drain()
            except (OSError, serialx.SerialException, asyncio.TimeoutError) as err:
                await self._async_disconnect()
                raise RFPlayerUnreachable(str(err)) from err
            if radio:
                self._next_send_at = loop.time() + TRANSMIT_SECONDS

    async def async_send(self, command: str) -> None:
        """Envoie une commande brute (déjà préfixée `ZIA++`, cf.
        `x2d_protocol.py`) au dongle, sans passer par la file.

        Lève `RFPlayerUnreachable` si la connexion ne peut pas être
        (ré)ouverte ou si l'écriture échoue.
        """
        await self._async_write(command, radio=True)

    @property
    def pending_orders(self) -> int:
        """Nombre d'ordres en attente de quota dans la file d'envoi."""
        return len(self._queue)

    async def async_read_quota(self) -> QuotaStatus | None:
        """Quota restant et compteurs de trames sur 868,35 MHz, lus dans la
        réponse à `STATUS` (sans émission radio). `None` si le dongle ne
        répond pas à temps. Une lecture déjà en cours est partagée au lieu
        d'en lancer une seconde (spec 015, research R1)."""
        read = self._status_read
        if read is None or read.done():
            read = asyncio.get_running_loop().create_task(self._async_status())
            self._status_read = read
        return await asyncio.shield(read)

    async def _async_status(self) -> QuotaStatus | None:
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[QuotaStatus] = loop.create_future()
        self._status_waiter = waiter
        try:
            await self._async_write("ZIA++STATUS", radio=False)
            if self._reader is None:
                return None
            async with asyncio.timeout(STATUS_TIMEOUT):
                return await waiter
        except (RFPlayerUnreachable, TimeoutError):
            return None
        finally:
            if self._status_waiter is waiter:
                self._status_waiter = None

    async def async_remaining_quota_ms(self) -> float | None:
        """Quota d'émission restant sur 868,35 MHz (ms) ; `None` si le
        dongle ne répond pas à temps : l'appelant envoie alors sans
        vérifier."""
        status = await self.async_read_quota()
        return None if status is None else status.remaining_ms

    def _emit(self, transmitter_id: int, meta: tuple[bool, str, float], at: float | None) -> None:
        if self.on_emission is None:
            return
        heating, nature, requested_at = meta
        try:
            self.on_emission(EmissionEvent(transmitter_id, heating, nature, requested_at, at))
        except Exception:  # noqa: BLE001 — l'historique ne bloque jamais la radio
            _LOGGER.exception("Enregistrement d'une émission radio impossible")

    async def async_send_to(
        self,
        transmitter_id: int,
        command: str,
        *,
        kind: str = "heat",
        meta: tuple[bool, str, float] | None = None,
    ) -> float:
        """Envoie une commande destinée à un radiateur en respectant le
        quota d'émission du dongle.

        `kind` : « heat » (ordre de chauffe), « dissoc » ou « assoc ».

        File vide et quota suffisant : la commande part aussitôt
        (`RFPlayerUnreachable` propagée) et la fonction renvoie 0. Sinon
        elle attend dans la file et la fonction renvoie le délai estimé, en
        secondes ; un échec au moment de l'envoi est journalisé. Un ordre
        de chauffe remplace l'ordre de chauffe déjà en attente pour ce
        radiateur (seul le dernier état demandé part). Les changements
        d'état passent avant les renvois (ordre identique au dernier émis) ;
        les commandes d'un même radiateur restent dans leur ordre d'arrivée.

        Une association part tout de suite (le récepteur l'attend au moment
        où l'utilisateur la demande) et rend caducs les ordres en attente
        pour ce radiateur ; quota insuffisant : `RFPlayerQuotaExceeded`.
        """
        if kind == "assoc":
            for key in [k for k in self._queue if k[0] == transmitter_id]:
                dropped = self._queue.pop(key)[2]
                if dropped is not None:
                    self._emit(transmitter_id, dropped, None)
            self._last_heat.pop(transmitter_id, None)
            remaining = await self.async_remaining_quota_ms()
            if remaining is not None and remaining < ASSOC_COST_MS:
                raise RFPlayerQuotaExceeded(_refill_seconds(ASSOC_COST_MS - remaining))
            await self.async_send(command)
            return 0.0

        priority = kind != "heat" or command != self._last_heat.get(transmitter_id)
        remaining: float | None = None
        if not self._queue:
            remaining = await self.async_remaining_quota_ms()
            if remaining is None or remaining >= ORDER_COST_MS:
                await self._async_send_order(transmitter_id, command, kind, meta)
                return 0.0

        key = (transmitter_id, kind)
        if key in self._queue:
            was_command, was_priority, was_meta = self._queue[key]
            if was_meta is not None and was_command == command:
                meta = was_meta  # même ordre : la première demande fait foi
            elif was_meta is not None:
                self._emit(transmitter_id, was_meta, None)
            self._queue[key] = (command, priority or was_priority, meta)
        else:
            self._queue[key] = (command, priority, meta)
        _LOGGER.debug(
            "Commande en attente (quota d'émission du dongle) pour l'identité %s : %s",
            transmitter_id,
            command,
        )
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.get_running_loop().create_task(self._async_flush())
        position = list(self._queue).index(key)
        deficit = 0.0 if remaining is None else max(0.0, ORDER_COST_MS - remaining)
        return _refill_seconds(deficit + position * ORDER_COST_MS)

    async def _async_send_order(
        self,
        transmitter_id: int,
        command: str,
        kind: str,
        meta: tuple[bool, str, float] | None = None,
    ) -> None:
        await self.async_send(command)
        if kind == "heat":
            self._last_heat[transmitter_id] = command
        if meta is not None:
            self._emit(transmitter_id, meta, time.time())

    def _next_key(self) -> tuple[int, str]:
        """Premier changement d'état qui n'a pas, devant lui, une commande
        du même radiateur ; à défaut, la plus ancienne commande."""
        seen: set[int] = set()
        for key, (_, priority, _meta) in self._queue.items():
            if priority and key[0] not in seen:
                return key
            seen.add(key[0])
        return next(iter(self._queue))

    async def _async_flush(self) -> None:
        while self._queue:
            remaining = await self.async_remaining_quota_ms()
            if remaining is not None and remaining < ORDER_COST_MS:
                await asyncio.sleep(_refill_seconds(ORDER_COST_MS - remaining) + QUOTA_RETRY_MARGIN)
                continue
            key = self._next_key()
            command, _, meta = self._queue.pop(key)
            try:
                await self._async_send_order(key[0], command, key[1], meta)
            except RFPlayerUnreachable:
                if meta is not None:
                    self._emit(key[0], meta, None)
                _LOGGER.warning(
                    "Dongle injoignable : commande en attente non envoyée à "
                    "l'identité %s : %s",
                    key[0],
                    command,
                )
            if remaining is None:
                # Quota inconnu : on suppose qu'il était juste suffisant.
                await asyncio.sleep(_refill_seconds(ORDER_COST_MS))
        self._flush_task = None

    async def async_pair(self, transmitter_id: int) -> float:
        """Associe le dongle (voie TH) au radiateur portant cette identité
        radio (FR-005). `RFPlayerQuotaExceeded` si le quota est épuisé."""
        return await self.async_send_to(
            transmitter_id, x2d_protocol.encode_assoc(transmitter_id), kind="assoc"
        )

    async def async_unpair(self, transmitter_id: int) -> float:
        """Dissocie le radiateur (abandon d'un appairage, FR-012)."""
        return await self.async_send_to(
            transmitter_id, x2d_protocol.encode_dissoc(transmitter_id), kind="dissoc"
        )

    async def async_set_heating(
        self, transmitter_id: int, *, heating: bool, nature: str = "order"
    ) -> float:
        """Envoie l'ordre de marche/arrêt de la chauffe (FR-017). Renvoie
        le délai estimé avant émission (0 si l'ordre est parti).

        `nature` (spec 017) : « order » (changement d'état), « resend »
        (renvoi périodique), « repeat » (répétition d'arrêt), « manual » ou
        « retry » (ordre non suivi d'après le compteur, spec 018)."""
        return await self.async_send_to(
            transmitter_id,
            x2d_protocol.encode_heat_order(transmitter_id, heating=heating),
            meta=(heating, nature, time.time()),
        )


def _field(text: str, name: str) -> str:
    """Valeur de `name: valeur,` dans une ligne de `STATUS`."""
    return text.split(f"{name}:", 1)[1].split(",", 1)[0].strip()


def _refill_seconds(missing_ms: float) -> float:
    """Temps de recharge du quota pour `missing_ms` d'émission."""
    return missing_ms / QUOTA_REFILL_MS_PER_S
