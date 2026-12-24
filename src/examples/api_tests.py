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
from gshock_api.model.step_counter_data import StepCounterData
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

        # DW-H5600: health data only. The other tests write settings in a layout not yet ported for this watch.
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
        await test_h5600_watch_faces(api)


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


def log_h5600_health(data: StepCounterData) -> None:
    health = data.h5600
    hourly = {hour: steps for hour, steps in enumerate(data.hourly_by_hour) if steps}
    logger.info(f"read time: {data.timestamp}, stopped early: {data.stopped_early}")
    logger.info(f"steps today: {data.current_day_steps} (goal {health.step_goal})")
    logger.info(f"steps by hour: {hourly}, sum {sum(hourly.values())}")
    logger.info(f"energy today: {health.energy_kcal} kcal")
    logger.info(f"heart rate: {health.heart_rate}, {len(health.heart_rate_slots)} samples")
    logger.info(f"activity (seconds): {health.activity}")
    for night in health.sleep.nights:
        logger.info(f"sleep: {pformat(night)}")
        logger.info(f"sleep stages: {len(health.sleep.stages_by_night.get(night.date, []))}")
    logger.info(f"SpO2: {pformat(health.spo2)}")
    logger.info(f"cardio load: {health.cardio}")
    logger.info(f"stairs: {pformat(health.stairs)}")
    logger.info(f"closed days: {pformat(health.closed_days)}")
    logger.info(f"hours of earlier days: {len(health.earlier_hours)}")
    for warning in data.warnings:
        logger.warning(warning)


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