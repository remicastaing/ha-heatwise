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
import logging

import serialx

from . import x2d_protocol

_LOGGER = logging.getLogger(__name__)

BAUDRATE = 115200
IO_TIMEOUT = 5  # secondes
# Une commande reçue pendant une émission la coupe (constaté le 2026-11-30 :
# éclair rouge court, radiateur sans réaction). Les commandes passent donc
# par une file (verrou FIFO de `async_send`) et sont espacées d'au moins
# ce délai, qui couvre l'émission d'un ordre en BURST 3 avec de la marge.
TRANSMIT_SECONDS = 3.0
# Un récepteur X2D ignore toute trame reçue moins d'environ 1 min 30 après
# la précédente (constaté le 2026-11-30, seuil entre 85 et 111 s, cf.
# docs/rfplayer-x2d.md). Deux trames à la même identité radio sont donc
# espacées d'au moins ce délai ; un ordre arrivé trop tôt attend son tour.
MIN_FRAME_INTERVAL = 120.0


class RFPlayerUnreachable(Exception):
    """Levée quand une commande n'a pas pu être remise au dongle."""


class RFPlayerClient:
    """Connexion série asynchrone à un dongle RFPlayer.

    Se reconnecte paresseusement : `async_send` (ré)ouvre la connexion si
    besoin avant d'écrire. La construction et `async_connect()` ne lèvent
    jamais d'exception (le dongle peut être absent au démarrage de Home
    Assistant, cf. `research.md`) ; seule une commande qui échoue lève
    `RFPlayerUnreachable`.
    """

    def __init__(self, port: str) -> None:
        self._port = port
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task | None = None
        self._send_lock = asyncio.Lock()
        self._next_send_at = 0.0
        # File par identité radio (cf. MIN_FRAME_INTERVAL).
        self.min_frame_interval = MIN_FRAME_INTERVAL
        self._last_frame_at: dict[int, float] = {}
        self._pending: dict[int, list[tuple[str, bool]]] = {}
        self._flush_tasks: dict[int, asyncio.Task] = {}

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
        tasks = list(self._flush_tasks.values())
        self._flush_tasks.clear()
        self._pending.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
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
        réponses et les trames qu'il capte s'accumulent dans les tampons.
        Journalisé pour le diagnostic ; une erreur du dongle (`ERROR`)
        est un avertissement."""
        buffer = b""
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
        except (OSError, serialx.SerialException) as err:
            _LOGGER.debug("Lecture du dongle RFPlayer interrompue : %s", err)

    async def async_send(self, command: str) -> None:
        """Envoie une commande brute (déjà préfixée `ZIA++`, cf.
        `x2d_protocol.py`) au dongle.

        Lève `RFPlayerUnreachable` si la connexion ne peut pas être
        (ré)ouverte ou si l'écriture échoue.
        """
        # File d'attente : chaque appelant attend son tour (asyncio.Lock
        # sert dans l'ordre d'arrivée) puis la fin de l'émission précédente.
        # L'appelant reste bloqué jusqu'à l'écriture de sa commande, pour
        # recevoir `RFPlayerUnreachable` si elle n'a pas pu partir.
        async with self._send_lock:
            loop = asyncio.get_running_loop()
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
            # La commande suivante attendra la fin de cette émission.
            self._next_send_at = loop.time() + TRANSMIT_SECONDS

    async def async_send_to(
        self, transmitter_id: int, command: str, *, replaceable: bool = False
    ) -> float:
        """Envoie une commande destinée à une identité radio, en respectant
        `min_frame_interval` depuis la trame précédente à cette identité.

        Si l'identité peut recevoir tout de suite, la commande part
        aussitôt (`RFPlayerUnreachable` propagée) et la fonction renvoie
        0. Sinon elle est mise en file et partira à son tour : la fonction
        renvoie le délai estimé, en secondes ; un échec à ce moment-là est
        journalisé. Un ordre de chauffe (`replaceable`) remplace l'ordre
        de chauffe en attente en fin de file : seul le dernier état
        demandé part.
        """
        loop = asyncio.get_running_loop()
        pending = self._pending.get(transmitter_id)
        ready_at = self._last_frame_at.get(transmitter_id, float("-inf")) + self.min_frame_interval
        if not pending and loop.time() >= ready_at:
            await self.async_send(command)
            self._last_frame_at[transmitter_id] = loop.time()
            return 0.0

        pending = self._pending.setdefault(transmitter_id, [])
        if replaceable and pending and pending[-1][1]:
            pending[-1] = (command, True)
        else:
            pending.append((command, replaceable))
        _LOGGER.debug(
            "Commande en attente pour l'identité %s (trame précédente trop "
            "récente) : %s",
            transmitter_id,
            command,
        )
        task = self._flush_tasks.get(transmitter_id)
        if task is None or task.done():
            self._flush_tasks[transmitter_id] = loop.create_task(
                self._async_flush(transmitter_id)
            )
        return max(0.0, ready_at - loop.time()) + (len(pending) - 1) * self.min_frame_interval

    async def _async_flush(self, transmitter_id: int) -> None:
        loop = asyncio.get_running_loop()
        pending = self._pending.get(transmitter_id)
        while pending:
            ready_at = (
                self._last_frame_at.get(transmitter_id, float("-inf"))
                + self.min_frame_interval
            )
            delay = ready_at - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            command, _ = pending.pop(0)
            try:
                await self.async_send(command)
            except RFPlayerUnreachable:
                _LOGGER.warning(
                    "Dongle injoignable : commande en attente non envoyée à "
                    "l'identité %s : %s",
                    transmitter_id,
                    command,
                )
            self._last_frame_at[transmitter_id] = loop.time()
        self._pending.pop(transmitter_id, None)
        self._flush_tasks.pop(transmitter_id, None)

    async def async_pair(self, transmitter_id: int) -> float:
        """Associe le dongle (voie TH) au radiateur portant cette identité
        radio (FR-005)."""
        return await self.async_send_to(
            transmitter_id, x2d_protocol.encode_assoc(transmitter_id)
        )

    async def async_unpair(self, transmitter_id: int) -> float:
        """Dissocie le radiateur (abandon d'un appairage, FR-012)."""
        return await self.async_send_to(
            transmitter_id, x2d_protocol.encode_dissoc(transmitter_id)
        )

    async def async_set_heating(self, transmitter_id: int, *, heating: bool) -> float:
        """Envoie l'ordre de marche/arrêt de la chauffe (FR-017). Renvoie
        le délai avant émission (0 si l'ordre est parti)."""
        return await self.async_send_to(
            transmitter_id,
            x2d_protocol.encode_heat_order(transmitter_id, heating=heating),
            replaceable=True,
        )
