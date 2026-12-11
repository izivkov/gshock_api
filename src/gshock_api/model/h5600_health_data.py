from __future__ import annotations

from dataclasses import dataclass, field
import datetime as dt
from typing import Any


@dataclass
class HeartRateSummary:
    maxBpm: int | None = None
    minBpm: int | None = None
    restingBpm: int | None = None


@dataclass
class HeartRateSamples:
    count: int = 0
    minBpm: int = 0
    maxBpm: int = 0
    averageBpm: int = 0


@dataclass
class HeartRateSlot:
    time: dt.datetime
    bpm: int
    reliability: int | None = None


@dataclass
class ActivitySeconds:
    runSeconds: int | None = None
    walkSeconds: int | None = None
    cycleSeconds: int | None = None
    sittingSeconds: int | None = None
    otherSeconds: int | None = None
    stillSeconds: int | None = None
    activeSeconds: int | None = None

    @property
    def partsMatchTotal(self) -> bool:
        parts = [self.runSeconds, self.walkSeconds, self.cycleSeconds, self.sittingSeconds, self.otherSeconds, self.stillSeconds]
        if any(p is None for p in parts) or self.activeSeconds is None:
            return True
        return sum(p for p in parts if p is not None) == self.activeSeconds


@dataclass
class ClosedDay:
    date: dt.date
    zoneQuarterHours: int | None = None
    energyKcal: int | None = None
    steps: int | None = None
    stepGoal: int | None = None
    goalPercent: int | None = None
    activity: ActivitySeconds | None = None
    heartRate: HeartRateSummary | None = None


@dataclass
class SleepStageSummary:
    stage: str
    durationSeconds: int


@dataclass
class CardioStatus:
    status: str | None = None
    value: int | None = None
    date: dt.date | None = None


@dataclass
class H5600BodyData:
    spo2: int | None = None
    breathing: int | None = None
    cardio: int | None = None
    cardioNow: CardioStatus | None = None
    stairs: int | None = None


@dataclass
class H5600SleepData:
    stages: list[SleepStageSummary] = field(default_factory=list)
    score: int | None = None


@dataclass
class H5600HealthData:
    energyKcal: int = 0
    heartRate: HeartRateSummary | None = None
    activity: ActivitySeconds | None = None
    recentHeartRate: HeartRateSamples | None = None
    sleep: H5600SleepData | None = None
    body: H5600BodyData | None = None
    heartRateSlots: list[HeartRateSlot] = field(default_factory=list)
    dailySummary: dict[str, Any] | None = None
    closedDays: list[ClosedDay] = field(default_factory=list)
    hourlyKcal: list[int | None] = field(default_factory=list)
    stepGoal: int | None = None
    lifeLogPending: bool | None = None
    activityLogPending: bool | None = None
