"""Byte helpers for the DW-H5600 LifeLog sections: BCD dates, "no data" markers and the chunk checksum.

Port of GShockAPI's ``Bcd`` (H5600SleepDecoder.kt) and ``WorkoutCodec.crc16Kermit``.
"""

from __future__ import annotations

import datetime as dt
import struct


def crc16_kermit(data: bytes | bytearray, start: int = 0, end: int | None = None) -> int:
    """CRC-16/KERMIT (reflected, polynomial 0x1021, initial value 0) of ``data[start:end]``."""
    crc = 0
    for byte in data[start : len(data) if end is None else end]:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc & 0xFFFF


def u16(data: bytes | bytearray, at: int) -> int:
    return struct.unpack_from("<H", data, at)[0]


def u32(data: bytes | bytearray, at: int) -> int:
    return struct.unpack_from("<I", data, at)[0]


def i32(data: bytes | bytearray, at: int) -> int:
    return struct.unpack_from("<i", data, at)[0]


def f32(data: bytes | bytearray, at: int) -> float:
    return struct.unpack_from("<f", data, at)[0]


def as_f32(value: float) -> float:
    """``value`` rounded to a 32-bit float, so that limits written as Kotlin ``9.99f`` compare the same way."""
    return struct.unpack("<f", struct.pack("<f", value))[0]


def signed(value: int) -> int:
    """A byte (0 to 255) as a signed byte (-128 to 127)."""
    return value - 256 if value > 127 else value


class Bcd:
    @staticmethod
    def byte(value: int) -> int | None:
        """A packed BCD byte as 0 to 99, or None when a nibble is not a digit."""
        high, low = value >> 4, value & 0x0F
        return None if high > 9 or low > 9 else high * 10 + low

    @staticmethod
    def valid_u8(value: int) -> int | None:
        """A plain byte, or None for the "no data" markers 0xFE and 0xFF."""
        return value if value < 0xFE else None

    @staticmethod
    def date(data: bytes | bytearray, at: int) -> dt.date | None:
        year = Bcd.byte(data[at])
        month = Bcd.byte(data[at + 1])
        day = Bcd.byte(data[at + 2])
        if year is None or month is None or day is None:
            return None
        try:
            return dt.date(2000 + year, month, day)
        except ValueError:
            return None

    @staticmethod
    def date_time(data: bytes | bytearray, at: int, with_seconds: bool = False) -> dt.datetime | None:
        date = Bcd.date(data, at)
        hour = Bcd.byte(data[at + 3])
        minute = Bcd.byte(data[at + 4])
        if date is None or hour is None or minute is None:
            return None
        second = 0
        if with_seconds:
            parsed = Bcd.byte(data[at + 5])
            if parsed is None:
                return None
            second = parsed
        try:
            return dt.datetime(date.year, date.month, date.day, hour, minute, second)
        except ValueError:
            return None
