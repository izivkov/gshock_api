"""Health data of the DW-H5600 family. A field is None when the watch sent no value."""
from dataclasses import dataclass, field
from datetime import date, datetime


@dataclass
class HeartRateSummary:
    max_bpm: int | None
    min_bpm: int | None
    resting_bpm: int | None


@dataclass
class HeartRateSamples:
    count: int
    min_bpm: int
    max_bpm: int
    average_bpm: int


@dataclass
class HeartRateSlot:
    time: datetime
    bpm: int
    reliability: int | None = None


@dataclass
class ActivitySeconds:
    run: int
    walk: int
    cycle: int
    sitting: int
    other: int
    still: int
    active: int


@dataclass
class ClosedDay:
    date: date
    zone_quarter_hours: int | None
    energy_kcal: int | None
    steps: int | None
    step_goal: int | None
    goal_percent: int | None
    activity: ActivitySeconds | None
    heart_rate: HeartRateSummary | None


@dataclass
class DatedHour:
    date: date
    hour: int
    steps: int | None
    kcal: int | None


@dataclass
class SleepStage:
    time: datetime
    stage: str  # "awake", "rem", "light" or "deep"


@dataclass
class SleepNight:
    date: date
    zone_quarter_hours: int | None
    sleep_score: int | None
    recharge_status: int | None
    recharge_level: int | None
    fell_asleep: datetime | None
    woke_up: datetime | None
    total_sleep_minutes: int | None
    deep_minutes: int | None
    light_minutes: int | None
    rem_minutes: int | None
    awake_minutes: int | None
    heart_rate_night: int | None
    heart_rate_baseline: int | None
    heart_rate_variability: int | None
    breathing_rate: float | None
    breathing_baseline: float | None


@dataclass
class SleepData:
    nights: list[SleepNight] = field(default_factory=list)
    stages_by_night: dict[date, list[SleepStage]] = field(default_factory=dict)


@dataclass
class Spo2Reading:
    time: datetime
    percent: int


@dataclass
class BreathingSession:
    time: datetime
    duration_digits: list[int | None]


@dataclass
class CardioStatus:
    date: date
    load_ratio: float | None
    feedback: int | None
    strain: int | None
    tolerance: int | None


@dataclass
class StairsRecord:
    time: datetime
    up: int
    down: int


@dataclass
class H5600HealthData:
    energy_kcal: int | None = None
    step_goal: int | None = None
    heart_rate: HeartRateSummary | None = None
    recent_heart_rate: HeartRateSamples | None = None
    life_log_pending: bool | None = None
    activity_log_pending: bool | None = None
    heart_rate_slots: list[HeartRateSlot] = field(default_factory=list)
    activity: ActivitySeconds | None = None
    sleep: SleepData = field(default_factory=SleepData)
    spo2: list[Spo2Reading] = field(default_factory=list)
    breathing_sessions: list[BreathingSession] = field(default_factory=list)
    cardio: CardioStatus | None = None
    stairs: list[StairsRecord] = field(default_factory=list)
    closed_days: list[ClosedDay] = field(default_factory=list)
    hourly_kcal: list[int | None] = field(default_factory=list)
    earlier_hours: list[DatedHour] = field(default_factory=list)
