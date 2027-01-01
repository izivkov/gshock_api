"""A workout read from a DW-H5600. The units of several values are not confirmed: distance is likely km,
pace seconds per km, speed km/h, stride cm."""
from dataclasses import dataclass, field
from datetime import datetime

SPORTS = {
    1: "Running", 2: "Treadmill running", 3: "Motion sensor running", 4: "Trail running", 5: "Walking",
    6: "Treadmill walking", 7: "Motion sensor walking", 8: "Biking", 9: "Pool swimming",
    10: "Open water swimming", 11: "Gym workout", 12: "Trekking", 13: "Other", 14: "Interval timer",
}


@dataclass
class Workout:
    slot: int
    sport: int
    sport_name: str
    start_utc: datetime | None
    end_utc: datetime | None
    utc_offset_raw: int
    format_version: int
    has_gps: bool
    summary: dict[str, float] = field(default_factory=dict)
    laps: list[dict[str, float]] = field(default_factory=list)
    samples: list[dict[str, float]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
