"""Minimal UDP tracker scrape client (BEP 15).

Scrape only: it asks a tracker for its seeder counts. It never announces, never
joins a swarm and never downloads anything.
"""
from __future__ import annotations

import os
import socket
import struct
import time
from dataclasses import dataclass
from typing import Callable, Sequence

MAX_HASHES_PER_PACKET = 74
PROTOCOL_MAGIC = 0x41727101980
CONNECTION_ID_SECONDS = 55  # BEP 15 lets a client use a connection id for one minute.
MAX_PLAUSIBLE_COUNT = 10_000_000


class TrackerError(RuntimeError):
    """The tracker did not give a usable answer. This says nothing about any torrent."""


@dataclass(frozen=True)
class ScrapeResult:
    seeders: int
    completed: int
    leechers: int


def parse_connect_reply(data: bytes, transaction: int) -> int:
    if len(data) < 16:
        raise TrackerError("short connect reply")
    action, reply_transaction, connection_id = struct.unpack(">IIQ", data[:16])
    if action != 0 or reply_transaction != transaction:
        raise TrackerError("unexpected connect reply")
    return connection_id


def parse_scrape_reply(data: bytes, transaction: int, count: int) -> list[ScrapeResult]:
    if len(data) < 8:
        raise TrackerError("short scrape reply")
    action, reply_transaction = struct.unpack(">II", data[:8])
    if reply_transaction != transaction:
        raise TrackerError("scrape reply for another request")
    if action == 3:
        raise TrackerError("tracker error: " + data[8:120].decode("utf-8", "replace"))
    if action != 2 or len(data) != 8 + 12 * count:
        raise TrackerError("malformed scrape reply")
    results = [ScrapeResult(*struct.unpack_from(">III", data, 8 + 12 * index)) for index in range(count)]
    if any(max(row.seeders, row.leechers) > MAX_PLAUSIBLE_COUNT for row in results):
        raise TrackerError("implausible scrape counts")
    return results


class UdpTracker:
    """One tracker, one socket, one request at a time, with a minimum gap between requests."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        timeout: float = 4.0,
        min_interval: float = 0.25,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.host, self.port = host, int(port)
        self.name = f"{host}:{port}"
        self.timeout, self.min_interval = timeout, min_interval
        self._clock, self._sleep = clock, sleep
        self._socket: socket.socket | None = None
        self._connection_id = 0
        self._connected_at = float("-inf")
        self._last_request = float("-inf")
        self.address: str | None = None

    def resolve(self) -> str:
        """Return the IPv4 address, so two names for one server count as one tracker."""
        if self.address is None:
            try:
                self.address = socket.getaddrinfo(self.host, self.port, socket.AF_INET, socket.SOCK_DGRAM)[0][4][0]
            except (OSError, IndexError) as exc:
                raise TrackerError(f"cannot resolve: {exc}") from exc
        return self.address

    def close(self) -> None:
        if self._socket is not None:
            self._socket.close()
            self._socket = None

    def _request(self, packet: bytes, transaction: int) -> bytes:
        wait = self.min_interval - (self._clock() - self._last_request)
        if wait > 0:
            self._sleep(wait)
        self._last_request = self._clock()
        try:
            if self._socket is None:
                self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                # A connected UDP socket only receives datagrams from this address.
                self._socket.connect((self.resolve(), self.port))
            self._socket.send(packet)
            deadline = time.monotonic() + self.timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TrackerError("timed out")
                self._socket.settimeout(remaining)
                data = self._socket.recv(4096)
                # Drop a late reply to an earlier request and keep waiting for ours.
                if len(data) >= 8 and struct.unpack(">I", data[4:8])[0] != transaction:
                    continue
                return data
        except TrackerError:
            raise
        except OSError as exc:
            self.close()
            self._connected_at = float("-inf")
            raise TrackerError(str(exc) or type(exc).__name__) from exc

    def scrape(self, infohashes: Sequence[str]) -> list[ScrapeResult]:
        if not 1 <= len(infohashes) <= MAX_HASHES_PER_PACKET:
            raise ValueError(f"scrape takes 1 to {MAX_HASHES_PER_PACKET} hashes")
        if self._clock() - self._connected_at > CONNECTION_ID_SECONDS:
            transaction = int.from_bytes(os.urandom(4), "big")
            packet = struct.pack(">QII", PROTOCOL_MAGIC, 0, transaction)
            self._connection_id = parse_connect_reply(self._request(packet, transaction), transaction)
            self._connected_at = self._clock()
        transaction = int.from_bytes(os.urandom(4), "big")
        packet = struct.pack(">QII", self._connection_id, 2, transaction) + b"".join(bytes.fromhex(h) for h in infohashes)
        try:
            return parse_scrape_reply(self._request(packet, transaction), transaction, len(infohashes))
        except TrackerError:
            self._connected_at = float("-inf")
            raise
