from __future__ import annotations

import datetime as dt
import struct
from typing import Any

from gshock_api.model.h5600_health_data import (
    ActivitySeconds,
    ClosedDay,
    H5600HealthData,
    HeartRateSamples,
    HeartRateSlot,
    HeartRateSummary,
)
from gshock_api.model.step_counter_data import StepCounterData


class H5600HealthDecoder:
    """Decodes one complete DW-H5600 LifeLog transfer into StepCounterData with H5600HealthData.

    Pure functional core: no BLE, no I/O.
    """

    BULK_PREFIX: int = 0x05
    CHECKSUM_BYTES: int = 2
    CHUNK_BYTES: int = 512
    HEADER_SIZE: int = 20
    FRAME_HEADER_SIZE: int = 5
    RECORD_SIZE: int = 4
    SLOT_MINUTES: int = 5
    HR_SLOT_MINUTES: int = 2

    MAX_SLOT_VALUE: int = 65500
    ENERGY_SCALE: int = 128
    MAX_DAY_STEPS: int = 100000
    MIN_BPM: int = 30
    MAX_BPM: int = 220

    TAG_STEPS: int = 0x50
    TAG_ENERGY: int = 0x51
    TAG_HEART_RATE: int = 0x52
    TAG_SLEEP_STAGES: int = 0x53
    TAG_ACTIVITY: int = 0x56
    TAG_STAIRS: int = 0x57
    TAG_BREATHING: int = 0x58
    TAG_SPO2: int = 0x59
    TAG_NIGHT: int = 0x5A
    TAG_CARDIO: int = 0x5B
    TAG_CLOSED_DAYS: int = 0x63
    TAG_CURRENT_STATS: int = 0x65

    HEADER_MAGIC: bytes = b"\x00\x0f\x00\x00\x00"
    FRAME_ORDER: list[int] = [0x65, 0x50, 0x51, 0x52, 0x53, 0x56, 0x57, 0x58, 0x59, 0x5A, 0x5B, 0x5C, 0x63, 0x72]

    @classmethod
    def life_log_stream(cls, notifications: list[bytes], announced_lengths: dict[int, int]) -> bytes:
        payload = bytearray()
        for n in notifications:
            if n and n[0] == cls.BULK_PREFIX:
                payload.extend(n[1:])
        raw = bytes(payload)

        out = bytearray()
        pos = 0
        block_lengths = [announced_lengths.get(0, cls.HEADER_SIZE)] + [
            l for k, l in announced_lengths.items() if k != 0
        ]
        for length in block_lengths:
            remaining = length
            while remaining > 0 and pos < len(raw):
                take = min(cls.CHUNK_BYTES, remaining, len(raw) - pos)
                out.extend(raw[pos : pos + take])
                pos += take + cls.CHECKSUM_BYTES
                remaining -= take

        while pos < len(raw):
            left = len(raw) - pos
            take = min(cls.CHUNK_BYTES, left - cls.CHECKSUM_BYTES) if left > cls.CHUNK_BYTES + cls.CHECKSUM_BYTES else max(0, left - cls.CHECKSUM_BYTES)
            out.extend(raw[pos : pos + take])
            pos += take + cls.CHECKSUM_BYTES

        return bytes(b ^ 0xFF for b in out)

    @classmethod
    def decode(
        cls,
        notifications: list[bytes],
        announced_lengths: dict[int, int],
        tz_offset_h: int = -4,
        step_goal: int | None = None,
        watch_condition: bytes | None = None,
    ) -> StepCounterData | None:
        stream = cls.life_log_stream(notifications, announced_lengths)
        if len(stream) < cls.HEADER_SIZE or stream[: len(cls.HEADER_MAGIC)] != cls.HEADER_MAGIC:
            return None

        y, mo, d, h, mi = stream[5], stream[6], stream[7], stream[8], stream[9]
        t_utc = dt.datetime(2000 + y, mo, d, h, mi, tzinfo=dt.timezone.utc)
        tz_local = dt.timezone(dt.timedelta(hours=tz_offset_h))
        t_local = t_utc.astimezone(tz_local).replace(tzinfo=None)

        steps = struct.unpack_from("<H", stream, 14)[0]
        steps_readable = stream[16] == 0 and stream[17] == 0 and steps <= cls.MAX_DAY_STEPS
        energy_raw = struct.unpack_from("<H", stream, 18)[0]

        spans = cls._locate_frames(stream, announced_lengths)
        warnings = ["header step total is not verified against the app on every day"]
        if not steps_readable:
            warnings.append("header step total not reported: header layout not recognised")

        step_records = cls._frame_records(stream, spans, cls.TAG_STEPS)
        energy_records = cls._frame_records(stream, spans, cls.TAG_ENERGY)

        hourly: list[int | None] = [None] * 24
        hourly_kcal: list[int | None] = [None] * 24
        intervals: list[dict[str, Any]] = []

        for index, (slot_steps, _) in enumerate(step_records):
            if slot_steps > cls.MAX_SLOT_VALUE:
                continue
            slot_time = t_local - dt.timedelta(minutes=cls.SLOT_MINUTES * index)
            if slot_time.date() == t_local.date():
                hr = slot_time.hour
                hourly[hr] = (hourly[hr] or 0) + slot_steps
            intervals.append({"index": index, "steps": slot_steps, "time": slot_time.isoformat()})

        for index, (raw, _) in enumerate(energy_records):
            if raw > cls.MAX_SLOT_VALUE:
                continue
            slot_time = t_local - dt.timedelta(minutes=cls.SLOT_MINUTES * index)
            if slot_time.date() == t_local.date():
                hr = slot_time.hour
                hourly_kcal[hr] = (hourly_kcal[hr] or 0) + raw // cls.ENERGY_SCALE

        hr_samples = cls._recent_heart_rate(stream, spans)
        ds_info = cls._daily_summary_from_63(stream, spans)

        life_pending = watch_condition[9] != 0 if (watch_condition and len(watch_condition) > 9) else None
        act_pending = watch_condition[8] != 0 if (watch_condition and len(watch_condition) > 8) else None

        h5600_data = H5600HealthData(
            energyKcal=energy_raw // cls.ENERGY_SCALE,
            heartRate=HeartRateSummary(
                maxBpm=ds_info.get("max_hr") if ds_info else None,
                minBpm=ds_info.get("min_hr") if ds_info else None,
                restingBpm=ds_info.get("resting_hr") if ds_info else None,
            ),
            recentHeartRate=hr_samples,
            stepGoal=step_goal,
            hourlyKcal=hourly_kcal,
            lifeLogPending=life_pending,
            activityLogPending=act_pending,
        )

        return StepCounterData(
            timestamp=t_local,
            day_of_week=(t_local.weekday() + 1) % 7,
            month=t_local.month,
            day_of_month=t_local.day,
            hourly_steps=hourly,
            daily_history=[],
            current_day_steps=steps if steps_readable else None,
            hourly_by_hour=hourly,
            hourly_intervals=intervals,
            raw=stream,
            warnings=warnings,
            h5600=h5600_data,
        )

    @classmethod
    def _locate_frames(cls, stream: bytes, announced_lengths: dict[int, int]) -> dict[int, tuple[int, int]]:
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

        ordered = sorted(starts.items(), key=lambda kv: kv[1])
        ends: dict[int, tuple[int, int]] = {}
        for i, (tag, start) in enumerate(ordered):
            end = ordered[i + 1][1] if i + 1 < len(ordered) else len(stream)
            ends[tag] = (start, end)
        return ends

    @classmethod
    def _frame_body(cls, stream: bytes, spans: dict[int, tuple[int, int]], tag: int) -> bytes | None:
        span = spans.get(tag)
        if not span:
            return None
        start, end = span
        from_idx = start + cls.FRAME_HEADER_SIZE
        return stream[from_idx:end] if from_idx <= end else None

    @classmethod
    def _frame_records(cls, stream: bytes, spans: dict[int, tuple[int, int]], tag: int) -> list[tuple[int, int]]:
        body = cls._frame_body(stream, spans, tag)
        if not body:
            return []
        recs = []
        for i in range(0, len(body) - cls.RECORD_SIZE + 1, cls.RECORD_SIZE):
            val, flag = struct.unpack_from("<HH", body, i)
            recs.append((val, flag))
        return recs

    @classmethod
    def _recent_heart_rate(cls, stream: bytes, spans: dict[int, tuple[int, int]]) -> HeartRateSamples | None:
        body = cls._frame_body(stream, spans, cls.TAG_HEART_RATE)
        if not body:
            return None
        values = [body[i] for i in range(0, len(body) - 3, cls.RECORD_SIZE) if cls.MIN_BPM <= body[i] <= cls.MAX_BPM]
        if not values:
            return None
        return HeartRateSamples(
            count=len(values),
            minBpm=min(values),
            maxBpm=max(values),
            averageBpm=sum(values) // len(values),
        )

    @classmethod
    def _daily_summary_from_63(cls, stream: bytes, spans: dict[int, tuple[int, int]]) -> dict[str, Any] | None:
        body = cls._frame_body(stream, spans, cls.TAG_CLOSED_DAYS)
        if not body:
            return None
        pos_5e = body.find(b"\x5e")
        if pos_5e >= 0 and pos_5e + 7 < len(body):
            return {
                "max_hr": body[pos_5e + 1] if cls.MIN_BPM <= body[pos_5e + 1] <= cls.MAX_BPM else None,
                "min_hr": body[pos_5e + 3] if cls.MIN_BPM <= body[pos_5e + 3] <= cls.MAX_BPM else None,
                "resting_hr": body[pos_5e + 5] if cls.MIN_BPM <= body[pos_5e + 5] <= cls.MAX_BPM else None,
                "spo2_pct": body[pos_5e + 7] if 50 <= body[pos_5e + 7] <= 100 else None,
            }
        return None
