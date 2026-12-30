"""Building and reading MQTT packets, for the car's broker."""

from __future__ import annotations

import asyncio
import json
import logging
import struct
from typing import Any

_LOGGER = logging.getLogger(__name__)


def _mqtt_string(value: str) -> bytes:
    data = value.encode()
    return struct.pack("!H", len(data)) + data


def _mqtt_remaining_length(length: int) -> bytes:
    out = bytearray()
    while True:
        encoded = length % 128
        length //= 128
        if length:
            encoded |= 128
        out.append(encoded)
        if not length:
            return bytes(out)


def _mqtt_connect_packet(client_id: str, username: str, password: str, keepalive: int = 60) -> bytes:
    payload = _mqtt_string(client_id) + _mqtt_string(username) + _mqtt_string(password)
    variable = _mqtt_string("MQTT") + bytes([4, 0xC2]) + struct.pack("!H", max(0, min(65535, int(keepalive))))
    body = variable + payload
    return bytes([0x10]) + _mqtt_remaining_length(len(body)) + body


def _mqtt_subscribe_packet(packet_id: int, topics: list[str]) -> bytes:
    payload = b"".join(_mqtt_string(topic) + b"\x01" for topic in topics)
    body = struct.pack("!H", packet_id) + payload
    return bytes([0x82]) + _mqtt_remaining_length(len(body)) + body


def _mqtt_publish_packet(topic: str, payload: dict[str, Any]) -> bytes:
    body = _mqtt_string(topic) + json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    return bytes([0x30]) + _mqtt_remaining_length(len(body)) + body


async def _mqtt_read_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    first = (await reader.readexactly(1))[0]
    multiplier = 1
    remaining = 0
    while True:
        byte = (await reader.readexactly(1))[0]
        remaining += (byte & 0x7F) * multiplier
        if not byte & 0x80:
            break
        multiplier *= 128
    return first, await reader.readexactly(remaining)


class _MqttPacketReader:
    """Read packets with a timeout that never loses part of one.

    Cancelling a read partway through a packet drops the bytes already taken,
    and everything after them is then misread. Here a read that times out keeps
    going and the next call picks it up.
    """

    def __init__(self, reader: asyncio.StreamReader) -> None:
        self._reader = reader
        self._task: asyncio.Task[tuple[int, bytes]] | None = None

    async def read(self, timeout: float) -> tuple[int, bytes]:
        if self._task is None:
            self._task = asyncio.ensure_future(_mqtt_read_packet(self._reader))
        done, _ = await asyncio.wait({self._task}, timeout=timeout)
        if not done:
            raise TimeoutError
        task, self._task = self._task, None
        return task.result()

    def close(self) -> None:
        """Stop a read that is still waiting."""
        task, self._task = self._task, None
        if task is None:
            return
        if task.done():
            if not task.cancelled():
                task.exception()
        else:
            task.cancel()


def _mqtt_parse_publish(first: int, body: bytes) -> tuple[str, dict[str, Any], int | None]:
    pos = 0
    topic_len = struct.unpack("!H", body[pos : pos + 2])[0]
    pos += 2
    topic = body[pos : pos + topic_len].decode(errors="replace")
    pos += topic_len
    packet_id: int | None = None
    qos = (first >> 1) & 0x03
    if qos:
        packet_id = struct.unpack("!H", body[pos : pos + 2])[0]
        pos += 2
    payload = json.loads(body[pos:].decode())
    return topic, payload, packet_id


def _mqtt_try_parse_publish(first: int, body: bytes) -> tuple[str, dict[str, Any], int | None] | None:
    """Parse a PUBLISH packet, or return None for a malformed one.

    A truncated topic or packet id, bad UTF-8, or a payload that is not a JSON
    object is skipped rather than aborting the whole telemetry or command exchange.
    """
    try:
        topic, payload, packet_id = _mqtt_parse_publish(first, body)
    except (ValueError, IndexError, TypeError, struct.error, UnicodeDecodeError) as err:
        _LOGGER.debug("Skipping a malformed MQTT PUBLISH packet: %s", err)
        return None
    if not isinstance(payload, dict):
        _LOGGER.debug("Skipping an MQTT PUBLISH packet whose payload is not an object")
        return None
    return topic, payload, packet_id


def _mqtt_model_code(payload: dict[str, Any]) -> str | None:
    """Return the vehicle model code from an MQTT envelope, if it carries one."""
    basic = payload.get("b")
    if not isinstance(basic, dict):
        return None
    code = basic.get("mc") or basic.get("modelCode")
    return str(code) if code else None
