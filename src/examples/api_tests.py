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
from gshock_api.model.h5600_settings import SmartAlarm, SoundMode
from gshock_api.model.step_counter_data import StepCounterData
from gshock_api.watch_info import WatchModel, watch_info

destructive = False  # Set True only to enable watch-changing tests (time, alarms, settings, etc.)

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

        # DW-H5600: its own health, settings, workout, and watch-face test flow.
        if watch_info.model == WatchModel.DW_H5600:
            await test_h5600_health(api)
            await disconnect(connection)
            return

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

    await disconnect(connection)


async def disconnect(connection: Connection) -> None:
    input("Hit any key to disconnect")

    await connection.disconnect()
    logger.info("--- END OF TESTS ---")


async def test_h5600_health(api: GshockAPI) -> None:
    """Reads the health data of a DW-H5600. Note that connecting writes the current system time to the watch."""
    # Must come first: it also runs the connection setup the watch expects.
    pressed_button = await api.get_pressed_button()
    logger.info(f"pressed button: {pressed_button}")

    data = await api.get_step_count()
    if data.h5600 is None:
        logger.error(f"H5600 health read failed: {', '.join(data.warnings)}")
    else:
        log_h5600_health(data)

    await test_h5600_settings(api)

    if destructive:
        await test_h5600_changes(api)


async def test_h5600_settings(api: GshockAPI) -> None:
    """Read only: nothing is changed, and the workouts stay marked as new on the watch."""
    for name, read in (
        ("settings", api.get_settings),
        ("sound mode", api.get_sound_mode),
        ("smart alarm", api.get_smart_alarm),
        ("watch face", api.get_watch_face),
        ("alarms", api.get_alarms),
        ("workouts", api.get_workouts),
    ):
        try:
            logger.info(f"{name}: {pformat(await read())}")
        except Exception as error:  # report it and go on with the next one
            logger.error(f"{name} failed: {error}")


async def test_h5600_changes(api: GshockAPI) -> None:
    """Opt-in H5600 writes. Each supported setting is read, changed, read back, and restored."""
    logger.info("--- Testing H5600 settings changes ---")

    try:
        original_basic = await api.get_basic_settings()
        logger.info(f"Initial H5600 basic settings: {original_basic}")
        changed_basic = dict(original_basic)
        changed_basic["hourly_chime"] = not bool(original_basic.get("hourly_chime", False))
        await api.set_settings(changed_basic)
        readback_basic = await api.get_basic_settings()
        if readback_basic.get("hourly_chime") != changed_basic["hourly_chime"]:
            logger.error("H5600 basic settings mismatch")
        await api.set_settings(original_basic)
    except Exception as error:
        logger.error(f"H5600 basic settings test failed: {error}")

    try:
        original_sound = await api.get_sound_mode()
        if original_sound is None:
            raise GShockConnectionError("H5600 sound mode returned an unknown value")
        new_sound = (
            SoundMode.VIBE_ONLY
            if original_sound != SoundMode.VIBE_ONLY
            else SoundMode.ALL_ON
        )
        await api.set_sound_mode(new_sound)
        if await api.get_sound_mode() != new_sound:
            logger.error("H5600 sound mode mismatch")
        await api.set_sound_mode(original_sound)
    except Exception as error:
        logger.error(f"H5600 sound mode test failed: {error}")

    try:
        original_alarm = await api.get_smart_alarm()
        test_alarm = SmartAlarm(
            hour=(original_alarm.hour + 1) % 24,
            minute=original_alarm.minute,
            enabled=not original_alarm.enabled,
            snooze=not original_alarm.snooze,
            window_minutes=original_alarm.window_minutes,
        )
        await api.set_smart_alarm(test_alarm)
        if await api.get_smart_alarm() != test_alarm:
            logger.error("H5600 smart alarm mismatch")
        await api.set_smart_alarm(original_alarm)
    except Exception as error:
        logger.error(f"H5600 smart alarm test failed: {error}")

    await test_h5600_watch_faces(api)
    await test_h5600_watch_face_items(api)


async def test_h5600_watch_faces(api: GshockAPI) -> None:
    """Tests changing watch faces on the DW-H5600 / GBX-H5600.
    Cycles through all available watch face layouts and restores the original."""
    logger.info("--- Testing H5600 Watch Faces ---")
    try:
        initial_face = await api.get_watch_face()
        logger.info(f"Initial watch face: {initial_face}")

        for face_num in range(1, 5):
            logger.info(f"Setting watch face to {face_num}...")
            try:
                await api.set_watch_face(face_num)
                updated_face = await api.get_watch_face()
                logger.info(f"Watch face set successfully: {updated_face}")
                await asyncio.sleep(1)
            except Exception as e:
                logger.error(f"Failed to set watch face {face_num}: {e}")

        logger.info(f"Restoring initial watch face {initial_face.face}...")
        await api.set_watch_face(initial_face.face)
        restored = await api.get_watch_face()
        logger.info(f"Restored watch face: {restored}")
    except Exception as error:
        logger.error(f"test_h5600_watch_faces failed: {error}")


async def test_h5600_watch_face_items(api: GshockAPI) -> None:
    """Cycles one watch-face display item and restores the original item slots."""
    logger.info("--- Testing H5600 Watch Face Items ---")
    try:
        initial = await api.get_watch_face()
        for slot in range(1, 5):
            original_item = initial.items[slot - 1]
            test_item = 10 if original_item != 10 else 0
            await api.set_watch_face_item(slot, test_item)
            updated = await api.get_watch_face()
            if updated.items[slot - 1] != test_item:
                logger.error(f"H5600 watch-face item mismatch in slot {slot}")
            await api.set_watch_face_item(slot, original_item)
    except Exception as error:
        logger.error(f"test_h5600_watch_face_items failed: {error}")


def log_h5600_health(data: StepCounterData) -> None:
    health = data.h5600
    if health is None:
        logger.info("H5600 health data: unavailable")
        for warning in data.warnings:
            logger.warning(warning)
        return

    logger.info(format_h5600_health(data))
    for warning in data.warnings:
        logger.warning(warning)


def format_duration(minutes: int | None) -> str:
    if minutes is None:
        return "n/a"
    hours, remainder = divmod(minutes, 60)
    return f"{hours}h {remainder:02d}m" if hours else f"{remainder}m"


def format_h5600_health(data: StepCounterData) -> str:
    """Returns a human-readable H5600 health summary suitable for logs or a console."""
    health = data.h5600
    if health is None:
        return "H5600 health data: unavailable"

    lines = [
        "H5600 Health",
        f"  Read time: {data.timestamp.strftime('%Y-%m-%d %H:%M') if data.timestamp else 'n/a'}"
        f"{' (partial transfer)' if data.stopped_early else ''}",
        "  Daily activity:",
        f"    Steps: {data.current_day_steps if data.current_day_steps is not None else 'n/a'}"
        f" / {health.step_goal if health.step_goal is not None else 'n/a'}",
        f"    Energy: {health.energy_kcal if health.energy_kcal is not None else 'n/a'} kcal",
    ]

    hourly = {
        hour: steps
        for hour, steps in enumerate(data.hourly_by_hour)
        if steps is not None
    }
    if hourly:
        lines.append(
            "    Hourly steps: "
            + ", ".join(f"{hour:02d}:00={steps}" for hour, steps in hourly.items())
        )

    if health.activity is not None:
        activity = health.activity
        lines.extend([
            "  Activity time:",
            f"    Running {format_duration(activity.run // 60)}, "
            f"walking {format_duration(activity.walk // 60)}, "
            f"cycling {format_duration(activity.cycle // 60)}",
            f"    Sitting {format_duration(activity.sitting // 60)}, "
            f"other {format_duration(activity.other // 60)}, "
            f"still {format_duration(activity.still // 60)}",
            f"    Active total: {format_duration(activity.active // 60)}",
        ])

    lines.append("  Heart rate:")
    if health.heart_rate is not None:
        heart = health.heart_rate
        lines.append(
            f"    Daily range: {heart.min_bpm if heart.min_bpm is not None else 'n/a'}-"
            f"{heart.max_bpm if heart.max_bpm is not None else 'n/a'} bpm"
            f" / resting {heart.resting_bpm if heart.resting_bpm is not None else 'n/a'} bpm"
        )
    if health.recent_heart_rate is not None:
        recent = health.recent_heart_rate
        lines.append(
            f"    Recent: {recent.average_bpm} bpm average "
            f"({recent.min_bpm}-{recent.max_bpm} bpm across {recent.count} samples)"
        )
    if health.heart_rate_slots:
        bpm = [slot.bpm for slot in health.heart_rate_slots]
        lines.append(
            f"    2-minute samples: {len(bpm)}, range {min(bpm)}-{max(bpm)} bpm"
        )
    if health.heart_rate is None and health.recent_heart_rate is None and not health.heart_rate_slots:
        lines.append("    No heart-rate data")

    lines.append("  Sleep:")
    if not health.sleep.nights:
        lines.append("    No sleep nights")
    else:
        recharge_names = {1: "Very poor", 2: "Poor", 3: "Fair", 4: "Good", 5: "Very good", 6: "Excellent"}
        for night in health.sleep.nights:
            recharge = recharge_names.get(night.recharge_status, "n/a")
            lines.append(
                f"    {night.date}: score {night.sleep_score if night.sleep_score is not None else 'n/a'}, "
                f"recharge {recharge}"
            )
            lines.append(
                f"      Asleep {night.fell_asleep.strftime('%H:%M') if night.fell_asleep else 'n/a'}"
                f" - woke {night.woke_up.strftime('%H:%M') if night.woke_up else 'n/a'}"
                f" / in bed {format_duration(night.total_sleep_minutes)}"
            )
            lines.append(
                f"      Deep {format_duration(night.deep_minutes)}, "
                f"light {format_duration(night.light_minutes)}, "
                f"REM {format_duration(night.rem_minutes)}, "
                f"awake {format_duration(night.awake_minutes)}"
            )
            stage_count = len(health.sleep.stages_by_night.get(night.date, []))
            if stage_count:
                lines.append(f"      Sleep stages: {stage_count} stage changes")

    lines.append(
        "  Blood oxygen: "
        + (
            ", ".join(f"{reading.time.strftime('%Y-%m-%d %H:%M')}={reading.percent}%"
                      for reading in health.spo2)
            if health.spo2
            else "no readings"
        )
    )

    if health.breathing_sessions:
        lines.append(
            "  Breathing sessions: "
            + ", ".join(
                f"{session.time.strftime('%Y-%m-%d %H:%M')}"
                for session in health.breathing_sessions
            )
        )
    else:
        lines.append("  Breathing sessions: none")

    if health.cardio is not None:
        cardio = health.cardio
        lines.append(
            "  Cardio load: "
            f"{cardio.load_ratio if cardio.load_ratio is not None else 'n/a'} "
            f"(feedback {cardio.feedback if cardio.feedback is not None else 'n/a'}, "
            f"strain {cardio.strain if cardio.strain is not None else 'n/a'}, "
            f"tolerance {cardio.tolerance if cardio.tolerance is not None else 'n/a'})"
        )
    else:
        lines.append("  Cardio load: no reading")

    if health.stairs:
        lines.append(
            "  Stairs: "
            + ", ".join(
                f"{stairs.time.strftime('%Y-%m-%d %H:%M')} up={stairs.up}, down={stairs.down}"
                for stairs in health.stairs
            )
        )
    else:
        lines.append("  Stairs: no readings")

    if health.closed_days:
        lines.append("  Closed days:")
        for closed in health.closed_days:
            lines.append(
                f"    {closed.date}: {closed.steps if closed.steps is not None else 'n/a'} steps"
                f" / goal {closed.step_goal if closed.step_goal is not None else 'n/a'}"
                f" ({closed.goal_percent if closed.goal_percent is not None else 'n/a'}%), "
                f"{closed.energy_kcal if closed.energy_kcal is not None else 'n/a'} kcal"
            )

    lines.append(
        "  Pending transfers: "
        f"LifeLog={health.life_log_pending if health.life_log_pending is not None else 'unknown'}, "
        f"workouts={health.activity_log_pending if health.activity_log_pending is not None else 'unknown'}"
    )
    return "\n".join(lines)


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