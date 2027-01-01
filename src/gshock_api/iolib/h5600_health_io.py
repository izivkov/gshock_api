"""The LifeLog read of the DW-H5600 family: a port of H5600LifeLogSync and H5600HealthIO (GShockAPI)."""
import asyncio

from gshock_api.iolib import h5600_health_decoder
from gshock_api.iolib.connection_protocol import ConnectionProtocol
from gshock_api.logger import logger
from gshock_api.model.step_counter_data import StepCounterData

DRSP_HANDLE, CONVOY_HANDLE = 0x11, 0x14
READY = bytes(3)
SETUP_FIRST = bytes([0x04]) + bytes(9)
SETUP_SECOND = bytes([0x04, 0x01, 0x18, 0x00, 0x18, 0x00, 0x00, 0x00, 0xDC, 0x05])
SETUP_THIRD = bytes([0x06]) + bytes(13)
ACK_FRAGMENT = bytes([0x07]) + bytes(14)
START = bytes([0x00, 0x2E, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF])
BATTERY_LOW, TOO_COLD, BUSY = 1, 2, 4


class LifeLogSync:
    """The handshake and transfer as a state machine: each message gives the writes to make."""

    def __init__(self) -> None:
        self.phase = "polling"
        self.refused: int | None = None
        self._second_sent = False
        self._six_echoes = 0

    @staticmethod
    def not_ready_reason(data: bytes) -> int | None:
        return data[2] if len(data) >= 3 and data[0] == 0 and data != READY else None

    def on_message(self, handle: int, data: bytes) -> list[tuple[int, bytes]]:
        if handle == DRSP_HANDLE:
            return self._on_drsp(data)
        if self.phase == "polling":
            if data == READY:
                self.phase = "setup"
                return [(CONVOY_HANDLE, SETUP_FIRST)]
            if self.not_ready_reason(data) in (BATTERY_LOW, TOO_COLD):
                self.refused = self.not_ready_reason(data)
                self.phase = "done"
                return []
            return [(CONVOY_HANDLE, READY)]
        if self.phase == "setup" and data[:2] == b"\x04\x00":
            if not self._second_sent:
                self._second_sent = True
                return [(CONVOY_HANDLE, SETUP_SECOND)]
            self.phase = "setup_wait"
            return [(CONVOY_HANDLE, SETUP_THIRD)]
        if self.phase == "setup_wait" and len(data) == 9 and data[0] == 0x06:
            self._six_echoes += 1
            if self._six_echoes == 1:
                return [(CONVOY_HANDLE, data)]
            self.phase = "transfer"
            return [(DRSP_HANDLE, START)]
        if self.phase == "transfer" and data[:1] == b"\x05":
            return [(CONVOY_HANDLE, ACK_FRAGMENT)]
        return []

    def _on_drsp(self, data: bytes) -> list[tuple[int, bytes]]:
        if self.phase != "transfer" or len(data) < 2 or data[1] != 0x2E or data[0] not in (0x00, 0x04, 0x07):
            return []
        if data[0] == 0x04:
            self.phase = "done"
        return [(DRSP_HANDLE, data)]


class H5600HealthIO:
    MAX_ATTEMPTS = 3
    OVERALL_TIMEOUT = 180.0
    READY_WAIT = 60.0
    BUSY_GIVE_UP = 8.0
    STALL = 20.0
    STALL_AFTER_BLOCK = 10.0
    POLL_TIMEOUT = 1.0

    _queue: asyncio.Queue | None = None
    _lock: asyncio.Lock | None = None

    @staticmethod
    def is_active() -> bool:
        return H5600HealthIO._queue is not None

    @staticmethod
    def on_drsp(data: bytes) -> None:
        if H5600HealthIO._queue is not None:
            H5600HealthIO._queue.put_nowait((DRSP_HANDLE, data))

    @staticmethod
    def on_convoy(data: bytes) -> None:
        if H5600HealthIO._queue is not None:
            H5600HealthIO._queue.put_nowait((CONVOY_HANDLE, data))

    @staticmethod
    async def request(
        connection: ConnectionProtocol,
        step_goal: int | None = None,
        watch_condition: bytes | None = None,
    ) -> StepCounterData:
        """Reads the LifeLog. The connection setup must be done (see H5600Protocol)."""
        if H5600HealthIO._lock is None:
            H5600HealthIO._lock = asyncio.Lock()
        async with H5600HealthIO._lock:
            why = "the watch did not answer"
            for attempt in range(1, H5600HealthIO.MAX_ATTEMPTS + 1):
                data, why = await H5600HealthIO._attempt(connection, step_goal, watch_condition)
                if data is not None:
                    return data
                if why is not None:
                    break
                why = "the watch did not answer"
                logger.warning(f"H5600: attempt {attempt} of {H5600HealthIO.MAX_ATTEMPTS} failed")
            logger.warning(f"H5600: LifeLog not read: {why}")
            data = StepCounterData.unavailable()
            data.warnings.append(why)
            return data

    @staticmethod
    async def _attempt(
        connection: ConnectionProtocol,
        step_goal: int | None,
        watch_condition: bytes | None,
    ) -> tuple[StepCounterData | None, str | None]:
        """(data, None) on success, (None, reason) to give up, (None, None) to try again."""
        sync = LifeLogSync()
        notifications: list[bytes] = []
        announced: dict[int, int] = {}
        confirmed: set[int] = set()
        confirmed_count = 0
        loop = asyncio.get_running_loop()
        started = loop.time()
        only_busy: bool | None = None
        queue: asyncio.Queue = asyncio.Queue()
        H5600HealthIO._queue = queue
        try:
            logger.info("H5600: LifeLog read starts, polling the watch")
            await connection.write(DRSP_HANDLE, START)
            await connection.write(CONVOY_HANDLE, READY)
            phase, polls = sync.phase, 0
            while sync.phase != "done" and loop.time() - started < H5600HealthIO.OVERALL_TIMEOUT:
                polling = sync.phase == "polling"
                stall = H5600HealthIO.STALL_AFTER_BLOCK if confirmed else H5600HealthIO.STALL
                if polling and loop.time() - started > H5600HealthIO.READY_WAIT:
                    return None, "the watch was not ready"
                try:
                    handle, message = await asyncio.wait_for(
                        queue.get(), H5600HealthIO.POLL_TIMEOUT if polling else stall
                    )
                except (TimeoutError, asyncio.TimeoutError):
                    if not polling:
                        logger.warning("H5600: the transfer stalled")
                        break
                    polls += 1
                    logger.info(f"H5600: no answer to poll, trying again ({polls})")
                    await connection.write(CONVOY_HANDLE, READY)
                    continue

                if handle == CONVOY_HANDLE:
                    notifications.append(message)
                    if message[:1] != b"\x05" or len(notifications) % 100 == 0:
                        logger.info(f"H5600: CONVOY #{len(notifications)} {message.hex(' ')}")
                elif len(message) >= 6 and message[:2] == b"\x00\x2E" and message[2] != 0xFF:
                    announced[message[2]] = int.from_bytes(message[3:6], "little")
                elif len(message) >= 3 and message[:2] == b"\x07\x2E" and sync.phase == "transfer":
                    confirmed.add(message[2])
                    confirmed_count = len(notifications)

                if handle == DRSP_HANDLE:
                    logger.info(f"H5600: DRSP {message.hex(' ')}")
                writes = sync.on_message(handle, message)
                if sync.phase != phase:
                    phase = sync.phase
                    logger.info(f"H5600: phase {phase}")
                if polling and handle == CONVOY_HANDLE and sync.phase == "polling":
                    only_busy = only_busy is not False and sync.not_ready_reason(message) == BUSY
                    if only_busy and loop.time() - started > H5600HealthIO.BUSY_GIVE_UP:
                        return None, "the watch is busy"
                    await asyncio.sleep(H5600HealthIO.POLL_TIMEOUT)
                for target, payload in writes:
                    await connection.write(target, payload)

            if sync.refused is not None:
                return None, "battery too low" if sync.refused == BATTERY_LOW else "watch too cold"
            if sync.phase == "done":
                data = h5600_health_decoder.decode(
                    notifications,
                    announced,
                    step_goal=step_goal,
                    watch_condition=watch_condition,
                )
                return data, None if data is not None else "no LifeLog header in the data"
            # Stalled or out of time: keep the blocks the watch confirmed, if any.
            if not confirmed:
                return None, None
            data = h5600_health_decoder.decode(
                notifications[:confirmed_count],
                {k: v for k, v in announced.items() if k in confirmed},
                step_goal=step_goal,
                watch_condition=watch_condition,
            )
            if data is not None:
                data.stopped_early = True
            return data, None
        finally:
            H5600HealthIO._queue = None
