"""Decodes one complete DW-H5600 LifeLog transfer into ``StepCounterData`` with ``H5600HealthData``.

Port of GShockAPI's ``H5600HealthDecoder`` (Kotlin). Pure: no BLE, no I/O.

The transfer arrives as notifications (``05`` + payload) that are XOR 0xFF, cut in 512-byte chunks that each end in a CRC-16/KERMIT.
The watch announces every section (``00 2E <tag> <length>``); the stream is the announced blocks one after another, each a
5-byte frame header (tag, int32 length) and a body. Times in the header are UTC; they are returned in ``zone`` (the system
zone by default).
"""

from __future__ import annotations

import datetime as dt
import math
import struct
from datetime import tzinfo

from gshock_api.iolib.h5600_bytes import Bcd, crc16_kermit, signed, u16, u32
from gshock_api.iolib.h5600_body_decoder import H5600BodyDecoder
from gshock_api.iolib.h5600_current_values import H5600CurrentValues
from gshock_api.iolib.h5600_sleep_decoder import H5600SleepDecoder, to_local
from gshock_api.model.h5600_health_data import (
    ActivitySeconds,
    ClosedDay,
    DailySummary,
    DatedHour,
    H5600HealthData,
    HeartRateSamples,
    HeartRateSlot,
    HeartRateSummary,
)
from gshock_api.model.step_counter_data import StepCounterData

Span = tuple[int, int]  # start, end (exclusive)


class H5600HealthDecoder:
    BULK_PREFIX = 0x05
    CHECKSUM_BYTES = 2
    CHUNK_BYTES = 512
    HEADER_SIZE = 20
    FRAME_HEADER_SIZE = 5
    RECORD_SIZE = 4
    SLOT_MINUTES = 5
    HR_SLOT_MINUTES = 2
    HR_RELIABILITY_STEPS = frozenset({0, 25, 50, 75, 100})

    MAX_SLOT_VALUE = 65_500
    ENERGY_SCALE = 128
    MAX_DAY_STEPS = 100_000
    MIN_BPM = 30
    MAX_BPM = 220
    HEART_RATE_OFFSET_MAX = 88
    HEART_RATE_OFFSET_MIN = 90
    HEART_RATE_OFFSET_RESTING = 92
    MIN_SLOTS_FOR_FULL_DAY = 24

    TAG_STEPS = 0x50
    TAG_ENERGY = 0x51
    TAG_HEART_RATE = 0x52
    TAG_CURRENT_STATS = 0x65
    TAG_SLEEP_STAGES = 0x53
    TAG_STAIRS = 0x57
    TAG_BREATHING = 0x58
    TAG_SPO2 = 0x59
    TAG_NIGHT = 0x5A
    TAG_CARDIO = 0x5B
    TAG_CLOSED_DAYS = 0x63

    ACTIVITY_GROUP_OFFSET = 15
    ACTIVITY_VALUES = 7
    ACTIVITY_TAG = 0x62
    CLOSED_DAY_BYTES = 109
    CLOSED_ENERGY_TAG = 0x5D
    CLOSED_ENERGY_AT = 4
    CLOSED_STEPS_TAG = 0x5C
    CLOSED_STEPS_AT = 9
    CLOSED_ACTIVITY_AT = 25
    CLOSED_HEART_RATE_TAG = 0x5E
    CLOSED_HEART_RATE_AT = 99
    WATCH_CONDITION_LIFELOG_BYTE = 9
    WORKOUT_FLAG_POSITION = 7
    HOURS = 24

    HEADER_MAGIC = bytes([0x00, 0x0F, 0x00, 0x00, 0x00])
    FRAME_ORDER = (0x65, 0x50, 0x51, 0x52, 0x53, 0x56, 0x57, 0x58, 0x59, 0x5A, 0x5B, 0x5C, 0x63, 0x72)

    # ---- the whole read -----------------------------------------------------------------------------------------------

    @classmethod
    def decode(
        cls,
        notifications: list[bytes],
        announced_lengths: dict[int, int],
        zone: tzinfo | None = None,
        step_goal: int | None = None,
        watch_condition: bytes | None = None,
    ) -> StepCounterData | None:
        """The read as ``StepCounterData`` (its ``h5600`` holds the rest), or None when no LifeLog header arrived."""
        stream = cls.lifelog_stream(notifications, announced_lengths)
        if len(stream) < cls.HEADER_SIZE or stream[: len(cls.HEADER_MAGIC)] != cls.HEADER_MAGIC:
            return None

        try:
            utc_time = dt.datetime(2000 + stream[5], stream[6], stream[7], stream[8], stream[9])
        except ValueError:
            return None
        local_time = to_local(utc_time, zone)
        steps = u16(stream, 14)
        steps_readable = stream[16] == 0 and stream[17] == 0 and steps <= cls.MAX_DAY_STEPS
        energy_raw = u16(stream, 18)
        spans = cls._locate_frames(stream, announced_lengths)

        warnings = ["header step total is not verified against the app on every day"]
        if not steps_readable:
            warnings.append("header step total not reported: header layout not recognised")
        failure = cls.checksum_failure(notifications, announced_lengths)
        if failure:
            warnings.append(failure)

        step_records = cls._frame_records(stream, spans, cls.TAG_STEPS)
        energy_records = cls._frame_records(stream, spans, cls.TAG_ENERGY)
        hourly: list[int | None] = [None] * cls.HOURS
        intervals: list[dict] = []

        def slot_time(index: int) -> dt.datetime:
            return to_local(utc_time - dt.timedelta(minutes=cls.SLOT_MINUTES * index), zone)

        read_day = local_time.date()
        earlier_steps: dict[dt.date, list[int | None]] = {}
        earlier_raw: dict[dt.date, list[int | None]] = {}
        cls._add_step_slots(step_records, slot_time, read_day, hourly, earlier_steps, intervals)
        hourly_raw: list[int | None] = [None] * cls.HOURS
        cls._add_energy_slots(energy_records, slot_time, read_day, hourly_raw, earlier_raw)
        hourly_kcal = cls.kcal_of_hours(hourly_raw)
        earlier_kcal = {date: cls.kcal_of_hours(raw) for date, raw in earlier_raw.items()}
        earlier_hours: list[DatedHour] = []
        for date in sorted(set(earlier_steps) | set(earlier_raw)):
            for h in range(cls.HOURS):
                step_value = earlier_steps[date][h] if date in earlier_steps else None
                kcal_value = earlier_kcal[date][h] if date in earlier_kcal else None
                if step_value is not None or kcal_value is not None:
                    earlier_hours.append(DatedHour(date, h, step_value, kcal_value))
        if len(step_records) < cls.MIN_SLOTS_FOR_FULL_DAY:
            warnings.append("only recent slots were transferred; hourly values are partial")

        current_stats = cls._frame_body(stream, spans, cls.TAG_CURRENT_STATS)
        heart_rate = (
            HeartRateSummary(
                maxBpm=cls._valid_bpm(current_stats, cls.HEART_RATE_OFFSET_MAX),
                minBpm=cls._valid_bpm(current_stats, cls.HEART_RATE_OFFSET_MIN),
                restingBpm=cls._valid_bpm(current_stats, cls.HEART_RATE_OFFSET_RESTING),
            )
            if current_stats is not None
            else None
        )
        activity = cls._activity_of(current_stats, cls.ACTIVITY_GROUP_OFFSET) if current_stats is not None else None
        if activity is not None and not activity.partsMatchTotal:
            warnings.append(
                f"watch active time ({activity.activeSeconds} s) differs from its running, walking, cycling, "
                "sitting and other parts"
            )

        closed = cls.closed_days(cls._frame_body(stream, spans, cls.TAG_CLOSED_DAYS))
        flags = watch_condition if watch_condition is not None and len(watch_condition) > cls.WATCH_CONDITION_LIFELOG_BYTE else None
        body = H5600BodyDecoder.decode(
            spo2=cls._frame_body(stream, spans, cls.TAG_SPO2),
            breathing=cls._frame_body(stream, spans, cls.TAG_BREATHING),
            cardio=cls._frame_body(stream, spans, cls.TAG_CARDIO),
            stairs=cls._frame_body(stream, spans, cls.TAG_STAIRS),
        )
        body.cardioNow = H5600CurrentValues.cardio(current_stats, read_day)

        newest = closed[-1] if closed else None
        health = H5600HealthData(
            energyKcal=energy_raw,
            heartRate=heart_rate,
            activity=activity,
            recentHeartRate=cls._recent_heart_rate(stream, spans),
            sleep=H5600SleepDecoder.decode(
                cls._frame_body(stream, spans, cls.TAG_SLEEP_STAGES),
                cls._frame_body(stream, spans, cls.TAG_NIGHT),
                zone,
            ),
            body=body,
            heartRateSlots=cls._heart_rate_slots(stream, spans, utc_time, zone),
            dailySummary=(
                DailySummary(newest.steps, newest.energyKcal or 0, None)
                if newest is not None and newest.steps is not None
                else None
            ),
            closedDays=closed,
            hourlyKcal=list(hourly_kcal),
            earlierHours=earlier_hours,
            stepGoal=step_goal,
            lifeLogPending=(flags[cls.WATCH_CONDITION_LIFELOG_BYTE] != 0) if flags is not None else None,
            activityLogPending=cls.workout_waiting(cls.workout_flag(flags)) if flags is not None else None,
        )
        return StepCounterData(
            timestamp=local_time,
            day_of_week=local_time.isoweekday(),
            month=local_time.month,
            day_of_month=local_time.day,
            hourly_steps=list(hourly),
            daily_history=[],
            current_day_steps=steps if steps_readable else None,
            hourly_by_hour=list(hourly),
            hourly_intervals=intervals,
            raw=stream,
            warnings=warnings,
            h5600=health,
        )

    # ---- helpers shared with the transfer ----------------------------------------------------------------------------

    @classmethod
    def kcal_of_hours(cls, raw: list[int | None]) -> list[int | None]:
        """Whole kcal per hour from the raw energy of each hour: the running total is rounded once and each hour gets the
        difference, so the hours add up to the day's total."""
        total = 0
        shown = 0
        out: list[int | None] = []
        for value in raw:
            if value is None:
                out.append(None)
                continue
            total += value
            end = (total + cls.ENERGY_SCALE // 2) // cls.ENERGY_SCALE
            out.append(end - shown)
            shown = end
        return out

    @classmethod
    def workout_flag(cls, condition: bytes | None) -> int | None:
        """The "workout waiting" flag of the ``0x28`` watch condition (frame position 7), or None."""
        if condition is None or len(condition) <= cls.WORKOUT_FLAG_POSITION:
            return None
        return condition[cls.WORKOUT_FLAG_POSITION]

    @staticmethod
    def workout_waiting(flag: int | None) -> bool:
        return flag in (1, 2)

    @classmethod
    def lifelog_stream(cls, notifications: list[bytes], announced_lengths: dict[int, int]) -> bytes:
        """The decoded LifeLog stream: the notification payloads, cut into chunks, checksums dropped, every byte XOR 0xFF."""
        raw = cls._bulk_payload(notifications)
        out = bytearray()
        for start, end in cls._chunks(len(raw), announced_lengths):
            out += raw[start:end]
        return bytes(b ^ 0xFF for b in out)

    @classmethod
    def checksum_failure(cls, notifications: list[bytes], announced_lengths: dict[int, int]) -> str | None:
        """A message when a chunk's CRC-16/KERMIT does not match, or None (also when the stream is cut before a checksum)."""
        raw = cls._bulk_payload(notifications)
        for index, (start, end) in enumerate(cls._chunks(len(raw), announced_lengths, beyond_announced=False)):
            if end + cls.CHECKSUM_BYTES > len(raw):
                return None
            stored = raw[end] | (raw[end + 1] << 8)
            if crc16_kermit(raw, start, end) != stored:
                return f"LifeLog chunk {index + 1} checksum mismatch"
        return None

    @staticmethod
    def announced_line(announced: dict[int, int], confirmed: set[int], ending: str) -> str:
        listing = " ".join(f"{tag:02X}/{length}" for tag, length in announced.items()) or "none"
        open_tags = [tag for tag in announced if tag not in confirmed]
        open_part = "" if not open_tags else "; not confirmed: " + " ".join(f"{t:02X}" for t in open_tags)
        return f"LifeLog announced: {listing}{open_part}; {ending}"

    # ---- the stream -------------------------------------------------------------------------------------------------

    @classmethod
    def _bulk_payload(cls, notifications: list[bytes]) -> bytes:
        payload = bytearray()
        for notification in notifications:
            if len(notification) > 1 and notification[0] == cls.BULK_PREFIX:
                payload += notification[1:]
        return bytes(payload)

    @classmethod
    def _chunks(cls, size: int, announced_lengths: dict[int, int], beyond_announced: bool = True) -> list[Span]:
        """The data chunks of a payload of ``size`` bytes as (start, end) pairs: each announced block is cut into chunks of at
        most 512 bytes, each followed by its 2-byte checksum; what follows the announced blocks is read the same way."""
        out: list[Span] = []
        pos = 0
        block_lengths = [announced_lengths.get(0, cls.HEADER_SIZE)] + [v for k, v in announced_lengths.items() if k != 0]
        for length in block_lengths:
            remaining = length
            while remaining > 0 and pos < size:
                take = min(cls.CHUNK_BYTES, remaining, size - pos)
                out.append((pos, pos + take))
                pos += take + cls.CHECKSUM_BYTES
                remaining -= take
        while beyond_announced and pos < size:
            left = size - pos
            take = cls.CHUNK_BYTES if left > cls.CHUNK_BYTES + cls.CHECKSUM_BYTES else max(0, left - cls.CHECKSUM_BYTES)
            if take > 0:
                out.append((pos, pos + take))
            pos += take + cls.CHECKSUM_BYTES
        return out

    @classmethod
    def _locate_frames(cls, stream: bytes, announced_lengths: dict[int, int]) -> dict[int, Span]:
        """Where each announced section starts: its 5-byte header (tag, int32 length) is searched for in the order the watch
        sends them; a section runs to the start of the next one found."""
        starts: dict[int, int] = {}
        search_from = cls.HEADER_SIZE
        for tag in cls.FRAME_ORDER:
            length = announced_lengths.get(tag)
            if length is None:
                continue
            needle = struct.pack("<Bi", tag, length)
            start = stream.find(needle, search_from)
            if start >= 0:
                starts[tag] = start
                search_from = start + cls.FRAME_HEADER_SIZE
        ordered = sorted(starts.items(), key=lambda item: item[1])
        spans: dict[int, Span] = {}
        for i, (tag, start) in enumerate(ordered):
            end = ordered[i + 1][1] if i + 1 < len(ordered) else len(stream)
            spans[tag] = (start, end)
        return spans

    @classmethod
    def _frame_body(cls, stream: bytes, spans: dict[int, Span], tag: int) -> bytes | None:
        span = spans.get(tag)
        if span is None:
            return None
        start = span[0] + cls.FRAME_HEADER_SIZE
        return stream[start : span[1]] if start <= span[1] else None

    @classmethod
    def _frame_records(cls, stream: bytes, spans: dict[int, Span], tag: int) -> list[tuple[int, int]]:
        body = cls._frame_body(stream, spans, tag)
        if body is None:
            return []
        return [struct.unpack_from("<HH", body, offset) for offset in range(0, len(body) - cls.RECORD_SIZE + 1, cls.RECORD_SIZE)]

    # ---- slots ------------------------------------------------------------------------------------------------------

    @classmethod
    def _add_step_slots(cls, records, slot_time, read_day, hourly, earlier, intervals) -> None:
        for index, (slot_steps, _) in enumerate(records):
            if slot_steps > cls.MAX_SLOT_VALUE:
                continue
            t = slot_time(index)
            hours = hourly if t.date() == read_day else earlier.setdefault(t.date(), [None] * cls.HOURS)
            hours[t.hour] = (hours[t.hour] or 0) + slot_steps
            intervals.append({"index": index, "steps": slot_steps, "time": t.isoformat()})

    @classmethod
    def _add_energy_slots(cls, records, slot_time, read_day, hourly_raw, earlier) -> None:
        for index, (raw, _) in enumerate(records):
            if raw > cls.MAX_SLOT_VALUE:
                continue
            t = slot_time(index)
            hours = hourly_raw if t.date() == read_day else earlier.setdefault(t.date(), [None] * cls.HOURS)
            hours[t.hour] = (hours[t.hour] or 0) + raw

    # ---- heart rate -------------------------------------------------------------------------------------------------

    @classmethod
    def _recent_heart_rate(cls, stream: bytes, spans: dict[int, Span]) -> HeartRateSamples | None:
        body = cls._frame_body(stream, spans, cls.TAG_HEART_RATE)
        if body is None:
            return None
        values = [body[i] for i in range(0, len(body), cls.RECORD_SIZE) if cls.MIN_BPM <= body[i] <= cls.MAX_BPM]
        if not values:
            return None
        return HeartRateSamples(count=len(values), minBpm=min(values), maxBpm=max(values), averageBpm=sum(values) // len(values))

    @classmethod
    def _heart_rate_slots(cls, stream: bytes, spans: dict[int, Span], utc_time: dt.datetime, zone: tzinfo | None) -> list[HeartRateSlot]:
        body = cls._frame_body(stream, spans, cls.TAG_HEART_RATE)
        if body is None:
            return []
        first = utc_time - dt.timedelta(minutes=utc_time.minute % cls.HR_SLOT_MINUTES)
        slots: list[HeartRateSlot] = []
        for i in range(len(body) // cls.RECORD_SIZE):
            bpm = body[i * cls.RECORD_SIZE]
            if not cls.MIN_BPM <= bpm <= cls.MAX_BPM:
                continue
            reliability = body[i * cls.RECORD_SIZE + 1]
            slots.append(
                HeartRateSlot(
                    time=to_local(first - dt.timedelta(minutes=cls.HR_SLOT_MINUTES * i), zone),
                    bpm=bpm,
                    reliability=reliability if reliability in cls.HR_RELIABILITY_STEPS else None,
                )
            )
        slots.reverse()
        return slots

    @classmethod
    def _valid_bpm(cls, body: bytes, offset: int) -> int | None:
        if len(body) < offset + 2:
            return None
        value = u16(body, offset)
        return value if cls.MIN_BPM <= value <= cls.MAX_BPM else None

    # ---- activity and closed days -----------------------------------------------------------------------------------

    @classmethod
    def _activity_of(cls, body: bytes, group_at: int) -> ActivitySeconds | None:
        first = group_at + 1
        if len(body) < first + cls.ACTIVITY_VALUES * 3 or body[group_at] != cls.ACTIVITY_TAG:
            return None
        values: list[int] = []
        for i in range(cls.ACTIVITY_VALUES):
            seconds = cls._hms_at(body, first + i * 3)
            if seconds is None:
                return None
            values.append(seconds)
        return ActivitySeconds(
            runSeconds=values[0],
            walkSeconds=values[1],
            cycleSeconds=values[2],
            sittingSeconds=values[3],
            otherSeconds=values[4],
            stillSeconds=values[5],
            activeSeconds=values[6],
        )

    @classmethod
    def closed_days(cls, body: bytes | None) -> list[ClosedDay]:
        """The finished days of the ``0x63`` section, oldest first (109-byte records)."""
        if body is None:
            return []
        days = [cls._closed_day(body[i * cls.CLOSED_DAY_BYTES : (i + 1) * cls.CLOSED_DAY_BYTES]) for i in range(len(body) // cls.CLOSED_DAY_BYTES)]
        return sorted((d for d in days if d is not None), key=lambda d: d.date)

    @classmethod
    def _closed_day(cls, r: bytes) -> ClosedDay | None:
        date = Bcd.date(r, 0)
        if date is None:
            return None

        def word32(at: int) -> int | None:
            value = u32(r, at)
            return value if value < 0xFFFFFFFE else None

        def word16(at: int) -> int | None:
            value = u16(r, at)
            return value if value < 0xFFFE else None

        def tagged(at: int, tag: int) -> bool:
            return r[at] == tag

        energy = None
        if tagged(cls.CLOSED_ENERGY_AT, cls.CLOSED_ENERGY_TAG):
            raw = word32(cls.CLOSED_ENERGY_AT + 1)
            energy = raw // cls.ENERGY_SCALE if raw is not None else None
        has_steps = tagged(cls.CLOSED_STEPS_AT, cls.CLOSED_STEPS_TAG)
        steps = None
        if has_steps:
            raw_steps = word32(cls.CLOSED_STEPS_AT + 1)
            steps = raw_steps if raw_steps is not None and raw_steps <= cls.MAX_DAY_STEPS else None
        hr = cls.CLOSED_HEART_RATE_AT
        zone_byte = signed(r[3])
        return ClosedDay(
            date=date,
            zoneQuarterHours=None if zone_byte in (-1, -2) else zone_byte,
            energyKcal=energy,
            steps=steps,
            stepGoal=word32(cls.CLOSED_STEPS_AT + 5) if has_steps else None,
            goalPercent=word16(cls.CLOSED_STEPS_AT + 9) if has_steps else None,
            activity=cls._activity_of(r, cls.CLOSED_ACTIVITY_AT),
            heartRate=(
                HeartRateSummary(
                    maxBpm=cls._valid_bpm(r, hr + 1),
                    minBpm=cls._valid_bpm(r, hr + 3),
                    restingBpm=cls._valid_bpm(r, hr + 5),
                )
                if tagged(hr, cls.CLOSED_HEART_RATE_TAG)
                else None
            ),
        )

    @staticmethod
    def _hms_at(body: bytes, offset: int) -> int | None:
        h, m, s = body[offset], body[offset + 1], body[offset + 2]
        return h * 3600 + m * 60 + s if m < 60 and s < 60 else None
