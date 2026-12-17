"""Decodes the LifeLog sections for blood oxygen (0x59), breathing exercises (0x58), cardio status (0x5B) and stairs (0x57).

Port of GShockAPI's ``H5600BodyDecoder``. The record shapes are read from the watch's own layout; which byte is which inside a
breathing record and the meaning of the two stairs counts are UNCONFIRMED (as in the Kotlin library).
"""

from __future__ import annotations

import datetime as dt
import math

from gshock_api.iolib.h5600_bytes import Bcd, as_f32, f32, u16
from gshock_api.model.h5600_health_data import (
    BodyReadings,
    BreathingSession,
    CardioStatus,
    Spo2Reading,
    StairsRecord,
)


class H5600BodyDecoder:
    SPO2_BYTES = 10
    BREATHING_BYTES = 15
    CARDIO_BYTES = 14
    STAIRS_BYTES = 12
    MAX_LOAD_RATIO = as_f32(9.99)
    MAX_CARDIO_VALUE = 999
    CARDIO_BLOCK_BYTES = 9

    @classmethod
    def decode(
        cls,
        spo2: bytes | None,
        breathing: bytes | None,
        cardio: bytes | None,
        stairs: bytes | None,
    ) -> BodyReadings:
        spo2_readings = [r for r in (cls._spo2_reading(x) for x in cls._records(spo2, cls.SPO2_BYTES)) if r]
        sessions = [s for s in (cls._breathing_session(x) for x in cls._records(breathing, cls.BREATHING_BYTES)) if s]
        statuses = [c for c in (cls._cardio_status(x) for x in cls._records(cardio, cls.CARDIO_BYTES)) if c]
        stairs_records = [s for s in (cls._stairs_record(x) for x in cls._records(stairs, cls.STAIRS_BYTES)) if s]
        return BodyReadings(
            spo2=sorted(spo2_readings, key=lambda r: r.time),
            breathingSessions=sorted(sessions, key=lambda s: s.time),
            cardio=max(statuses, key=lambda c: c.date) if statuses else None,
            stairs=sorted(stairs_records, key=lambda s: s.time),
        )

    @staticmethod
    def _records(body: bytes | None, size: int) -> list[bytes]:
        if body is None:
            return []
        return [body[i * size : (i + 1) * size] for i in range(len(body) // size)]

    @staticmethod
    def _spo2_reading(record: bytes) -> Spo2Reading | None:
        time = Bcd.date_time(record, 0)
        if time is None:
            return None
        percent = Bcd.valid_u8(record[6])
        if percent is None or not 50 <= percent <= 100:
            return None
        return Spo2Reading(time, percent)

    @staticmethod
    def _breathing_session(record: bytes) -> BreathingSession | None:
        time = Bcd.date_time(record, 0)
        if time is None:
            return None
        return BreathingSession(time, [Bcd.byte(record[i]) for i in range(6, 14)])

    @classmethod
    def _cardio_status(cls, record: bytes) -> CardioStatus | None:
        date = Bcd.date(record, 0)
        if date is None:
            return None
        return cls.cardio_block(record, 4, date)

    @classmethod
    def cardio_block(cls, data: bytes, at: int, date: dt.date) -> CardioStatus | None:
        """The 9-byte cardio block at ``at``: float load ratio (0 to 9.99), u8 feedback (1 to 4), u16 strain and u16 tolerance
        (each up to 999). Shared by the cardio status section 0x5B and the current values 0x65. None when every value is
        "no data" or the block does not fit."""
        if at < 0 or len(data) < at + cls.CARDIO_BLOCK_BYTES:
            return None

        def word(pos: int) -> int | None:
            value = u16(data, at + pos)
            return value if value <= cls.MAX_CARDIO_VALUE else None

        ratio: float | None = f32(data, at)
        if not (math.isfinite(ratio) and 0.0 <= ratio <= cls.MAX_LOAD_RATIO):
            ratio = None
        feedback = Bcd.valid_u8(data[at + 4])
        if feedback is not None and not 1 <= feedback <= 4:
            feedback = None
        status = CardioStatus(date, ratio, feedback, word(5), word(7))
        if ratio is None and feedback is None and status.strain is None and status.tolerance is None:
            return None
        return status

    @staticmethod
    def _stairs_record(record: bytes) -> StairsRecord | None:
        time = Bcd.date_time(record, 0, with_seconds=True)
        if time is None:
            return None
        up = u16(record, 8)
        down = u16(record, 10)
        if up >= 0xFFFE or down >= 0xFFFE:
            return None
        return StairsRecord(time, up, down)
