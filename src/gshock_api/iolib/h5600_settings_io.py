"""Layouts of the DW-H5600 settings frames. Pure functions: each takes the frame the watch sent and returns
the changed one, so that bytes we do not understand are written back unchanged."""
import struct

from gshock_api.model.h5600_settings import WATCH_FACE_ITEMS, SmartAlarm, SoundMode, WatchFace

BASIC, SOUND, SMART_ALARM, WATCH_FACE = 0x13, 0x42, 0x50, 0x51
SIZES = {BASIC: 17, SOUND: 6, SMART_ALARM: 5, WATCH_FACE: 6}

# (byte, mask, True when a set bit means "on")
FLAGS = {
    "button_tone": ((1, 0x02, False), (12, 0x04, True)),
    "key_vibration": ((12, 0x08, True),),
    "hourly_chime": ((12, 0x20, True),),
    "auto_light": ((1, 0x04, False),),
}


def decode_basic(frame: bytes, short_light: str, long_light: str) -> dict[str, object]:
    out: dict[str, object] = {
        "time_format": "24h" if frame[1] & 0x01 else "12h",
        "light_duration": long_light if frame[2] & 0x01 else short_light,
    }
    for name, places in FLAGS.items():
        index, mask, set_means_on = places[-1]
        out[name] = bool(frame[index] & mask) == set_means_on
    return out


def apply_basic(frame: bytes, settings: dict[str, object], long_light: str) -> bytes:
    """Changes only the settings given."""
    out = bytearray(frame)

    def flag(index: int, mask: int, on: bool) -> None:
        out[index] = out[index] | mask if on else out[index] & ~mask & 0xFF

    if "time_format" in settings:
        flag(1, 0x01, settings["time_format"] == "24h")
    if "light_duration" in settings:
        flag(2, 0x01, settings["light_duration"] == long_light)
    for name, places in FLAGS.items():
        if name in settings:
            for index, mask, set_means_on in places:
                flag(index, mask, bool(settings[name]) == set_means_on)
    return bytes(out)


def decode_sound_mode(frame: bytes) -> SoundMode | None:
    return SoundMode(frame[1]) if frame[1] in set(SoundMode) else None


def apply_sound_mode(frame: bytes, mode: SoundMode) -> bytes:
    return bytes([frame[0], mode]) + frame[2:]


def decode_smart_alarm(frame: bytes) -> SmartAlarm:
    return SmartAlarm(frame[1], frame[2], bool(frame[3] & 0x01), bool(frame[3] & 0x02), frame[4])


def apply_smart_alarm(frame: bytes, alarm: SmartAlarm) -> bytes:
    if not (0 <= alarm.hour <= 23 and 0 <= alarm.minute <= 59 and 0 <= alarm.window_minutes <= 120):
        raise ValueError(f"bad smart alarm: {alarm}")
    flags = (frame[3] & ~0x03) | (0x01 if alarm.enabled else 0) | (0x02 if alarm.snooze else 0)
    return bytes([frame[0], alarm.hour, alarm.minute, flags, alarm.window_minutes])


def decode_watch_face(frame: bytes) -> WatchFace:
    return WatchFace(frame[1], list(frame[2:6]))


def apply_face_number(frame: bytes, face: int) -> bytes:
    if face not in (1, 2, 3, 4):
        raise ValueError("face must be 1 to 4 (4 exists on the GBX-H5600 only)")
    return bytes([frame[0], face]) + frame[2:]


def apply_face_item(frame: bytes, slot: int, item: int) -> bytes:
    if slot not in (1, 2, 3, 4) or not 0 <= item < len(WATCH_FACE_ITEMS):
        raise ValueError(f"bad watch face slot {slot} or item {item}")
    out = bytearray(frame)
    out[slot + 1] = item
    return bytes(out)


def home_location_frame(latitude: float, longitude: float) -> bytes:
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ValueError("bad home location")
    return bytes([0x24, 0x00, 0x01]) + struct.pack(">dd", latitude, longitude) + bytes([0x04])
