"""Protocol of the DW-H5600 family: the standard protocol plus the watch's connection setup and the
LifeLog read. A port of H5600Protocol, ConnectionSetup and ConnectionKeepAlive (GShockAPI)."""
import asyncio
from collections.abc import Callable
import json
from typing import Any

from gshock_api.exceptions import GShockConnectionError
from gshock_api.iolib import h5600_settings_io as codec
from gshock_api.iolib.h5600_health_io import H5600HealthIO
from gshock_api.iolib.h5600_workout_io import read_workouts
from gshock_api.logger import logger
from gshock_api.model.h5600_settings import SmartAlarm, SoundMode, WatchFace
from gshock_api.model.h5600_workout import Workout
from gshock_api.model.step_counter_data import StepCounterData
from gshock_api.protocols.standard_protocol import HANDLE_ALL_FEATURES, StandardProtocol

LEAP_SECONDS = bytes([0x25, 0x18, 0x18, 0x17, 0x20, 0x01, 0x01])
ALWAYS_CONNECT_KINDS = (9, 10)
SELF_CONNECT_KINDS = (13, 14)
REPLY_TIMEOUT = 5.0
SETUP_TIMEOUT = 20.0
SETTLE = 1.0


class H5600Protocol(StandardProtocol):
    def __init__(self) -> None:
        self._connection: Any = None
        self._reset(None)

    def _reset(self, client: Any) -> None:
        """State of one link."""
        self._client = client
        self._kind: int | None = None
        self._waiting: dict[int, asyncio.Future] = {}
        self._setup_done = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()

    def _on_link(self, connection: Any) -> None:
        client = getattr(connection, "client", connection)
        if client is not self._client:
            self._reset(client)
        self._connection = connection

    def _spawn(self, coroutine: Any) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _write(self, data: bytes) -> None:
        if self._connection is not None:
            self._spawn(self._connection.write(HANDLE_ALL_FEATURES, data))

    @property
    def data_received_handlers(self) -> dict[int, Callable[[bytes], None]]:
        handlers = dict(super().data_received_handlers)
        for code in (0x11, 0x13, 0x23, 0x28, 0x39, 0x3A, 0x3B, 0x42, 0x43, 0x50, 0x51):
            handlers[code] = self._reply_handler(code, handlers.get(code))
        kind_handler = handlers[0x10]

        def on_kind(data: bytes) -> None:
            if len(data) > 8:
                self._kind = data[8]
                logger.info(f"H5600: connection kind {self._kind}")
            kind_handler(data)

        def on_notice(data: bytes) -> None:
            logger.info(f"H5600: watch sent {bytes(data).hex(' ')} (not used)")

        # Version information and notification manager: nothing to do with them.
        handlers.update({0x20: on_notice, 0x3D: on_notice})
        handlers.update({0x10: on_kind, 0x47: self._on_setup_notice, 0x49: self._on_check})
        return handlers

    def _reply_handler(self, code: int, fallback: Callable | None) -> Callable[[bytes], None]:
        """A reply to a request made here goes to its waiter, any other to the standard handler."""

        def handle(data: bytes) -> None:
            waiter = self._waiting.pop(code, None)
            if waiter is not None and not waiter.done():
                waiter.set_result(bytes(data))
            elif fallback is not None:
                fallback(data)

        return handle

    def _on_setup_notice(self, data: bytes) -> None:
        value = data[1] if len(data) > 1 else None
        logger.info(f"H5600: watch sent 47 {value}")
        if value == 1:
            self._setup_done.set()
        elif value == 2:
            self._write(bytes([0x00, 0x01]))  # link loss alert level 1

    def _on_check(self, data: bytes) -> None:
        if len(data) > 1 and data[1] == 0:
            self._write(bytes([0x49, 0x01]))

    async def _read(self, code: int) -> bytes | None:
        waiter = asyncio.get_running_loop().create_future()
        self._waiting[code] = waiter
        logger.info(f"H5600: reading 0x{code:02x}")
        await self._connection.request(bytes([code]))
        try:
            reply = await asyncio.wait_for(waiter, REPLY_TIMEOUT)
            logger.info(f"H5600: 0x{code:02x} reply {reply.hex(' ')}")
            return reply
        except (TimeoutError, asyncio.TimeoutError):
            self._waiting.pop(code, None)
            logger.warning(f"H5600: no reply to 0x{code:02x}")
            return None

    async def get_pressed_button(self, connection: Any) -> Any:
        """Also runs the connection setup that the watch expects, once on each link."""
        self._on_link(connection)
        button = await super().get_pressed_button(connection)
        await self._set_up(connection)
        return button

    async def _set_up(self, connection: Any) -> None:
        from gshock_api.message_dispatcher import TimeIO

        async def write_back(code: int, change: Callable[[bytearray], None] | None = None) -> None:
            reply = await self._read(code)
            if reply is not None:
                value = bytearray(reply)
                if change:
                    change(value)
                await connection.write(HANDLE_ALL_FEATURES, bytes(value))

        def clear_bit(value: bytearray) -> None:
            if len(value) >= 6:
                value[5] &= ~0x04 & 0xFF

        def set_interval(value: bytearray) -> None:
            if len(value) >= 10:
                value[8:10] = b"\xDC\x05"

        async def write_time() -> None:
            await connection.write(HANDLE_ALL_FEATURES, LEAP_SECONDS)
            await TimeIO.request(connection, None, 0)

        if self._kind not in SELF_CONNECT_KINDS:
            await write_back(0x11, clear_bit)
            if self._kind in ALWAYS_CONNECT_KINDS:
                await write_back(0x3B)
                await write_back(0x3A, set_interval)
            await write_back(0x23)
            if self._kind in ALWAYS_CONNECT_KINDS:
                await connection.request(b"\x26")
            await self._read(0x28)
            await write_time()
            await self._read(0x28)
            logger.info("H5600: connection setup written")
            return

        # The watch connected by itself (automatic time adjustment): it says what it wants with 0x39.
        await write_back(0x23)
        await connection.request(b"\x26")
        condition = await self._read(0x28)
        await connection.request(b"\x20")
        value = await self._read(0x39)
        while value is not None and len(value) > 1:
            if value[1] == 0:
                allowed = condition is None or len(condition) <= 8 or not condition[8] & 0x04
                waiter = asyncio.get_running_loop().create_future()
                self._waiting[0x39] = waiter
                await connection.write(HANDLE_ALL_FEATURES, bytes([0x39, 3 if allowed else 5]))
                if not allowed:
                    break
                try:
                    value = await asyncio.wait_for(waiter, REPLY_TIMEOUT)
                except (TimeoutError, asyncio.TimeoutError):
                    break
                continue
            if value[1] == 2:
                await write_time()
            elif value[1] == 4:
                await connection.write(HANDLE_ALL_FEATURES, bytes([0x39, 4]))
            break
        logger.info(f"H5600: connection setup ended, last 0x39 value: {value.hex(' ') if value else None}")

    async def _ensure_setup(self, connection: Any) -> bool:
        self._on_link(connection)
        if self._kind is None:
            await self.get_pressed_button(connection)
        logger.info("H5600: waiting for the watch to finish its setup (47 01)")
        try:
            await asyncio.wait_for(self._setup_done.wait(), SETUP_TIMEOUT)
        except (TimeoutError, asyncio.TimeoutError):
            logger.warning("H5600: the watch did not finish its setup (no 47 01)")
            return False
        return True

    async def get_step_count(self, connection: Any, peek: bool = False) -> StepCounterData:
        """The full health read. `peek` has no effect on this watch."""
        if not await self._ensure_setup(connection):
            data = StepCounterData.unavailable()
            data.warnings.append("the watch did not finish its setup (no 47 01)")
            return data
        goal = await self._read(0x43)
        condition = await self._read(0x28)
        step_goal = int.from_bytes(goal[1:3], "little") if goal and len(goal) >= 3 else None
        return await H5600HealthIO.request(connection, step_goal, condition)

    async def get_step_count_today(self, connection: Any) -> int:
        return (await self.get_step_count(connection)).current_day_steps or 0

    async def get_workouts(
        self, connection: Any, mark_fetched: bool = False, include_fetched: bool = False
    ) -> list[Workout]:
        if not await self._ensure_setup(connection):
            raise GShockConnectionError("the watch did not finish its setup (no 47 01)")
        return await read_workouts(connection, mark_fetched, include_fetched)

    # Settings are read, changed and written back, then read again to confirm.

    async def _frame(self, connection: Any, code: int) -> bytes:
        self._on_link(connection)
        frame = await self._read(code)
        if frame is None or len(frame) != codec.SIZES[code]:
            raise GShockConnectionError(f"no usable 0x{code:02x} frame: {frame.hex(' ') if frame else None}")
        return frame

    async def _modify(self, connection: Any, code: int, change: Callable[[bytes], bytes]) -> None:
        before = await self._frame(connection, code)
        after = change(before)
        if after == before:
            return
        await connection.write(HANDLE_ALL_FEATURES, after)
        await asyncio.sleep(SETTLE)
        back = await self._frame(connection, code)
        if back != after:
            raise GShockConnectionError(f"0x{code:02x} not accepted: wrote {after.hex(' ')}, watch has {back.hex(' ')}")

    async def get_basic_settings(self, connection: Any) -> dict[str, Any]:
        from gshock_api.watch_info import watch_info

        frame = await self._frame(connection, codec.BASIC)
        return codec.decode_basic(frame, watch_info.shortLightDuration, watch_info.longLightDuration)

    async def get_settings(self, connection: Any) -> dict[str, Any]:
        return await self.get_basic_settings(connection)

    async def set_settings(self, connection: Any, settings: Any) -> None:
        from gshock_api.watch_info import watch_info

        values = json.loads(settings) if isinstance(settings, str) else dict(settings)
        await self._modify(
            connection, codec.BASIC, lambda f: codec.apply_basic(f, values, watch_info.longLightDuration)
        )

    async def get_sound_mode(self, connection: Any) -> SoundMode | None:
        return codec.decode_sound_mode(await self._frame(connection, codec.SOUND))

    async def set_sound_mode(self, connection: Any, mode: SoundMode) -> None:
        await self._modify(connection, codec.SOUND, lambda f: codec.apply_sound_mode(f, mode))

    async def get_smart_alarm(self, connection: Any) -> SmartAlarm:
        return codec.decode_smart_alarm(await self._frame(connection, codec.SMART_ALARM))

    async def set_smart_alarm(self, connection: Any, alarm: SmartAlarm) -> None:
        await self._modify(connection, codec.SMART_ALARM, lambda f: codec.apply_smart_alarm(f, alarm))

    async def get_watch_face(self, connection: Any) -> WatchFace:
        return codec.decode_watch_face(await self._frame(connection, codec.WATCH_FACE))

    async def set_watch_face(self, connection: Any, face: int) -> None:
        await self._modify(connection, codec.WATCH_FACE, lambda f: codec.apply_face_number(f, face))

    async def set_watch_face_item(self, connection: Any, slot: int, item: int) -> None:
        await self._modify(connection, codec.WATCH_FACE, lambda f: codec.apply_face_item(f, slot, item))

    async def set_home_location(self, connection: Any, latitude: float, longitude: float) -> None:
        self._on_link(connection)
        await connection.write(HANDLE_ALL_FEATURES, codec.home_location_frame(latitude, longitude))
