"""Protocol of the DW-H5600 family: the standard protocol plus the watch's connection setup and the
LifeLog read. A port of H5600Protocol, ConnectionSetup and ConnectionKeepAlive (GShockAPI)."""
import asyncio
from collections.abc import Callable
from typing import Any

from gshock_api.iolib.h5600_health_io import H5600HealthIO
from gshock_api.logger import logger
from gshock_api.model.step_counter_data import StepCounterData
from gshock_api.protocols.standard_protocol import HANDLE_ALL_FEATURES, StandardProtocol

LEAP_SECONDS = bytes([0x25, 0x18, 0x18, 0x17, 0x20, 0x01, 0x01])
ALWAYS_CONNECT_KINDS = (9, 10)
SELF_CONNECT_KINDS = (13, 14)
REPLY_TIMEOUT = 5.0
SETUP_TIMEOUT = 20.0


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
        for code in (0x11, 0x23, 0x28, 0x3A, 0x3B, 0x43, 0x39):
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

    async def get_step_count(self, connection: Any, peek: bool = False) -> StepCounterData:
        """The full health read. `peek` has no effect on this watch."""
        self._on_link(connection)
        if self._kind is None:
            await self.get_pressed_button(connection)
        logger.info("H5600: waiting for the watch to finish its setup (47 01)")
        try:
            await asyncio.wait_for(self._setup_done.wait(), SETUP_TIMEOUT)
        except (TimeoutError, asyncio.TimeoutError):
            data = StepCounterData.unavailable()
            data.warnings.append("the watch did not finish its setup (no 47 01)")
            logger.warning(f"H5600: {data.warnings[-1]}")
            return data
        goal = await self._read(0x43)
        await self._read(0x28)
        step_goal = int.from_bytes(goal[1:3], "little") if goal and len(goal) >= 3 else None
        return await H5600HealthIO.request(connection, step_goal)

    async def get_step_count_today(self, connection: Any) -> int:
        return (await self.get_step_count(connection)).current_day_steps or 0
