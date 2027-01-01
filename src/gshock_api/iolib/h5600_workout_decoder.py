"""Pure decoder of the DW-H5600 workout records. A port of the H5600Workout* files of GShockAPI."""
from datetime import datetime
import math
import struct

from gshock_api.iolib.h5600_health_decoder import crc16_kermit
from gshock_api.model.h5600_workout import SPORTS, Workout

BLOCK_SIZE = 4096
END = 0xFFFFFFFF


class ChunkAssembler:
    """Collects a read: chunks, each with a CRC, grouped in sectors that are confirmed or dropped."""

    def __init__(self, total: int, chunk: int) -> None:
        self.total, self.chunk = total, chunk
        self.committed = bytearray()
        self.drop_sector()

    def drop_sector(self) -> None:
        self.pending = bytearray()
        self.sector = bytearray()
        self.corrupt = False

    def feed(self, data: bytes) -> None:
        self.pending += data
        while not self.corrupt:
            take = min(self.chunk, self.total - len(self.committed) - len(self.sector))
            if take <= 0 or len(self.pending) < take + 2:
                return
            if crc16_kermit(self.pending[:take]) != struct.unpack_from("<H", self.pending, take)[0]:
                self.corrupt = True
                return
            self.sector += bytes(b ^ 0xFF for b in self.pending[:take])
            del self.pending[:take + 2]

    def end_sector(self) -> bool:
        if self.corrupt or self.pending:
            return False
        self.committed += self.sector
        self.sector = bytearray()
        return True

    def result(self) -> bytes | None:
        if self.sector and not self.end_sector():
            return None
        return bytes(self.committed[:self.total]) if len(self.committed) >= self.total else None


# Group header: a clear bit means "slot used" (from byte 0) or "already fetched" (from byte 525).
def _clear_bits(header: bytes, base: int) -> list[int]:
    return [i for i in range(100) if base + i // 8 < len(header) and not header[base + i // 8] >> (i % 8) & 1]


def used_slots(header: bytes) -> list[int]:
    return _clear_bits(header, 0)


def fetched_slots(header: bytes) -> set[int]:
    return set(_clear_bits(header, 525))


def fetched_mark(fetched: set[int], none_left: bool) -> bytes:
    mask = bytearray([0xFF] * 13)
    for slot in fetched:
        mask[slot // 8] &= ~(1 << slot % 8) & 0xFF
    return bytes([0x07, 1 if none_left else 0]) + bytes(mask)


def next_address(block: bytes) -> int | None:
    if len(block) < 11:
        return None
    address = struct.unpack_from("<I", block, 7)[0]
    return None if address == END else address


def join_blocks(blocks: list[bytes]) -> bytes:
    out = bytearray()
    for block in blocks:
        if len(block) >= 16:
            used = min(struct.unpack_from("<H", block, 2)[0], min(len(block), BLOCK_SIZE) - 16)
            out += block[16:16 + used]
    return bytes(out)


def _bcd(byte: int) -> int | None:
    high, low = divmod(byte, 16)
    return None if high > 9 or low > 9 else high * 10 + low


def _time(data: bytes, at: int) -> datetime | None:
    parts = [_bcd(b) for b in data[at:at + 7]]
    if None in parts:
        return None
    try:
        return datetime(parts[1] * 100 + parts[0], *parts[2:])
    except ValueError:
        return None


def _duration(hours: int, minute: int, second: int) -> int | None:
    m, s = _bcd(minute), _bcd(second)
    return None if m is None or s is None or hours is None else hours * 3600 + m * 60 + s


SIZES = {"u8": 1, "i8": 1, "u16": 2, "i16": 2, "ms": 2, "hms": 3, "hr3": 3, "u32": 4, "f": 4, "d": 8}


def _tokens(spec: str) -> list[tuple[str, str]]:
    return [(t.split(":")[0], t.partition(":")[2]) for t in spec.split()]


def layout_size(spec: str) -> int:
    return sum(int(name) if kind == "skip" else SIZES[kind] for kind, name in _tokens(spec))


def read_layout(spec: str, data: bytes, at: int) -> dict[str, float]:
    """The named values; those the watch marks as "no data" are left out."""
    out: dict[str, float] = {}
    for kind, name in _tokens(spec):
        if kind == "skip":
            at += int(name)
            continue
        raw = data[at:at + SIZES[kind]]
        at += len(raw)
        if kind in ("u8", "u16", "u32"):
            value = int.from_bytes(raw, "little")
            if value < (1 << 8 * len(raw)) - 2:
                out[name] = value
        elif kind in ("i8", "i16"):
            value = int.from_bytes(raw, "little", signed=True)
            if value < (1 << 8 * len(raw) - 1) - 2:
                out[name] = value
        elif kind in ("f", "d"):
            value = struct.unpack("<" + kind, raw)[0]
            if math.isfinite(value):
                out[name] = value
        elif kind == "hr3":
            out.update({k: v for k, v in zip(("hr_avg", "hr_max", "hr_min"), raw) if v < 254})
        else:  # "ms" or "hms", BCD
            digits = [_bcd(b) for b in raw]
            if None not in digits:
                seconds = 0
                for digit in digits:
                    seconds = seconds * 60 + digit
                out[name] = seconds
    return out


FUEL = "f:fuel_carbs f:fuel_protein f:fuel_fat"
FIX = "u8:heart_rate u8:hr_reliability i16:altitude"
POSITION = "d:latitude d:longitude"
RUNNING_FORM = " ".join(
    f"u16:{n}" for n in (
        "cadence_l cadence_r stride_l stride_r contact_l contact_r flight_l flight_r share_l share_r "
        "vertical_l vertical_r drop_l drop_r stiffness_l stiffness_r asymmetry"
    ).split()
)
HEAD_LAP = "f:distance ms:pace"

# Lap and sample layouts by sport family.
LAPS = {
    1: f"{HEAD_LAP} hr3 u16:ascent u16:descent u16:cadence u16:stride f:total_distance u8:pause u16:contact_l "
       "u16:contact_r u16:share_l u16:share_r u16:vertical_l u16:vertical_r u16:stiffness_l u16:stiffness_r "
       "u16:drop_l u16:drop_r i16:asymmetry skip:4 u16:stride_l u16:stride_r",
    4: f"{HEAD_LAP} hr3 u16:ascent u16:descent u16:cadence u16:stride f:total_distance",
    5: f"{HEAD_LAP} f:speed hr3 u16:ascent u16:descent u16:cadence u16:stride f:total_distance u8:pause "
       "i16:cadence_diff skip:6 i16:cadence_ratio",
    9: f"{HEAD_LAP} f:speed f:total_distance u8:stroke_kind u16:strokes u16:swolf_free u16:swolf_breast "
       "u16:swolf_back u16:swolf_fly",
    10: f"{HEAD_LAP} f:speed f:total_distance u16:strokes",
    12: f"{HEAD_LAP} hr3 u16:ascent u16:descent f:total_distance",
    13: "f:distance f:speed hr3 u16:ascent u16:descent f:total_distance",
    14: "hr3",
}
SAMPLES = {
    1: f"ms:pace {FIX} u16:cadence {POSITION} f:total_distance u16:stride {FUEL} u32:analysis_ms {RUNNING_FORM} "
       "u8:form_status",
    4: f"ms:pace {FIX} u16:cadence {POSITION} f:total_distance u16:stride {FUEL}",
    5: f"ms:pace {FIX} u16:cadence {POSITION} f:speed f:total_distance u16:stride {FUEL} u32:analysis_ms "
       "u16:walk_a u16:walk_b i16:walk_c i16:walk_d u16:walk_form u8:form_status",
    10: f"ms:pace {POSITION} f:total_distance",
    12: f"ms:pace {FIX} {POSITION} f:total_distance {FUEL}",
    13: f"{FIX} {POSITION} f:speed f:total_distance {FUEL}",
    14: f"u8:heart_rate u8:hr_reliability {FUEL}",
}

# The summary in the workout's header, from byte 69.
T = "u8:type hms:total_seconds"
DIST = "f:distance"
PACE = "ms:pace_avg ms:pace_fastest ms:pace_slowest"
SPEED = "f:speed_avg f:speed_max"
KCAL = "u32:kcal u8:fuel_carbs u8:fuel_protein u8:fuel_fat"
LOAD = "u16:cardio_load i8:load_feedback"
ALT = "i16:altitude_high i16:altitude_low u32:ascent u32:descent"
CADENCE = "u16:cadence_avg u16:cadence_max u16:stride"
CAL = "skip:17"
PROFILE = "u8:age u16:birth_year u8:birth_month u8:birth_day u8:male u16:height u16:weight u8:hand"
TAIL = "u8:background u8:bed_h u8:bed_m u8:wake_h u8:wake_m u8:hr_highest u8:hr_rest u8:vo2max"
SWIM = "u32:strokes u32:strokes_per_lap u16:swolf_avg u16:swolf_best skip:68"
BIKING = f"{T} {DIST} {SPEED} {KCAL} {LOAD} hr3 {ALT} u16:laps {PROFILE} {TAIL}"
GYM = f"{T} {KCAL} {LOAD} hr3 u16:laps {PROFILE} {TAIL}"
SWIMMING = f"{T} {DIST} {PACE} u32:kcal u16:laps {PROFILE} {TAIL} {SWIM}"
SUMMARIES = {
    1: f"{T} {DIST} {PACE} {KCAL} {LOAD} u8:running_index u8:running_rating hr3 {ALT} {CADENCE} u16:vertical "
       f"u16:laps {CAL} {PROFILE} {TAIL}",
    4: f"{T} {DIST} {PACE} {KCAL} {LOAD} hr3 {ALT} {CADENCE} u16:laps {PROFILE} {TAIL}",
    5: f"{T} {DIST} {PACE} {SPEED} {KCAL} {LOAD} hr3 {ALT} {CADENCE} u16:laps {CAL} {PROFILE} {TAIL}",
    12: f"{T} {DIST} {PACE} {KCAL} {LOAD} hr3 {ALT} u16:laps {PROFILE} {TAIL}",
    8: BIKING, 13: BIKING, 11: GYM, 14: GYM, 9: SWIMMING, 10: SWIMMING,
}


def family(sport: int) -> int | None:
    if sport in (1, 2, 3):
        return 1
    if sport in (5, 6, 7):
        return 5
    return sport if sport == 4 or 8 <= sport <= 14 else None


def parse_header(header: bytes) -> dict | None:
    if len(header) < 256:
        return None

    def u32(at: int) -> int:
        return struct.unpack_from("<I", header, at)[0]

    return {
        "sport": header[0],
        "has_gps": bool(header[1] & 0x02),
        "version": struct.unpack_from("<H", header, 2)[0] & 0x7FFF,
        "format_version": struct.unpack_from("<H", header, 2)[0] & 0x7FFF,
        "data_bytes": u32(10),
        "lap_bytes": u32(18),
        "minute_lap_bytes": u32(26),
        "utc_offset_raw": struct.unpack_from("<b", header, 32)[0],
        "start": _time(header, 33),
        "end": _time(header, 40),
        "data_address": u32(47),
        "lap_address": u32(51),
        "minute_lap_address": u32(55),
        "raw": bytes(header[:256]),
    }


def _summary(header: dict, kind: int) -> dict[str, float]:
    spec = SUMMARIES.get(kind)
    if spec is None:
        return {}
    if kind not in (9, 10) and header["version"] >= 4:
        spec += " f:cardio_load_float"
    if len(header["raw"]) < 69 + layout_size(spec):
        return {}
    return read_layout(spec, header["raw"], 69)


def _rows(payload: bytes, spec: str | None, is_lap: bool) -> list[dict[str, float]]:
    """Fixed-size records, each behind an 8-byte head."""
    if spec is None:
        return []
    size = layout_size(spec) + 8
    rows = []
    for at in range(0, len(payload) - size + 1, size):
        head = payload[at:at + 8]
        if is_lap:
            row = {"manual": head[1] != 0xFE}
            times = {"at_seconds": _duration(None if head[2] == 0xFF else head[2], head[3], head[4]),
                     "lap_seconds": _duration(_bcd(head[5]), head[6], head[7])}
        else:
            row = {"paused": head[4] == 1}
            times = {"elapsed_seconds": _duration(None if head[1] == 0xFF else head[1], head[2], head[3])}
        row.update({k: v for k, v in times.items() if v is not None})
        row.update(read_layout(spec, payload, at + 8))
        rows.append(row)
    return rows


def build_workout(slot: int, header: dict, data_blocks: list[bytes], lap_blocks: list[bytes]) -> Workout:
    kind = family(header["sport"])
    warnings = [] if kind is not None else [f"unknown sport code {header['sport']}"]
    if header["sport"] in (2, 3, 6, 7):
        warnings.append("sport is decoded like its running or walking kind (unconfirmed)")
    data = join_blocks(data_blocks)
    laps = join_blocks(lap_blocks)
    if len(data) < header["data_bytes"] or len(laps) < header["lap_bytes"]:
        warnings.append("fewer bytes than the header announces")
    return Workout(
        slot=slot,
        sport=header["sport"],
        sport_name=SPORTS.get(header["sport"], f"Sport {header['sport']}"),
        start_utc=header["start"],
        end_utc=header["end"],
        utc_offset_raw=header["utc_offset_raw"],
        format_version=header["version"],
        has_gps=header["has_gps"],
        summary=_summary(header, kind),
        laps=_rows(laps[:header["lap_bytes"]], LAPS.get(kind), is_lap=True),
        samples=_rows(data[:header["data_bytes"]], SAMPLES.get(kind), is_lap=False),
        warnings=warnings,
    )
