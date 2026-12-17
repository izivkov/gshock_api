"""DW-H5600 LifeLog data, mirroring GShockAPI's H5600HealthData / H5600SleepData (Kotlin).

Field names keep the Kotlin spelling (camelCase) so the two libraries can be compared line by line.
Times are naive local datetimes, as in the Kotlin ``LocalDateTime`` model.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field


@dataclass
class HeartRateSummary:
    """Heart rate of the day: the highest, lowest and resting beats per minute."""

    maxBpm: int | None = None
    minBpm: int | None = None
    restingBpm: int | None = None


@dataclass
class HeartRateSamples:
    """Heart rate of the last hour, from the recent samples of the current-stats section."""

    count: int
    minBpm: int
    maxBpm: int
    averageBpm: int


@dataclass
class HeartRateSlot:
    """One two-minute heart rate slot: the time it starts, the bpm and its reliability (0, 25, 50, 75 or 100 per cent)."""

    time: dt.datetime
    bpm: int
    reliability: int | None = None


@dataclass
class ActivitySeconds:
    """Time spent in each activity, in seconds. ``activeSeconds`` is the watch's own total of the first five."""

    runSeconds: int
    walkSeconds: int
    cycleSeconds: int
    sittingSeconds: int
    otherSeconds: int
    stillSeconds: int
    activeSeconds: int

    @property
    def partsMatchTotal(self) -> bool:
        return (
            self.runSeconds + self.walkSeconds + self.cycleSeconds + self.sittingSeconds + self.otherSeconds
            == self.activeSeconds
        )


@dataclass
class ClosedDay:
    """A finished day from the ``0x63`` section: its date, energy, steps, goal and (when present) activity and heart rate."""

    date: dt.date
    zoneQuarterHours: int | None
    energyKcal: int | None
    steps: int | None
    stepGoal: int | None
    goalPercent: int | None
    activity: ActivitySeconds | None
    heartRate: HeartRateSummary | None


@dataclass
class DailySummary:
    """Steps and energy of the newest closed day."""

    steps: int
    calories: int
    restingCalories: int | None = None


@dataclass
class DatedHour:
    """Steps and kcal of one hour of an earlier day, kept on that day (the day is not today's)."""

    date: dt.date
    hour: int
    steps: int | None
    kcal: int | None


# ---- sleep -------------------------------------------------------------------------------------------------------------


@dataclass
class SleepStage:
    """From ``time`` the sleeper was in ``stage`` ("awake", "rem", "light" or "deep")."""

    time: dt.datetime
    stage: str


@dataclass
class SleepNight:
    """One night from the ``0x5A`` section."""

    date: dt.date
    zoneQuarterHours: int | None = None
    sleepScore: int | None = None
    rechargeStatus: int | None = None
    rechargeLevel: int | None = None
    fellAsleep: dt.datetime | None = None
    wokeUp: dt.datetime | None = None
    totalSleepMinutes: int | None = None
    deepMinutes: int | None = None
    lightMinutes: int | None = None
    remMinutes: int | None = None
    awakeMinutes: int | None = None
    heartRateNight: int | None = None
    heartRateBaseline: int | None = None
    heartRateVariability: int | None = None
    breathingRate: float | None = None
    breathingBaseline: float | None = None

    @property
    def isEmpty(self) -> bool:
        return (
            self.sleepScore is None
            and self.rechargeStatus is None
            and self.rechargeLevel is None
            and self.fellAsleep is None
            and self.wokeUp is None
            and self.totalSleepMinutes is None
            and self.deepMinutes is None
            and self.lightMinutes is None
            and self.remMinutes is None
            and self.heartRateNight is None
            and self.breathingRate is None
        )


@dataclass
class SleepData:
    """The nights the watch holds (oldest first), the newest night with data, and the stage timelines (``0x53``)."""

    night: SleepNight | None
    nights: list[SleepNight]
    stages: list[SleepStage]
    stagesStart: dt.datetime | None
    stagesByNight: dict[dt.date, list[SleepStage]] = field(default_factory=dict)


# ---- body readings -----------------------------------------------------------------------------------------------------


@dataclass
class Spo2Reading:
    time: dt.datetime
    percent: int


@dataclass
class BreathingSession:
    time: dt.datetime
    durationDigits: list[int | None]


@dataclass
class CardioStatus:
    """Cardio load: the load ratio (0 to 9.99), the feedback code, the strain and the tolerance."""

    date: dt.date
    loadRatio: float | None
    feedback: int | None
    strain: int | None
    tolerance: int | None


@dataclass
class StairsRecord:
    time: dt.datetime
    up: int
    down: int


@dataclass
class BodyReadings:
    spo2: list[Spo2Reading] = field(default_factory=list)
    breathingSessions: list[BreathingSession] = field(default_factory=list)
    cardio: CardioStatus | None = None
    stairs: list[StairsRecord] = field(default_factory=list)
    cardioNow: CardioStatus | None = None


# ---- the whole read ----------------------------------------------------------------------------------------------------


@dataclass
class H5600HealthData:
    """What the watch's LifeLog holds, beyond the steps in ``StepCounterData``."""

    energyKcal: int | None = None
    heartRate: HeartRateSummary | None = None
    recentHeartRate: HeartRateSamples | None = None
    activity: ActivitySeconds | None = None
    stepGoal: int | None = None
    lifeLogPending: bool | None = None
    activityLogPending: bool | None = None
    sleep: SleepData | None = None
    body: BodyReadings | None = None
    dailySummary: DailySummary | None = None
    closedDays: list[ClosedDay] = field(default_factory=list)
    hourlyKcal: list[int | None] = field(default_factory=list)
    earlierHours: list[DatedHour] = field(default_factory=list)
    heartRateSlots: list[HeartRateSlot] = field(default_factory=list)
