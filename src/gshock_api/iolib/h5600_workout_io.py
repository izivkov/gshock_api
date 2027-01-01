"""The workout transfer of the DW-H5600: a port of WorkoutTransfer (GShockAPI)."""
import asyncio

from gshock_api.iolib import h5600_workout_decoder as decoder
from gshock_api.iolib.connection_protocol import ConnectionProtocol
from gshock_api.iolib.h5600_health_io import CONVOY_HANDLE, DRSP_HANDLE, H5600HealthIO
from gshock_api.logger import logger
from gshock_api.model.h5600_workout import Workout

SESSION, GROUP, HEADER, DATA, LAPS = 0x1C, 0x1D, 0x1E, 0x1F, 0x20
REPLY_TIMEOUT = 10.0
BLOCK_GAP = 0.3


class WorkoutTransferError(Exception):
    pass


def request_frame(category: int, address: int = 0, length: int = 0) -> bytes:
    return bytes([0, category]) + address.to_bytes(4, "little") + length.to_bytes(4, "little")


class WorkoutTransfer:
    def __init__(self, connection: ConnectionProtocol, queue: asyncio.Queue) -> None:
        self.connection = connection
        self.queue = queue
        self.params_sent = False

    async def drsp(self, data: bytes) -> None:
        logger.debug(f"H5600 workout: DRSP -> {data.hex(' ')}")
        await self.connection.write(DRSP_HANDLE, data)

    async def bulk(self, data: bytes) -> None:
        logger.debug(f"H5600 workout: CONVOY -> {data.hex(' ')}")
        await self.connection.write(CONVOY_HANDLE, data)

    async def next(self, timeout: float = REPLY_TIMEOUT) -> tuple[int, bytes] | None:
        try:
            return await asyncio.wait_for(self.queue.get(), timeout)
        except (TimeoutError, asyncio.TimeoutError):
            return None

    async def await_bulk(self, kind: int) -> bytes:
        while (message := await self.next()) is not None:
            handle, data = message
            if handle == CONVOY_HANDLE and data[:1] == bytes([kind]):
                return data
        raise WorkoutTransferError(f"no answer of kind {kind:02x}")

    async def start(self) -> None:
        opening = request_frame(SESSION)
        await self.drsp(opening)
        echoed = False
        for _ in range(15):
            await self.bulk(bytes(3))
            state = None
            while state is None:
                message = await self.next()
                if message is None:
                    raise WorkoutTransferError("the watch did not answer the start")
                handle, data = message
                if data == opening:
                    echoed = True
                elif data[:1] == b"\x03" and len(data) >= 2:
                    raise WorkoutTransferError(f"the watch refused the transfer (reason {data[1]})")
                elif handle == CONVOY_HANDLE and data[:1] == b"\x00":
                    state = data
            if len(state) < 2 or state[1] == 0:
                break
            reason = state[2] if len(state) > 2 else 0
            if reason in (1, 2):
                raise WorkoutTransferError("battery too low" if reason == 1 else "watch too cold")
            await asyncio.sleep(2.0)
        else:
            raise WorkoutTransferError("the watch stayed busy")
        while not echoed:
            message = await self.next(60.0)
            if message is None:
                raise WorkoutTransferError("the watch did not open the session")
            echoed = message[1] == opening

        self.params_sent = True
        await self.bulk(bytes([4]) + bytes(9))
        await self.await_bulk(4)
        await self.bulk(bytes([4, 1, 0x18, 0, 0x18, 0, 0, 0, 0xDC, 5]))
        await self.await_bulk(4)
        await self.bulk(bytes([6]) + bytes(13))
        await self.bulk(await self.await_bulk(6))
        await self.await_bulk(6)

    async def finish(self, abort: bool) -> None:
        if self.params_sent:
            for parameters in (bytes([4]) + bytes(9), bytes([4, 1, 0x30, 1, 0x40, 1, 4, 0, 0xDC, 5])):
                await self.bulk(parameters)
                try:
                    await self.await_bulk(4)
                except WorkoutTransferError:
                    pass
        await self.drsp(bytes([3 if abort else 4, SESSION]))

    async def read(self, category: int, address: int, length: int, chunk: int) -> bytes:
        ours = request_frame(category, address, length)
        resent = False
        for _ in range(2):
            assembler = decoder.ChunkAssembler(length, chunk)
            stale: bytes | None = None
            bad = 0
            if category in (DATA, LAPS):
                await asyncio.sleep(BLOCK_GAP)
            await self.drsp(ours)
            while (message := await self.next()) is not None:
                handle, data = message
                if handle == CONVOY_HANDLE:
                    if stale is None and len(data) > 1 and data[0] == 0x05:
                        assembler.feed(data[1:])
                    continue
                kind = data[0] if data else None
                if len(data) == len(ours) and kind == 0 and GROUP <= data[1] <= LAPS:
                    if data != ours:
                        stale = data  # the watch replays an earlier read
                    continue
                if stale is not None and kind in (0x07, 0x09):
                    await self.drsp(data if len(data) >= 2 else bytes([kind, stale[1]]))
                    if resent:
                        break
                    resent, stale = True, None
                    assembler = decoder.ChunkAssembler(length, chunk)
                    await asyncio.sleep(BLOCK_GAP)
                    await self.drsp(ours)
                    continue
                echo = data if len(data) >= 2 else bytes([kind or 0, category])
                if kind == 0x07:
                    if assembler.end_sector():
                        await self.drsp(echo)
                        if (result := assembler.result()) is not None:
                            return result
                    else:
                        bad += 1
                        if bad >= 2:
                            break
                        assembler.drop_sector()
                        await self.drsp(bytes([0x08, category]))
                        await self.drsp(bytes([0x06, category]))
                elif kind == 0x06:
                    assembler.drop_sector()
                elif kind == 0x09:
                    await self.drsp(echo)
                    await self.drsp(bytes([0x04, category]))
                    if (result := assembler.result()) is not None:
                        return result
                    await self.drsp(bytes([0x03, category]))
                    break  # incomplete: ask once more
                elif kind == 0x03:
                    raise WorkoutTransferError(f"the watch ended the read of {category:02x}")
            else:
                break  # nothing came
        raise WorkoutTransferError(f"could not read {category:02x} at {address}")

    async def chain(self, category: int, address: int, announced: int) -> list[bytes]:
        blocks: list[bytes] = []
        seen: set[int] = set()
        next_one: int | None = address if announced and address != decoder.END else None
        while next_one is not None and next_one not in seen and len(blocks) < 2048:
            seen.add(next_one)
            blocks.append(await self.read(category, next_one, decoder.BLOCK_SIZE, 512))
            next_one = decoder.next_address(blocks[-1])
        if blocks:
            await self.drsp(bytes([0x04, category]))
        return blocks

    async def run(self, mark_fetched: bool, include_fetched: bool) -> list[Workout]:
        workouts: list[Workout] = []
        ok = False
        try:
            await self.start()
            group = b"".join([await self.read(GROUP, i * 256, 256, 256) for i in range(4)])
            fetched = decoder.fetched_slots(group)
            slots = [s for s in decoder.used_slots(group) if include_fetched or s not in fetched]
            logger.info(f"H5600 workout: reading slots {slots}")
            headers = []
            for slot in slots:
                header = decoder.parse_header(await self.read(HEADER, 4096 + 256 * slot, 256, 256))
                if header is None:
                    raise WorkoutTransferError(f"bad header in slot {slot}")
                headers.append((slot, header))
            headers.sort(key=lambda item: (item[1]["start"] is None, str(item[1]["start"])))
            for index, (slot, header) in enumerate(headers):
                data = await self.chain(DATA, header["data_address"], header["data_bytes"])
                laps = await self.chain(LAPS, header["lap_address"], header["lap_bytes"])
                await self.chain(LAPS, header["minute_lap_address"], header["minute_lap_bytes"])
                workouts.append(decoder.build_workout(slot, header, data, laps))
                if mark_fetched:
                    fetched.add(slot)
                    await self.bulk(decoder.fetched_mark(fetched, index == len(headers) - 1))
                    await self.await_bulk(7)
                    await asyncio.sleep(1.0)
            ok = True
        except WorkoutTransferError as error:
            logger.warning(f"H5600 workout: {error}")
            if not workouts:
                raise
        finally:
            await self.finish(abort=not ok)
        return workouts


async def read_workouts(
    connection: ConnectionProtocol, mark_fetched: bool = False, include_fetched: bool = False
) -> list[Workout]:
    """Reads the workouts. The connection setup must be done. Shares the health read's lock and queue."""
    if H5600HealthIO._lock is None:
        H5600HealthIO._lock = asyncio.Lock()
    async with H5600HealthIO._lock:
        queue: asyncio.Queue = asyncio.Queue()
        H5600HealthIO._queue = queue
        try:
            return await WorkoutTransfer(connection, queue).run(mark_fetched, include_fetched)
        finally:
            H5600HealthIO._queue = None
