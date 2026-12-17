"""Decodes the DW-H5600 sleep sections: the stage timelines (0x53, 2016-byte records) and the nights (0x5A, 55-byte records).

Port of GShockAPI's ``H5600SleepDecoder``. Pure. The record dates and clocks are UTC; the nights and stage times are returned in
the given zone (the system zone by default).
"""

from __future__ import annotations

import datetime as dt
import math
from datetime import tzinfo

from gshock_api.iolib.h5600_bytes import Bcd, f32, i32, signed, u16, u32
from gshock_api.model.h5600_health_data import SleepData, SleepNight, SleepStage


def to_local(utc: dt.datetime, zone: tzinfo | None) -> dt.datetime:
    """A naive UTC datetime as a naive datetime in ``zone``; None means the system zone, with its own daylight saving rules."""
    return utc.replace(tzinfo=dt.timezone.utc).astimezone(zone).replace(tzinfo=None)


class H5600SleepDecoder:
    STAGE_RECORD_BYTES = 2016
    NIGHT_RECORD_BYTES = 55
    STAGE_START = 8
    STAGE_PAIRS = 250
    UNUSED_TIME = 0xFFFFFFFE
    MAX_STAGE_SECONDS = 48 * 3600
    STAGES = {-2: "awake", -3: "rem", -5: "light", -6: "deep"}
    MAX_BREATHING = 80.0

    @classmethod
    def decode(cls, stage_body: bytes | None, night_body: bytes | None, zone: tzinfo | None = None) -> SleepData:
        read = [cls._night(r, zone) for r in cls._records(night_body, cls.NIGHT_RECORD_BYTES)]
        nights = sorted((n[0] for n in read if n is not None), key=lambda n: n.date)

        timelines: list[tuple[dt.date, tuple[dt.datetime, list[SleepStage]]]] = []
        for i, record in enumerate(cls._records(stage_body, cls.STAGE_RECORD_BYTES)):
            night = read[i] if i < len(read) else None
            if night is None or night[1] is None:
                continue
            timeline = cls._timeline(record, night[1], zone)
            if timeline is not None:
                timelines.append((night[0].date, timeline))

        newest = max(timelines, key=lambda t: t[1][0])[1] if timelines else None
        return SleepData(
            night=next((n for n in reversed(nights) if not n.isEmpty), None),
            nights=nights,
            stages=list(newest[1]) if newest else [],
            stagesStart=newest[0] if newest else None,
            stagesByNight={date: t[1] for date, t in timelines},
        )

    @staticmethod
    def _records(body: bytes | None, size: int) -> list[bytes]:
        if body is None:
            return []
        return [body[i * size : (i + 1) * size] for i in range(len(body) // size)]

    @classmethod
    def _timeline(cls, record: bytes, start: dt.datetime, zone: tzinfo | None) -> tuple[dt.datetime, list[SleepStage]] | None:
        if Bcd.date_time(record, 0, with_seconds=True) is None:
            return None
        stages: list[SleepStage] = []
        for pair in range(cls.STAGE_PAIRS):
            at = cls.STAGE_START + pair * 8
            if at + 8 > len(record):
                break
            seconds = u32(record, at)
            if seconds == cls.UNUSED_TIME:
                break
            name = cls.STAGES.get(i32(record, at + 4))
            if name is None or seconds > cls.MAX_STAGE_SECONDS:
                continue
            stages.append(SleepStage(to_local(start + dt.timedelta(seconds=seconds), zone), name))
        if not stages:
            return None
        return to_local(start, zone), sorted(stages, key=lambda s: s.time)

    @classmethod
    def _night(cls, record: bytes, zone: tzinfo | None) -> tuple[SleepNight, dt.datetime | None] | None:
        record_date = Bcd.date(record, 0)
        if record_date is None:
            return None

        def u8(at: int) -> int | None:
            return Bcd.valid_u8(record[at])

        def word(at: int) -> int | None:
            value = u16(record, at)
            return value if value < 0xFE00 else None  # FE FE or FF FF: no data

        def real(at: int) -> float | None:
            value = f32(record, at)
            return value if math.isfinite(value) and 0.0 < value < cls.MAX_BREATHING else None

        def minutes(at: int) -> int | None:
            hours, mins = u8(at), u8(at + 1)
            if hours is None or mins is None:
                return None
            return hours * 60 + mins if mins < 60 else None

        def clock(at: int) -> dt.datetime | None:
            hour, minute = u8(at), u8(at + 1)
            if hour is None or minute is None or hour >= 24 or minute >= 60:
                return None
            return dt.datetime(record_date.year, record_date.month, record_date.day, hour, minute)

        def within(value: int | None, low: int, high: int) -> int | None:
            return value if value is not None and low <= value <= high else None

        fell_asleep = clock(48)
        woke_up = clock(50)
        if fell_asleep is not None and woke_up is not None and woke_up < fell_asleep:
            woke_up += dt.timedelta(days=1)
        date = to_local(woke_up, zone).date() if woke_up is not None else record_date
        zone_byte = signed(record[3])
        night = SleepNight(
            date=date,
            zoneQuarterHours=None if zone_byte in (-1, -2) else zone_byte,
            sleepScore=within(u8(30), 1, 100),
            rechargeStatus=within(u8(5), 1, 6),
            rechargeLevel=u8(6),
            fellAsleep=to_local(fell_asleep, zone) if fell_asleep is not None else None,
            wokeUp=to_local(woke_up, zone) if woke_up is not None else None,
            totalSleepMinutes=minutes(34),
            deepMinutes=minutes(44),
            lightMinutes=minutes(46),
            remMinutes=minutes(42),
            awakeMinutes=u8(40),
            heartRateNight=within(u8(12), 20, 250),
            heartRateBaseline=within(u8(13), 20, 250),
            heartRateVariability=word(18),
            breathingRate=real(22),
            breathingBaseline=real(26),
        )
        return night, fell_asleep
