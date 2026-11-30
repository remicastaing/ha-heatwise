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

    async def async_connect(self) -> None:
        """Tente d'ouvrir la connexion. Échec journalisé, jamais levé :
        la reconnexion sera retentée à la prochaine commande envoyée."""
        try:
            await self._async_ensure_open()
        except RFPlayerUnreachable:
            _LOGGER.warning("Dongle RFPlayer injoignable sur %s", self._port)

    async def async_close(self) -> None:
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
                await self.async_close()
                raise RFPlayerUnreachable(str(err)) from err
            # La commande suivante attendra la fin de cette émission.
            self._next_send_at = loop.time() + TRANSMIT_SECONDS

    async def async_pair(self, transmitter_id: int) -> None:
        """Associe le dongle (voie TH) au radiateur portant cette identité
        radio (FR-005)."""
        await self.async_send(x2d_protocol.encode_assoc(transmitter_id))

    async def async_unpair(self, transmitter_id: int) -> None:
        """Dissocie le radiateur (abandon d'un appairage, FR-012)."""
        await self.async_send(x2d_protocol.encode_dissoc(transmitter_id))

    async def async_set_heating(self, transmitter_id: int, *, heating: bool) -> None:
        """Envoie l'ordre de marche/arrêt de la chauffe (FR-017)."""
        await self.async_send(x2d_protocol.encode_heat_order(transmitter_id, heating=heating))
