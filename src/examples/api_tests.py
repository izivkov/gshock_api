import asyncio
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
import json
from pprint import pformat
import sys
import time

import pytz

from gshock_api.always_connected_watch_filter import (
    always_connected_watch_filter as watch_filter,
)
from gshock_api.app_notification import AppNotification, NotificationType
from gshock_api.connection import Connection
from gshock_api.exceptions import GShockConnectionError
from gshock_api.gshock_api import GshockAPI
from gshock_api.logger import logger
from gshock_api.model.event import Event, RepeatPeriod, create_event_date
from gshock_api.watch_info import WatchModel, watch_info

destructive = True  # Set to True to enable destructive tests (time change, alarms, etc.)

async def main(argv: Sequence[str]) -> None:
    await run_api_tests(argv)

def prompt() -> None:
    logger.info(
        "========================================================================"
    )
    logger.info(
        "Press and hold lower-left button on your watch for 3 seconds to start..."
    )
    logger.info(
        "========================================================================"
    )
    logger.info("")


async def run_api_tests(argv: Sequence[str]) -> None:  # noqa: PLR0915
    prompt()

    try:
        logger.info("Waiting for connection...")
        connection = Connection()
        connected = await connection.connect(watch_filter.connection_filter)
        if not connected:
            raise GShockConnectionError("Failed to find or connect to the watch before timeout.")
        logger.info("Connected...")

        api = GshockAPI(connection)

        if watch_info.hasAppInfo:
            app_info = await api.get_app_info()
            logger.info(f"app info: {app_info}")

        if watch_info.hasExcersiseProfile:
            await test_exercise_profile(api)

        if watch_info.hasHomeTime:
            home_time = await api.get_home_time()
            logger.info(f"home time: {home_time}")

        pressed_button = await api.get_pressed_button()
        logger.info(f"pressed button: {pressed_button}")

        steps_life_log = await api.get_step_count()
        if watch_info.model == WatchModel.DW_H5600:
            logger.info("========================================================================")
            logger.info("DW-H5600 HEALTH & LIFELOG DATA")
            logger.info("========================================================================")
            logger.info(f"  Recorded Timestamp : {steps_life_log.timestamp}")
            logger.info(f"  Total Steps Today  : {steps_life_log.current_day_steps} steps")
            if steps_life_log.current_day_steps is None and not steps_life_log.h5600:
                from gshock_api.iolib.h5600_health_io import H5600HealthIO

                why = steps_life_log.at_next_link or H5600HealthIO.last_error or "no LifeLog was read"
                logger.info(f"  No LifeLog data     : {why}")
            if steps_life_log.stopped_early:
                logger.info("  Read stopped early : what the watch had sent is shown, the rest stays on the watch")
            if steps_life_log.h5600:
                h = steps_life_log.h5600
                logger.info(f"  Energy Today       : {h.energyKcal} kcal (the watch's total for the day)")
                if h.heartRate:
                    logger.info(
                        f"  Heart Rate Summary : Min {h.heartRate.minBpm} BPM | "
                        f"Resting {h.heartRate.restingBpm} BPM | "
                        f"Max {h.heartRate.maxBpm} BPM"
                    )
                if h.recentHeartRate:
                    logger.info(
                        f"  Recent HR Samples  : {h.recentHeartRate.count} readings | "
                        f"Avg {h.recentHeartRate.averageBpm} BPM "
                        f"({h.recentHeartRate.minBpm}-{h.recentHeartRate.maxBpm} BPM)"
                    )
                if h.heartRateSlots:
                    logger.info(f"  Heart Rate Slots   : {len(h.heartRateSlots)} two-minute slots, newest {h.heartRateSlots[-1].time}")
                if h.activity:
                    a = h.activity
                    logger.info(
                        f"  Activity (seconds) : run {a.runSeconds} | walk {a.walkSeconds} | cycle {a.cycleSeconds} | "
                        f"sitting {a.sittingSeconds} | other {a.otherSeconds} | still {a.stillSeconds} | active {a.activeSeconds}"
                    )
                if h.stepGoal is not None:
                    logger.info(f"  Step Goal          : {h.stepGoal}")
                if h.closedDays:
                    d = h.closedDays[-1]
                    logger.info(f"  Newest Closed Day  : {d.date} steps {d.steps} energy {d.energyKcal} kcal (of {len(h.closedDays)} days)")
                if h.earlierHours:
                    logger.info(f"  Earlier Days Hours : {len(h.earlierHours)} hours kept on their own days")
                if h.sleep and h.sleep.night:
                    n = h.sleep.night
                    logger.info(
                        f"  Sleep              : {n.date} score {n.sleepScore} total {n.totalSleepMinutes} min "
                        f"(deep {n.deepMinutes}, light {n.lightMinutes}, REM {n.remMinutes}, awake {n.awakeMinutes}) "
                        f"| {len(h.sleep.stages)} stage changes"
                    )
                if h.body:
                    b = h.body
                    logger.info(
                        f"  Body               : SpO2 {len(b.spo2)} | breathing sessions {len(b.breathingSessions)} | "
                        f"stairs {len(b.stairs)} | cardio {'yes' if b.cardio or b.cardioNow else 'no'}"
                    )
                if h.lifeLogPending is not None:
                    status_str = "Health Logs Pending" if h.lifeLogPending else "Up to date"
                    logger.info(f"  LifeLog Status     : {status_str}")
                if h.activityLogPending:
                    logger.info("  Workouts           : the watch holds workouts waiting to be read")
            for warning in steps_life_log.warnings:
                logger.info(f"  Note               : {warning}")
            if steps_life_log.hourly_by_hour:
                logger.info("  Hourly Steps Breakdown:")
                for hour, count in enumerate(steps_life_log.hourly_by_hour):
                    if count and count > 0:
                        logger.info(f"    {hour:02d}:00 -> {count:5d} steps")
            logger.info("========================================================================")
        else:
            logger.info(f"steps life log: {steps_life_log}")

        watch_name = await api.get_watch_name()
        logger.info(f"got watch name: {watch_name}")

        condition = await api.get_watch_condition()
        logger.info(f"condition: {condition}")

        if destructive:
            await api.set_time(time.time())

            alarms = await api.get_alarms()
            logger.info(f"alarms: {pformat(alarms)}")

            alarms[0]["hour"] = 7
            alarms[0]["minute"] = 25
            alarms[0]["enabled"] = True

            last_alarm_index = max(0, watch_info.alarmCount - 1)
            if len(alarms) > last_alarm_index:
                alarms[last_alarm_index]["hour"] = 20
                alarms[last_alarm_index]["minute"] = 30
                alarms[last_alarm_index]["enabled"] = True
            await api.set_alarms(alarms)

            seconds = await api.get_timer()
            logger.info(f"timer: {seconds} seconds")

            await api.set_timer(seconds + 10)
            time_adjstment = await api.get_time_adjustment()
            logger.info(f"time_adjstment: {time_adjstment}")

            await api.set_time_adjustment(time_adjustment=True, minutes_after_hour=10)

            settings_local = await api.get_basic_settings()
            logger.info(f"settings: {pformat(settings_local)}")

            settings_local["button_tone"] = True
            settings_local["language"] = "Russian"
            settings_local["time_format"] = "24h"

            await api.set_settings(settings_local)
            settings_local = await api.get_basic_settings()
            await app_notifications(api)

            # Create a single event
            tz = pytz.timezone("America/Toronto")
            dt = datetime.now()
            utc_timestamp = dt.timestamp()
            event_date = create_event_date(utc_timestamp, tz)
            event_date_str = json.dumps(event_date.__dict__)
            event_json_str = (
                """{"title":"Test Event", "time":{"selected":\""""
                + str(False)
                + """\", "enabled":\""""
                + str(True)
                + """\", "repeat_period":\""""
                + str(RepeatPeriod.WEEKLY)
                + """\","days_of_week":\""""
                + "MONDAY"
                + """\", "start_date":"""
                + event_date_str
                + """, "end_date":"""
                + event_date_str
                + """}}"""
            )
            Event().create_event(json.loads(event_json_str))
            logger.info(f"Created event: {pformat(json.loads(event_json_str))}")

            if watch_info.hasReminders:
                reminders = await api.get_reminders()
                for reminder in reminders:
                    logger.info(f"reminder: {pformat(reminder)}")

                reminders[3]["title"] = "Test Event"

                await api.set_reminders(reminders)

    except GShockConnectionError as e:
        logger.info(f"Connection problem: {e}")

    input("Hit any key to disconnect")

    await connection.disconnect()
    logger.info("--- END OF TESTS ---")


async def test_exercise_profile(api: GshockAPI) -> None:
    """Reads the exercise profile. When destructive, changes the step goal,
    reads it back to verify, then restores the original profile."""
    original = await api.get_exercise_profile()
    logger.info(f"exercise profile: {original}")

    if not destructive:
        return

    test_goal = original.step_goal + 500
    await api.set_exercise_profile(replace(original, step_goal=test_goal))

    readback = await api.get_exercise_profile()
    logger.info(f"exercise profile after set: {readback}")
    if readback.step_goal != test_goal:
        logger.error(f"Exercise profile mismatch: expected step goal {test_goal}, got {readback.step_goal}")

    await api.set_exercise_profile(original)

    restored = await api.get_exercise_profile()
    if restored == original:
        logger.info("Exercise profile restored to original values.")
    else:
        logger.error(f"Exercise profile restore failed: expected {original}, got {restored}")


async def run_api_tests_notifications() -> None:
    prompt()

    connection = Connection()
    await connection.connect()

    api = GshockAPI(connection)

    await app_notifications(api)

    input("Hit any key to disconnect")

    await connection.disconnect()
    logger.info("--- END OF TESTS ---")


async def app_notifications(api: GshockAPI) -> None:
    AppNotification(
        type=NotificationType.CALENDAR,
        timestamp="20231001T121000",
        app="Calendar",
        title="This is a very long Meeting with Team",
        text=" 9:20 - 10:15 AM",
    )

    AppNotification(
        type=NotificationType.CALENDAR,
        timestamp="20250516T233000",
        app="Calendar",
        title="Full day event 3",
        text="Tomorrow",
    )

    email_notification2 = AppNotification(
        type=NotificationType.EMAIL_SMS,
        timestamp="20250516T211520",
        app="Gmail",
        title="me",
        text="""[translate:彼女はピア
彼女はピアノを弾いたり、絵を描くのが好きです。リア充です
彼女はピア
彼女はピアノを弾いたり、絵を描くのが好きです。リア充です
彼女はピア
彼女はピアノを弾いたり、絵を描くのが好きです。リア充です
]""",
        short_text="""[translate:彼女はピア
彼女はピアノを弾いたり、絵を描くのが好きです。リア充です
彼女はピア
彼女はピアノを弾いたり、絵を描くのが好きです。リア充です
彼女はピア
彼女はピアノを弾いたり、絵を描くのが好きです。リア充です
]""",
    )

    AppNotification(
        type=NotificationType.EMAIL_SMS,
        timestamp="20250516T211520",
        app="Gmail",
        title="me",
        text="[translate:الساعة\n]",
    )

    AppNotification(
        type=NotificationType.EMAIL,
        timestamp="20231001T120000",
        app="EmailApp",
        title="Ivo",
        short_text="""And this is a short message up to 40 chars""",
        text="This is the message up to 193 characters, combined up to 206 characters",
    )

    await api.send_app_notification(email_notification2)


def convert_time_string_to_epoch(time_string: str) -> float | None:
    try:
        time_object = datetime.strptime(time_string, "%H:%M:%S")
        return time_object.timestamp()
    except ValueError:
        logger.info("Invalid time format. Please use the format HH:MM:SS.")
        return None


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))