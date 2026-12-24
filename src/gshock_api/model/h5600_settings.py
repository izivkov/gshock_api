"""Settings that only the DW-H5600 family has."""
from dataclasses import dataclass
from enum import IntEnum


class SoundMode(IntEnum):
    ALL_OFF = 0x00
    SOUND_ONLY = 0x02
    CUSTOM = 0x05
    VIBE_ONLY = 0x08
    ALL_ON = 0x0A


@dataclass
class SmartAlarm:
    hour: int
    minute: int
    enabled: bool
    snooze: bool
    window_minutes: int


# Items a watch face can show, by code.
WATCH_FACE_ITEMS = (
    "Steps", "Step goal graph", "Training status", "Monthly distance run", "Monthly distance walk",
    "Monthly distance bike", "Floors", "Monthly graph run", "Monthly graph walk", "Monthly graph bike",
    "Heart rate", "Highest/lowest heart rate", "Sleep score and level", "Sleep time", "Sleep rating",
    "Stress score", "Calories", "Active time", "Sunrise/sunset", "Moon age",
)


@dataclass
class WatchFace:
    face: int
    items: list[int]  # the codes of the four slots; see WATCH_FACE_ITEMS
