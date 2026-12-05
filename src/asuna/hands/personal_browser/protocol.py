"""Mensajes locales acotados. No hay HTTP, pickle ni acceso desde páginas web."""
from __future__ import annotations

import json
import os
from pathlib import Path
import struct

HOST_NAME = "com.shoko.manos"
MAX_MESSAGE = 16 * 1024 * 1024


def state_path() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Shoko" / "browser" / "connection.json"


def packet(value: dict, limit: int = MAX_MESSAGE) -> bytes:
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(data) > limit:
        raise ValueError("message_too_big")
    return struct.pack("<I", len(data)) + data


def size_of(header: bytes) -> int:
    if len(header) != 4:
        raise EOFError()
    size = struct.unpack("<I", header)[0]
    if not 0 < size <= MAX_MESSAGE:
        raise ValueError("message_size")
    return size


def parse(data: bytes) -> dict:
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("message_type")
    return value


def read_message(stream) -> dict:
    def exact(n):
        parts = bytearray()
        while len(parts) < n:
            part = stream.read(n - len(parts))
            if not part:
                raise EOFError()
            parts.extend(part)
        return bytes(parts)
    return parse(exact(size_of(exact(4))))
