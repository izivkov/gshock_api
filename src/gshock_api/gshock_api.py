import logging
from typing import Any, Final, TypeVar

from gshock_api.casio_time_zone_helper import CasioTimeZoneHelper
from gshock_api.connection import Connection  # type: ignore
from gshock_api.iolib.app_notification_io import AppNotificationIO
from gshock_api.iolib.button_pressed_io import WatchButton
from gshock_api.iolib.dst_watch_state_io import DtsState
from gshock_api.model.exercise_profile import ExerciseProfile
from gshock_api.model.step_counter_data import StepCounterData
from gshock_api.model.h5600_settings import SmartAlarm, SoundMode, WatchFace
from gshock_api.model.h5600_workout import Workout
from gshock_api.protocols.h5600_protocol import H5600Protocol
from gshock_api.watch_info import watch_info

T = TypeVar("T")

HANDLE_NOTIFICATION: Final[int] = 0x0D


class GshockAPI:
    """Main interface for interacting with Casio G-Shock watches."""

    logger = logging.getLogger("GshockAPI")

    def __init__(self, connection: Connection) -> None:
        self.connection: Connection = connection

    async def get_watch_name(self) -> str:
        """Get the name of the watch."""
        return await watch_info.protocol.get_watch_name(self.connection)

    async def get_pressed_button(self) -> WatchButton:
        """Tells which button was pressed on the watch to initiate the connection."""
        return await watch_info.protocol.get_pressed_button(self.connection)

    async def get_world_cities(self, city_number: int) -> str:
        """Get the name for a particular World City set on the watch."""
        return await watch_info.protocol.get_world_cities(self.connection, city_number)

    async def get_dst_for_world_cities(self, city_number: int) -> str:
        """Get the Daylight Saving Time for a particular World City set on the watch."""
        return await watch_info.protocol.get_dst_for_world_cities(self.connection, city_number)

    async def get_dst_watch_state(self, state: DtsState) -> str:
        """Get the DST state of the watch."""
        return await watch_info.protocol.get_dst_watch_state(self.connection, state)

    async def get_home_time(self, slot: int = 0) -> str:
        """Get HomeTime for the watch via current watch protocol."""
        return await watch_info.protocol.get_home_time(self.connection)

    async def set_time(
        self, current_time: object | None = None, offset: int = 0, timezone: str | None = None
    ) -> None:
        """Sets current time on the watch via current WatchProtocol."""
        CasioTimeZoneHelper.set_timezone(timezone)
        await watch_info.protocol.set_time(self.connection, current_time, offset)

    async def get_alarms(self) -> list[Any]:
        """Gets alarms from the watch via current WatchProtocol."""
        return await watch_info.protocol.get_alarms(self.connection)

    async def set_alarms(self, alarms: list[Any]) -> None:
        """
        Sets alarms on the watch via current WatchProtocol.
        """
        await watch_info.protocol.set_alarms(self.connection, alarms)
        
    async def get_timer(self) -> int:
        """Get Timer value in seconds via current WatchProtocol."""
        return await watch_info.protocol.get_timer(self.connection)

    async def set_timer(self, timer_value: int) -> None:
        """Set Timer value in seconds via current WatchProtocol."""
        await watch_info.protocol.set_timer(self.connection, timer_value)

    async def get_watch_condition(self) -> Any:
        """Gets watch condition from the watch."""
        return await watch_info.protocol.get_watch_condition(self.connection)

    async def get_time_adjustment(self) -> Any:
        """Determine if auto-time adjustment is set or not."""
        return await watch_info.protocol.get_time_adjustment(self.connection)

    async def set_time_adjustment(
        self, time_adjustment: bool, minutes_after_hour: int
    ) -> None:
        """Sets auto-time adjustment for the watch."""
        await watch_info.protocol.set_time_adjustment(self.connection, time_adjustment, minutes_after_hour)

    async def get_basic_settings(self) -> dict:
        """Get basic settings from watch via current WatchProtocol."""
        return await watch_info.protocol.get_basic_settings(self.connection)

    async def get_settings(self) -> dict:
        """Gets settings from the watch via current WatchProtocol."""
        return await watch_info.protocol.get_settings(self.connection)

    async def set_settings(self, settings: Any) -> None:
        """Set settings to the watch via current WatchProtocol."""
        await watch_info.protocol.set_settings(self.connection, settings)

    async def get_step_count(self, peek: bool = False) -> StepCounterData:
        """Gets complete step counter data (hourly and daily history).

        The default behavior closes the transaction after the read so the connection
        remains usable for follow-up BLE commands such as time changes.
        """
        return await watch_info.protocol.get_step_count(self.connection, peek)

    # DW-H5600 family only.

    def _h5600(self) -> H5600Protocol:
        protocol = watch_info.protocol
        if not isinstance(protocol, H5600Protocol):
            raise NotImplementedError(f"{watch_info.model} is not a DW-H5600 family watch")
        return protocol

    async def get_sound_mode(self) -> SoundMode | None:
        return await self._h5600().get_sound_mode(self.connection)

    async def set_sound_mode(self, mode: SoundMode) -> None:
        await self._h5600().set_sound_mode(self.connection, mode)

    async def get_smart_alarm(self) -> SmartAlarm:
        return await self._h5600().get_smart_alarm(self.connection)

    async def set_smart_alarm(self, alarm: SmartAlarm) -> None:
        await self._h5600().set_smart_alarm(self.connection, alarm)

    async def get_watch_face(self) -> WatchFace:
        return await self._h5600().get_watch_face(self.connection)

    async def set_watch_face(self, face: int) -> None:
        await self._h5600().set_watch_face(self.connection, face)

    async def set_watch_face_item(self, slot: int, item: int) -> None:
        await self._h5600().set_watch_face_item(self.connection, slot, item)

    async def set_home_location(self, latitude: float, longitude: float) -> None:
        """Sets the sunrise/sunset home location on a DW-H5600 family watch."""
        await self._h5600().set_home_location(self.connection, latitude, longitude)

    async def get_workouts(self, mark_fetched: bool = False, include_fetched: bool = False) -> list[Workout]:
        """New workouts (all with include_fetched). With mark_fetched the watch counts them as fetched."""
        return await self._h5600().get_workouts(self.connection, mark_fetched, include_fetched)

    async def get_reminders(self) -> list[Any]:
        """Gets the current events (reminders) from the watch."""
        return [await self.get_event_from_watch(i) for i in range(1, 6)]

    async def get_event_from_watch(self, event_number: int) -> Any:
        """Gets a single event (reminder) from the watch."""
        return await watch_info.protocol.get_event_from_watch(self.connection, event_number)

    async def set_reminders(self, events: list[Any]) -> None:
        """Sets events (reminders) to the watch."""
        await watch_info.protocol.set_reminders(self.connection, events)

    async def get_app_info(self) -> str:
        """Gets app info from the watch."""
        return await watch_info.protocol.get_app_info(self.connection)

    async def send_app_notification(self, notification: dict[str, Any]) -> None:
        """Sends a notification to the watch display."""
        encoded_buffer: bytes = AppNotificationIO.encode_notification_packet(notification)
        encrypted_buffer: bytes = AppNotificationIO.xor_encode_buffer(encoded_buffer)
        await self.connection.write(HANDLE_NOTIFICATION, encrypted_buffer)

    async def get_exercise_profile(self) -> ExerciseProfile:
        """Get the exercise profile (step goal, height, weight) from the watch."""
        return await watch_info.protocol.get_exercise_profile(self.connection)

    async def set_exercise_profile(self, profile: ExerciseProfile) -> None:
        """Set the exercise profile on the watch."""
        await watch_info.protocol.set_exercise_profile(self.connection, profile)