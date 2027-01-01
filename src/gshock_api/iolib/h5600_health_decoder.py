"""Pure decoder of the DW-H5600 LifeLog transfer. A port of H5600HealthDecoder, H5600SleepDecoder and
H5600BodyDecoder of the Kotlin library (GShockAPI)."""
from datetime import date, datetime, timedelta, timezone, tzinfo
import math
import struct

from gshock_api.model.h5600_health_data import (
    ActivitySeconds,
    BreathingSession,
    CardioStatus,
    ClosedDay,
    DatedHour,
    H5600HealthData,
    HeartRateSlot,
    HeartRateSamples,
    HeartRateSummary,
    SleepData,
    SleepNight,
    SleepStage,
    Spo2Reading,
    StairsRecord,
)
from gshock_api.model.step_counter_data import StepCounterData

BULK_PREFIX = 0x05
CHUNK_BYTES, CHECKSUM_BYTES, HEADER_SIZE, FRAME_HEADER_SIZE = 512, 2, 20, 5
HEADER_MAGIC = bytes([0x00, 0x0F, 0x00, 0x00, 0x00])
FRAME_ORDER = (0x65, 0x50, 0x51, 0x52, 0x53, 0x56, 0x57, 0x58, 0x59, 0x5A, 0x5B, 0x5C, 0x63, 0x72)
MAX_SLOT_VALUE, MAX_DAY_STEPS, ENERGY_SCALE = 65_500, 100_000, 128
CLOSED_DAY_BYTES, STAGE_RECORD_BYTES, NIGHT_RECORD_BYTES = 109, 2016, 55
STAGES = {-2: "awake", -3: "rem", -5: "light", -6: "deep"}


def _u16(data: bytes, at: int) -> int:
    return struct.unpack_from("<H", data, at)[0]


def _u32(data: bytes, at: int) -> int:
    return struct.unpack_from("<I", data, at)[0]


def _records(body: bytes, size: int) -> list[bytes]:
    return [body[i * size:(i + 1) * size] for i in range(len(body) // size)]


def _bcd(byte: int) -> int | None:
    high, low = divmod(byte, 16)
    return None if high > 9 or low > 9 else high * 10 + low


def _u8(byte: int) -> int | None:
    return byte if byte < 0xFE else None


def _bcd_date(data: bytes, at: int = 0) -> date | None:
    year, month, day = (_bcd(b) for b in data[at:at + 3])
    if year is None or month is None or day is None:
        return None
    try:
        return date(2000 + year, month, day)
    except ValueError:
        return None


def _bcd_datetime(data: bytes, with_seconds: bool = False) -> datetime | None:
    day = _bcd_date(data)
    hour, minute = _bcd(data[3]), _bcd(data[4])
    second = _bcd(data[5]) if with_seconds else 0
    if day is None or hour is None or minute is None or second is None:
        return None
    try:
        return datetime(day.year, day.month, day.day, hour, minute, second)
    except ValueError:
        return None


def _local(utc: datetime, zone: tzinfo | None) -> datetime:
    """A naive UTC time as naive local time (zone None: the system's zone)."""
    return utc.replace(tzinfo=timezone.utc).astimezone(zone).replace(tzinfo=None)


def crc16_kermit(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc


def _bulk_payload(notifications: list[bytes]) -> bytes:
    return b"".join(n[1:] for n in notifications if len(n) > 1 and n[0] == BULK_PREFIX)


def _chunks(size: int, announced: dict[int, int], beyond: bool = True) -> list[tuple[int, int]]:
    """(start, end) of each data chunk; a 2-byte checksum follows each one."""
    out: list[tuple[int, int]] = []
    pos = 0
    lengths = [announced.get(0, HEADER_SIZE)] + [v for k, v in announced.items() if k != 0]
    for remaining in lengths:
        while remaining > 0 and pos < size:
            take = min(CHUNK_BYTES, remaining, size - pos)
            out.append((pos, pos + take))
            pos += take + CHECKSUM_BYTES
            remaining -= take
    while beyond and pos < size:
        left = size - pos
        take = CHUNK_BYTES if left > CHUNK_BYTES + CHECKSUM_BYTES else max(0, left - CHECKSUM_BYTES)
        if take > 0:
            out.append((pos, pos + take))
        pos += take + CHECKSUM_BYTES
    return out


def lifelog_stream(notifications: list[bytes], announced: dict[int, int]) -> bytes:
    raw = _bulk_payload(notifications)
    return bytes(b ^ 0xFF for start, end in _chunks(len(raw), announced) for b in raw[start:end])


def checksum_failure(notifications: list[bytes], announced: dict[int, int]) -> str | None:
    raw = _bulk_payload(notifications)
    for index, (start, end) in enumerate(_chunks(len(raw), announced, beyond=False)):
        if end + CHECKSUM_BYTES > len(raw):
            return None
        if crc16_kermit(raw[start:end]) != _u16(raw, end):
            return f"LifeLog chunk {index + 1} checksum mismatch"
    return None


def _frames(stream: bytes, announced: dict[int, int]) -> dict[int, bytes]:
    """The body of each announced frame, by tag."""
    starts: list[tuple[int, int]] = []
    search_from = HEADER_SIZE
    for tag in FRAME_ORDER:
        if tag not in announced:
            continue
        start = stream.find(bytes([tag]) + announced[tag].to_bytes(4, "little"), search_from)
        if start >= 0:
            starts.append((start, tag))
            search_from = start + FRAME_HEADER_SIZE
    starts.sort()
    ends = [s for s, _ in starts[1:]] + [len(stream)]
    return {tag: stream[start + FRAME_HEADER_SIZE:end] for (start, tag), end in zip(starts, ends)}


def _bpm(body: bytes, at: int) -> int | None:
    if len(body) < at + 2:
        return None
    value = _u16(body, at)
    return value if 30 <= value <= 220 else None


def _activity(body: bytes, at: int) -> ActivitySeconds | None:
    if len(body) < at + 22 or body[at] != 0x62:
        return None
    values = []
    for offset in range(at + 1, at + 22, 3):
        h, m, s = body[offset:offset + 3]
        if m >= 60 or s >= 60:
            return None
        values.append(h * 3600 + m * 60 + s)
    return ActivitySeconds(*values)


def _closed_day(r: bytes) -> ClosedDay | None:
    day = _bcd_date(r)
    if day is None:
        return None

    def u32(at: int) -> int | None:
        value = _u32(r, at)
        return value if value < 0xFFFFFFFE else None

    energy = u32(5) if r[4] == 0x5D else None
    steps = goal = percent = None
    if r[9] == 0x5C:
        steps, goal = u32(10), u32(14)
        steps = steps if steps is not None and steps <= MAX_DAY_STEPS else None
        percent = _u16(r, 18) if _u16(r, 18) < 0xFFFE else None
    heart = HeartRateSummary(_bpm(r, 100), _bpm(r, 102), _bpm(r, 104)) if r[99] == 0x5E else None
    zone = r[3] if r[3] not in (0xFF, 0xFE) else None
    return ClosedDay(
        day, zone, None if energy is None else energy // ENERGY_SCALE, steps, goal, percent, _activity(r, 25), heart
    )


def _night(r: bytes, zone: tzinfo | None) -> tuple[SleepNight, datetime | None] | None:
    record_date = _bcd_date(r)
    if record_date is None:
        return None

    def u16(at: int) -> int | None:
        value = _u16(r, at)
        return value if value < 0xFE00 else None

    def decimal(at: int) -> float | None:
        value = struct.unpack_from("<f", r, at)[0]
        return value if math.isfinite(value) and 0 < value < 80 else None

    def minutes(at: int) -> int | None:
        h, m = _u8(r[at]), _u8(r[at + 1])
        return None if h is None or m is None or m >= 60 else h * 60 + m

    def clock(at: int) -> datetime | None:
        h, m = _u8(r[at]), _u8(r[at + 1])
        if h is None or m is None or h >= 24 or m >= 60:
            return None
        return datetime(record_date.year, record_date.month, record_date.day, h, m)

    def within(value: int | None, low: int, high: int) -> int | None:
        return value if value is not None and low <= value <= high else None

    fell, woke = clock(48), clock(50)
    if fell is not None and woke is not None and woke < fell:
        woke += timedelta(days=1)
    local_fell = None if fell is None else _local(fell, zone)
    local_woke = None if woke is None else _local(woke, zone)
    raw_zone = r[3]
    zone_quarter_hours = raw_zone if raw_zone not in (0xFF, 0xFE) else None
    night = SleepNight(
        date=record_date if local_woke is None else local_woke.date(),
        zone_quarter_hours=zone_quarter_hours,
        sleep_score=within(_u8(r[30]), 1, 100),
        recharge_status=within(_u8(r[5]), 1, 6),
        recharge_level=_u8(r[6]),
        fell_asleep=local_fell,
        woke_up=local_woke,
        total_sleep_minutes=minutes(34),
        deep_minutes=minutes(44),
        light_minutes=minutes(46),
        rem_minutes=minutes(42),
        awake_minutes=_u8(r[40]),
        heart_rate_night=within(_u8(r[12]), 20, 250),
        heart_rate_baseline=within(_u8(r[13]), 20, 250),
        heart_rate_variability=u16(18),
        breathing_rate=decimal(22),
        breathing_baseline=decimal(26),
    )
    return night, fell


def _is_empty(n: SleepNight) -> bool:
    return all(
        v is None
        for v in (
            n.sleep_score, n.recharge_status, n.recharge_level, n.fell_asleep, n.woke_up,
            n.total_sleep_minutes, n.deep_minutes, n.light_minutes, n.rem_minutes,
            n.heart_rate_night, n.breathing_rate,
        )
    )


def _stages(record: bytes, start: datetime, zone: tzinfo | None) -> list[SleepStage]:
    if _bcd_datetime(record, with_seconds=True) is None:
        return []
    stages = []
    for pair in range(250):
        seconds, code = struct.unpack_from("<Ii", record, 8 + pair * 8)
        if seconds == 0xFFFFFFFE:
            break
        if code in STAGES and seconds <= 48 * 3600:
            stages.append(SleepStage(_local(start + timedelta(seconds=seconds), zone), STAGES[code]))
    return sorted(stages, key=lambda s: s.time)


def decode_sleep(stage_body: bytes, night_body: bytes, zone: tzinfo | None = None) -> SleepData:
    read = [_night(r, zone) for r in _records(night_body, NIGHT_RECORD_BYTES)]
    by_night = {}
    for record, night in zip(_records(stage_body, STAGE_RECORD_BYTES), read):
        if night is not None and night[1] is not None:
            stages = _stages(record, night[1], zone)
            if stages:
                by_night[night[0].date] = stages
    nights = sorted((n[0] for n in read if n is not None and not _is_empty(n[0])), key=lambda n: n.date)
    return SleepData(nights=nights, stages_by_night=by_night)


def _spo2(body: bytes) -> list[Spo2Reading]:
    out = []
    for r in _records(body, 10):
        time, percent = _bcd_datetime(r), _u8(r[6])
        if time is not None and percent is not None and 50 <= percent <= 100:
            out.append(Spo2Reading(time, percent))
    return sorted(out, key=lambda x: x.time)


def _breathing(body: bytes) -> list[BreathingSession]:
    out = []
    for r in _records(body, 15):
        time = _bcd_datetime(r)
        if time is not None:
            out.append(BreathingSession(time, [_u8(b) for b in r[6:14]]))
    return sorted(out, key=lambda x: x.time)


def _cardio_block(data: bytes, at: int, day: date) -> CardioStatus | None:
    if len(data) < at + 9:
        return None
    ratio = struct.unpack_from("<f", data, at)[0]
    ratio = ratio if math.isfinite(ratio) and 0 <= ratio <= 9.99 else None
    feedback = data[at + 4] if 1 <= data[at + 4] <= 4 else None
    strain, tolerance = (v if v <= 999 else None for v in (_u16(data, at + 5), _u16(data, at + 7)))
    if ratio is None and feedback is None and strain is None and tolerance is None:
        return None
    return CardioStatus(day, ratio, feedback, strain, tolerance)


def _cardio(body: bytes, current_stats: bytes, today: date) -> CardioStatus | None:
    """The value of today (in the current statistics), else the newest closed record."""
    sizes = {0x5D: 4, 0x5C: 10, 0x5B: 9, 0x60: 4, 0x62: 21, 0x61: 49, 0x5E: 6}
    at = 0
    while at < len(current_stats):
        tag = current_stats[at]
        size = sizes.get(tag)
        if size is None or at + 1 + size > len(current_stats):
            break
        if tag == 0x5B:
            now = _cardio_block(current_stats, at + 1, today)
            if now is not None:
                return now
            break
        at += 1 + size
    found = [_cardio_block(r, 4, d) for r in _records(body, 14) if (d := _bcd_date(r)) is not None]
    return max((c for c in found if c is not None), key=lambda c: c.date, default=None)


def _stairs(body: bytes) -> list[StairsRecord]:
    out = []
    for r in _records(body, 12):
        time, up, down = _bcd_datetime(r, with_seconds=True), _u16(r, 8), _u16(r, 10)
        if time is not None and up < 0xFFFE and down < 0xFFFE:
            out.append(StairsRecord(time, up, down))
    return sorted(out, key=lambda x: x.time)


def decode(
    notifications: list[bytes],
    announced: dict[int, int],
    zone: tzinfo | None = None,
    step_goal: int | None = None,
    watch_condition: bytes | None = None,
) -> StepCounterData | None:
    stream = lifelog_stream(notifications, announced)
    if len(stream) < HEADER_SIZE or stream[:5] != HEADER_MAGIC:
        return None
    try:
        utc = datetime(2000 + stream[5], stream[6], stream[7], stream[8], stream[9])
    except ValueError:
        return None
    now = _local(utc, zone)
    steps = _u16(stream, 14)
    readable = stream[16] == 0 and stream[17] == 0 and steps <= MAX_DAY_STEPS
    warnings = []
    if not readable:
        warnings.append("header step total not reported: header layout not recognised")
    failure = checksum_failure(notifications, announced)
    if failure:
        warnings.append(failure)
    frames = _frames(stream, announced)

    # Five-minute slots, newest first: steps and energy (kcal x 128) summed per local day and hour.
    step_days: dict[date, dict[int, int]] = {}
    energy_days: dict[date, dict[int, int]] = {}
    intervals = []
    for tag, days in ((0x50, step_days), (0x51, energy_days)):
        for index, record in enumerate(_records(frames.get(tag, b""), 4)):
            value = _u16(record, 0)
            if value > MAX_SLOT_VALUE:
                continue
            time = _local(utc - timedelta(minutes=5 * index), zone)
            hours = days.setdefault(time.date(), {})
            hours[time.hour] = hours.get(time.hour, 0) + value
            if tag == 0x50:
                intervals.append({"index": index, "steps": value})

    def kcal_of(raw: dict[int, int]) -> dict[int, int]:
        out, total, shown = {}, 0, 0
        for hour in sorted(raw):
            total += raw[hour]
            end = (total + ENERGY_SCALE // 2) // ENERGY_SCALE
            out[hour], shown = end - shown, end
        return out

    today = now.date()
    hourly = [step_days.get(today, {}).get(h) for h in range(24)]
    today_kcal = kcal_of(energy_days.get(today, {}))
    earlier = []
    for day in sorted((set(step_days) | set(energy_days)) - {today}):
        kcal = kcal_of(energy_days.get(day, {}))
        for hour in sorted(set(step_days.get(day, {})) | set(kcal)):
            earlier.append(DatedHour(day, hour, step_days.get(day, {}).get(hour), kcal.get(hour)))

    heart_body = frames.get(0x52, b"")
    first = utc - timedelta(minutes=utc.minute % 2)
    slots = []
    for i, record in enumerate(_records(heart_body, 4)):
        if 30 <= record[0] <= 220:
            reliability = record[1] if record[1] in (0, 25, 50, 75, 100) else None
            slots.append(HeartRateSlot(_local(first - timedelta(minutes=2 * i), zone), record[0], reliability))
    slots.reverse()

    recent_values = [
        record[0]
        for record in _records(heart_body, 4)
        if 30 <= record[0] <= 220
    ]
    recent = (
        HeartRateSamples(
            count=len(recent_values),
            min_bpm=min(recent_values),
            max_bpm=max(recent_values),
            average_bpm=sum(recent_values) // len(recent_values),
        )
        if recent_values
        else None
    )

    stats = frames.get(0x65)
    closed = [d for d in map(_closed_day, _records(frames.get(0x63, b""), CLOSED_DAY_BYTES)) if d is not None]
    health = H5600HealthData(
        energy_kcal=_u16(stream, 18),
        step_goal=step_goal,
        heart_rate=None if stats is None else HeartRateSummary(_bpm(stats, 88), _bpm(stats, 90), _bpm(stats, 92)),
        recent_heart_rate=recent,
        life_log_pending=(
            bool(watch_condition[9]) if watch_condition is not None and len(watch_condition) > 9 else None
        ),
        activity_log_pending=(
            watch_condition[7] in (1, 2) if watch_condition is not None and len(watch_condition) > 7 else None
        ),
        heart_rate_slots=slots,
        activity=None if stats is None else _activity(stats, 15),
        sleep=decode_sleep(frames.get(0x53, b""), frames.get(0x5A, b""), zone),
        spo2=_spo2(frames.get(0x59, b"")),
        breathing_sessions=_breathing(frames.get(0x58, b"")),
        cardio=_cardio(frames.get(0x5B, b""), stats or b"", today),
        stairs=_stairs(frames.get(0x57, b"")),
        closed_days=sorted(closed, key=lambda d: d.date),
        hourly_kcal=[today_kcal.get(h) for h in range(24)],
        earlier_hours=earlier,
    )
    return StepCounterData(
        timestamp=now,
        day_of_week=now.weekday(),
        month=now.month,
        day_of_month=now.day,
        hourly_steps=list(hourly),
        hourly_by_hour=hourly,
        hourly_intervals=intervals,
        current_day_steps=steps if readable else None,
        raw=stream,
        warnings=warnings,
        h5600=health,
    )
