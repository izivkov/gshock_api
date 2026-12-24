"""The DW-H5600 LifeLog transfer: runs the sequencer against the watch, with the waiting, the retries and the stall watch.

Port of GShockAPI's ``H5600HealthIO`` (Kotlin).

The transfer does not subscribe to anything. Every notification reaches it through the protocol's routing
(``H5600Protocol.extract_key``): while a transfer is active, the watch's DRSP, CONVOY and STATUS messages go to ``on_drsp``,
``on_convoy`` and ``on_status`` here, and the watch's own ``49`` (connection check) and ``47`` (setup) messages always go to the
keep-alive, also in the middle of a transfer. (The earlier Python version subscribed to the three characteristics a second
time, which replaced the connection's own handler and left every later command without an answer.)

One read is up to three attempts. An attempt ends done, refused (battery low, too cold), busy (the watch says so for a while),
not ready in time, stalled (what was confirmed is kept) or lost (the link dropped).
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
from collections.abc import Awaitable, Callable
from datetime import tzinfo
from typing import Any

from gshock_api.iolib.h5600_connection import H5600Link, write_back_value
from gshock_api.iolib.h5600_connection_setup import ConnectionSetup, SetupWait
from gshock_api.iolib.h5600_health_decoder import H5600HealthDecoder
from gshock_api.iolib.h5600_lifelog_sync import H5600Channel, H5600LifeLogSync, H5600Write, NotReadyAnswers
from gshock_api.logger import logger
from gshock_api.model.step_counter_data import StepCounterData

HANDLE_READ_REQUEST = 0x0C
HANDLE_ALL_FEATURES = 0x0E
HANDLE_DATA_REQUEST = 0x11
HANDLE_CONVOY = 0x14

STEP_GOAL_COMMAND = 0x43
WATCH_CONDITION_COMMAND = 0x28
ANNOUNCEMENT_BYTES = 6
BULK_PREFIX = 0x05
BULK_LOG_EVERY = 50
HEX_PREVIEW_BYTES = 16


def _hex(data: bytes, limit: int = HEX_PREVIEW_BYTES) -> str:
    shown = " ".join(f"{b:02x}" for b in data[:limit])
    return f"{shown} ..." if len(data) > limit else shown


class _Outcome:
    def __init__(self, data: StepCounterData, restart: bool = False, lost: bool = False) -> None:
        self.data = data
        self.restart = restart
        self.lost = lost


class _Transfer:
    """The state of one attempt."""

    def __init__(self, sync: H5600LifeLogSync, zone: tzinfo | None) -> None:
        self.sync = sync
        self.zone = zone
        self.notifications: list[bytes] = []
        self.announcements: dict[int, int] = {}
        self.confirmed: set[int] = set()
        self.confirmed_notifications = 0
        self.convoy_replies: asyncio.Queue[bytes] = asyncio.Queue()
        self.setup_replies: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.outbox: asyncio.Queue[tuple[list[H5600Write], bool] | None] = asyncio.Queue()
        self.write_lock = asyncio.Lock()
        self.finished = asyncio.Event()
        self.not_ready = NotReadyAnswers()
        self.last_frame = time.monotonic()
        self.bulk_count = 0
        self.watch_condition: bytes | None = None
        self.stalled = False
        self.busy = False
        self.silent = False
        self.lost = False
        self.stall_limit_s = 0.0


class H5600HealthIO:
    # Timing, in seconds. Class attributes so that a caller (or a test) can shorten them.
    OVERALL_TIMEOUT_S = 180.0
    POLL_REPLY_TIMEOUT_S = 1.0
    SETUP_REPLY_TIMEOUT_S = 5.0
    ready_wait_s = 60.0
    stall_s = 20.0
    stall_after_block_s = 10.0
    busy_give_up_s = 8.0
    MAX_TRANSFER_ATTEMPTS = 3

    #: The setup reads of one transfer. Once the watch has said ``47 01`` (the connection setup is done) only the step goal and
    #: the watch condition are read; before that, or when the watch never says it, the whole sequence is replayed.
    SETUP_COMMANDS: tuple[int, ...] = H5600LifeLogSync.SETUP_COMMANDS
    QUICK_SETUP_COMMANDS: tuple[int, ...] = (0x43, 0x28)

    #: What the screen shows while a read is retried, or None.
    status: str | None = None
    #: Why the last read gave nothing, in words for a person, or None.
    last_error: str | None = None

    #: Optional hooks (the workout download of the Kotlin library runs here once it is ported).
    workouts_first: Callable[[bytes | None], Awaitable[bool]] | None = None
    after_read: Callable[[bytes | None], Awaitable[None]] | None = None

    _active: _Transfer | None = None
    _request_running = False
    _link_lost_during_request = False
    _request_started = 0.0
    _setup_waiting = False
    _connection: Any = None
    _workouts_tried = False

    # ---- state ------------------------------------------------------------------------------------------------------

    @classmethod
    def is_active(cls) -> bool:
        """True while a transfer runs: the protocol routes the watch's messages to it."""
        return cls._active is not None

    @classmethod
    def is_awaiting_setup_reply(cls) -> bool:
        return cls._setup_waiting

    @classmethod
    def on_link_lost(cls) -> None:
        """The link dropped: a running transfer ends at once, and the read does not try again."""
        if cls._request_running:
            cls._link_lost_during_request = True
        transfer = cls._active
        if transfer is None:
            return
        transfer.lost = True
        transfer.setup_replies.put_nowait(None)
        transfer.finished.set()

    # ---- the notifications ------------------------------------------------------------------------------------------

    @classmethod
    def on_drsp(cls, data: bytes) -> None:
        cls._on_notification(H5600Channel.DRSP, bytes(data))

    @classmethod
    def on_convoy(cls, data: bytes) -> None:
        cls._on_notification(H5600Channel.CONVOY, bytes(data))

    @classmethod
    def on_status(cls, data: bytes) -> None:
        cls._on_notification(H5600Channel.STATUS, bytes(data))

    @classmethod
    def _on_notification(cls, channel: H5600Channel, data: bytes) -> None:
        transfer = cls._active
        if transfer is None:
            return
        transfer.last_frame = time.monotonic()
        if channel == H5600Channel.CONVOY:
            transfer.convoy_replies.put_nowait(data)
            if transfer.sync.is_polling:
                line = transfer.not_ready.line(data)
                if line:
                    logger.info(f"H5600: {line}")
            transfer.notifications.append(data)
            transfer.bulk_count += 1
            if data[:1] != bytes([BULK_PREFIX]) or transfer.bulk_count % BULK_LOG_EVERY == 0:
                logger.debug(f"H5600: CONVOY <- {_hex(data)} ({len(data)} B, #{transfer.bulk_count})")
        elif channel == H5600Channel.DRSP:
            logger.info(f"H5600: DRSP <- {_hex(data)}")
            announced = cls._announcement(data)
            if announced is not None:
                transfer.announcements[announced[0]] = announced[1]
                logger.info(f"H5600: announced index 0x{announced[0]:x} length {announced[1]}")
            # The watch ended a block; the echo confirms it, and the watch does not send it again.
            if len(data) >= 3 and data[0] == 0x07 and data[1] == 0x2E and transfer.sync.is_transferring:
                transfer.confirmed.add(data[2])
                transfer.confirmed_notifications = len(transfer.notifications)
        else:
            logger.info(f"H5600: STATUS <- {_hex(data)}")
            if data[:1] == bytes([WATCH_CONDITION_COMMAND]):
                transfer.watch_condition = data
            transfer.setup_replies.put_nowait(data)

        following = transfer.sync.on_message(channel, data)
        # While polling, the watchdog owns the poll timing: the busy re-polls the sequencer schedules would duplicate it.
        pending = [w for w in following if w.delay_ms == 0] if transfer.sync.is_polling else following
        # A refused read (battery low, too cold) ends at once.
        done = transfer.sync.is_finished or transfer.sync.refused_reason is not None
        if pending or done:
            # Writes go out in the order they were decided, then completion is signalled, so the request does not resume
            # and clean up before the last write (the END echo of 04 2e) is out.
            transfer.outbox.put_nowait((pending, done))

    @staticmethod
    def _announcement(data: bytes) -> tuple[int, int] | None:
        if len(data) < ANNOUNCEMENT_BYTES or data[0] != 0x00 or data[1] != 0x2E or data[2] == 0xFF:
            return None
        return data[2], data[3] | (data[4] << 8) | (data[5] << 16)

    # ---- the request ------------------------------------------------------------------------------------------------

    @classmethod
    async def request(cls, connection: Any, peek: bool = True, zone: tzinfo | None = None) -> StepCounterData:
        """Reads the watch's LifeLog. Never raises for a watch that does not answer: the result is then
        ``StepCounterData.unavailable()`` and ``last_error`` says why. Only one read runs at a time."""
        if cls._request_running:
            logger.warning("H5600: a LifeLog read is already running")
            return StepCounterData.unavailable()
        cls._request_running = True
        cls._link_lost_during_request = False
        cls._workouts_tried = False
        cls.last_error = None
        cls._request_started = time.monotonic()
        cls._connection = connection
        H5600Link.attach(connection)
        try:
            # The transfer starts when the watch's own setup is done (47 01): the connection setup runs first. A program that
            # never read 0x10 gets its setup started here. If the watch never says it, the transfer still goes on, with the
            # full setup replay (the Kotlin library leaves such a link alone and reads at the next one).
            ConnectionSetup.ensure_started()
            if ConnectionSetup.step_name() != "IDLE":
                waited = await ConnectionSetup.await_watch_setup_result()
                if waited == SetupWait.LINK_GONE:
                    cls.last_error = "The watch disconnected before its setup ended. It is read again at the next connection."
                    logger.info("H5600: LifeLog read skipped: the link dropped before the watch's setup ended")
                    return dataclasses.replace(StepCounterData.unavailable(), at_next_link=StepCounterData.NEXT_LINK_DROPPED)
                if waited == SetupWait.TIMED_OUT:
                    logger.warning("H5600: the watch did not report its setup (47 01); the LifeLog read goes on with the full setup")
            return await cls._run_attempts(connection, peek, zone)
        finally:
            cls._request_running = False
            cls.status = None
            ConnectionSetup.on_transfer_ended()

    @classmethod
    async def _run_attempts(cls, connection: Any, peek: bool, zone: tzinfo | None) -> StepCounterData:
        for attempt in range(1, cls.MAX_TRANSFER_ATTEMPTS + 1):
            cls.status = (
                None
                if attempt == 1
                else f"LifeLog data failed, trying again (attempt {attempt} of {cls.MAX_TRANSFER_ATTEMPTS})"
            )
            if cls._link_lost_during_request:
                outcome = _Outcome(StepCounterData.unavailable(), lost=True)
            else:
                outcome = await cls._run_attempt(connection, zone, peek)
            if outcome.lost or cls._link_lost_during_request:
                cls.last_error = "The watch disconnected during the LifeLog read. It is read again at the next connection."
                logger.info(f"H5600: LifeLog read stopped: the link dropped (attempt {attempt})")
                return StepCounterData.unavailable()
            if not outcome.restart:
                return outcome.data
            logger.warning(f"H5600: the watch did not answer; attempt {attempt} of {cls.MAX_TRANSFER_ATTEMPTS} failed")
        cls.last_error = (
            f"LifeLog data could not be read after {cls.MAX_TRANSFER_ATTEMPTS} tries. Open the Health screen to try again."
        )
        logger.error(f"H5600: giving up after {cls.MAX_TRANSFER_ATTEMPTS} attempts")
        return StepCounterData.unavailable()

    @classmethod
    async def _run_attempt(cls, connection: Any, zone: tzinfo | None, peek: bool) -> _Outcome:
        transfer = _Transfer(H5600LifeLogSync(), zone)
        cls._active = transfer
        writer = asyncio.create_task(cls._write_outbox(connection, transfer))
        ending: str | None = None
        try:
            logger.info(f"H5600: LifeLog attempt start (peek={peek})")
            step_goal = await cls._run_setup(connection, transfer)
            if transfer.lost:
                return _Outcome(StepCounterData.unavailable(), lost=True)
            logger.info(f"H5600: setup finished, step goal={step_goal}")

            workouts_read = False
            if cls._workouts_tried:
                workouts_read = True
            elif cls.workouts_first is not None:
                workouts_read = await cls.workouts_first(transfer.watch_condition)
                cls._workouts_tried = workouts_read
            if transfer.lost:
                return _Outcome(StepCounterData.unavailable(), lost=True)

            # The official app writes START before the first poll. The watch acknowledges it on DRSP once it is ready;
            # without this write the first poll gets no reply.
            await cls._send(connection, transfer, H5600Write(H5600Channel.DRSP, H5600LifeLogSync.START))
            for write in transfer.sync.start():
                await cls._send(connection, transfer, write)

            watchdog = asyncio.create_task(cls._watch(connection, transfer))
            try:
                await asyncio.wait_for(transfer.finished.wait(), cls.OVERALL_TIMEOUT_S)
                completed = True
            except asyncio.TimeoutError:
                completed = False
            finally:
                watchdog.cancel()
                await asyncio.gather(watchdog, return_exceptions=True)

            if transfer.lost:
                ending = "link lost"
            elif transfer.sync.refused_reason is not None:
                ending = "refused"
            elif transfer.busy:
                ending = "watch busy"
            elif transfer.silent:
                ending = "not ready"
            elif transfer.stalled:
                ending = "stalled"
            elif not completed:
                ending = "timed out"
            else:
                ending = "done"

            if transfer.lost:
                return _Outcome(StepCounterData.unavailable(), lost=True)
            if transfer.sync.refused_reason is not None:
                return cls._refused(transfer.sync.refused_reason)
            if transfer.busy:
                return cls._busy_until_next_link()
            if transfer.silent:
                return cls._not_ready_in_time()
            if transfer.stalled or not completed:
                return cls._after_stall(transfer, step_goal)

            notifications = list(transfer.notifications)
            announcements = dict(transfer.announcements)
            logger.info(f"H5600: transfer finished: {len(notifications)} CONVOY notifications, announcements={announcements}")
            decoded = H5600HealthDecoder.decode(
                notifications, announcements, zone=transfer.zone, step_goal=step_goal, watch_condition=transfer.watch_condition
            )
            if decoded is None:
                stream = H5600HealthDecoder.lifelog_stream(notifications, announcements)
                logger.warning(f"H5600: no LifeLog header in {len(stream)} stream bytes; first bytes {_hex(stream, 20)}")
                return _Outcome(StepCounterData.unavailable())

            hours = [i for i, v in enumerate(decoded.hourly_by_hour) if (v or 0) > 0]
            logger.info(f"H5600: decoded steps={decoded.current_day_steps} goal={step_goal} hours={hours}")
            logger.info(
                f"H5600: LifeLog read done: steps {decoded.current_day_steps} "
                f"in {time.monotonic() - cls._request_started:.1f} s"
            )
            # Workouts read before START are not read a second time after the LifeLog.
            if not workouts_read and cls.after_read is not None:
                try:
                    await cls.after_read(transfer.watch_condition)
                except Exception as error:
                    logger.warning(f"H5600: the step after the read failed: {error}")
            return _Outcome(decoded)
        finally:
            # Every attempt that sent START, also one that stalled or was not ready: which sections the watch announced.
            if ending is not None:
                logger.info(
                    "H5600: "
                    + H5600HealthDecoder.announced_line(dict(transfer.announcements), set(transfer.confirmed), ending)
                )
            cls._setup_waiting = False
            cls._active = None
            transfer.setup_replies.put_nowait(None)
            transfer.outbox.put_nowait(None)
            await asyncio.gather(writer, return_exceptions=True)
            logger.info("H5600: attempt end")

    # ---- how an attempt ends ----------------------------------------------------------------------------------------

    @classmethod
    def _busy_until_next_link(cls) -> _Outcome:
        logger.info("H5600: LifeLog read: the watch is busy (reason 4); read at the next link")
        cls.last_error = "The watch is busy. The LifeLog is read at the next connection."
        return _Outcome(dataclasses.replace(StepCounterData.unavailable(), at_next_link=StepCounterData.NEXT_LINK_BUSY))

    @classmethod
    def _refused(cls, reason: int) -> _Outcome:
        why = (
            "the watch battery is too low for the LifeLog read"
            if reason == H5600LifeLogSync.REASON_BATTERY_LOW
            else "the watch is too cold for the LifeLog read"
        )
        logger.warning(f"H5600: {why} (reason {reason})")
        cls.last_error = f"The LifeLog read ended: {why}."
        return _Outcome(StepCounterData.unavailable())

    @classmethod
    def _not_ready_in_time(cls) -> _Outcome:
        why = f"the watch was not ready in {int(cls.ready_wait_s)} s"
        logger.info(f"H5600: LifeLog read ended: {why}, no further attempt in this read")
        cls.last_error = f"The LifeLog read ended: {why}. Open the Health screen to try again."
        return _Outcome(StepCounterData.unavailable())

    @classmethod
    def _after_stall(cls, transfer: _Transfer, step_goal: int | None) -> _Outcome:
        notifications = transfer.notifications[: transfer.confirmed_notifications]
        announced = {k: v for k, v in transfer.announcements.items() if k in transfer.confirmed}
        blocks = len(transfer.confirmed)
        if transfer.stalled:
            logger.info(
                f"H5600: LifeLog attempt ended: no frame from the watch for {int(transfer.stall_limit_s)} s "
                f"({blocks} blocks confirmed before)"
            )
        else:
            logger.info(f"H5600: LifeLog attempt ended: its {int(cls.OVERALL_TIMEOUT_S)} s ran out ({blocks} blocks confirmed before)")
        kept = (
            None
            if blocks == 0
            else H5600HealthDecoder.decode(notifications, announced, transfer.zone, step_goal, transfer.watch_condition)
        )
        if kept is None:
            return _Outcome(StepCounterData.unavailable(), restart=True)
        cls.last_error = (
            "The watch stopped answering during the LifeLog read. What it had sent is kept; the rest is read at the next read."
        )
        logger.info(
            f"H5600: LifeLog read stopped early: steps {kept.current_day_steps} from {blocks} confirmed blocks, "
            "the rest stays on the watch"
        )
        return _Outcome(dataclasses.replace(kept, stopped_early=True))

    # ---- the watchdogs ----------------------------------------------------------------------------------------------

    @classmethod
    async def _watch(cls, connection: Any, transfer: _Transfer) -> None:
        await cls._keep_polling(connection, transfer)
        await cls._watch_stall(transfer)

    @classmethod
    async def _keep_polling(cls, connection: Any, transfer: _Transfer) -> None:
        """Re-polls while the watch is silent or busy; gives up on a watch that stays busy (reason 4) or never gets ready."""
        started = time.monotonic()
        not_ready = 0
        only_busy: bool | None = None  # every answer so far busy with reason 4 (None: none yet)
        while not transfer.finished.is_set():
            try:
                reply: bytes | None = await asyncio.wait_for(transfer.convoy_replies.get(), cls.POLL_REPLY_TIMEOUT_S)
            except asyncio.TimeoutError:
                reply = None
            if not transfer.sync.is_polling:
                break
            not_ready += 1
            if reply is not None:
                only_busy = only_busy is not False and H5600LifeLogSync.not_ready_reason(reply) == H5600LifeLogSync.REASON_BUSY
            elapsed = time.monotonic() - started
            if only_busy is True and elapsed > cls.busy_give_up_s:
                logger.info(f"H5600: watch busy (reason 4) since the first poll, {not_ready} polls; the read waits for the next link")
                transfer.busy = True
                transfer.finished.set()
                break
            if elapsed > cls.ready_wait_s:
                logger.warning(f"H5600: watch not ready after {int(cls.ready_wait_s)} s ({not_ready} polls); the read ends")
                transfer.silent = True
                transfer.finished.set()
                break
            if reply is None:
                logger.warning(f"H5600: no reply to poll within {int(cls.POLL_REPLY_TIMEOUT_S * 1000)} ms, retry #{not_ready}")
            else:
                logger.warning(f"H5600: watch busy, retry #{not_ready}")
                await asyncio.sleep(cls.POLL_REPLY_TIMEOUT_S)
            await cls._send(connection, transfer, H5600Write(H5600Channel.CONVOY, bytes([0x00, 0x00, 0x00])))

    @classmethod
    async def _watch_stall(cls, transfer: _Transfer) -> None:
        """Ends the attempt when no frame arrives for too long: 20 s before the first confirmed block, 10 s after one."""
        transfer.last_frame = time.monotonic()
        while not transfer.finished.is_set():
            quiet = time.monotonic() - transfer.last_frame
            limit = cls.stall_s if not transfer.confirmed else min(cls.stall_s, cls.stall_after_block_s)
            if quiet <= limit:
                # The next check lands just past the limit.
                await asyncio.sleep(min(max(limit - quiet + 0.005, 0.01), 1.0))
                continue
            transfer.stall_limit_s = limit
            line = cls.stall_line(quiet, limit, len(transfer.confirmed), len([k for k in transfer.announcements if k not in transfer.confirmed]))
            logger.warning(f"H5600: {line}")
            transfer.stalled = True
            transfer.finished.set()
            break

    @staticmethod
    def stall_line(quiet_s: float, limit_s: float, confirmed: int, not_confirmed: int) -> str:
        return (
            f"LifeLog stall: no frame from the watch for {quiet_s:.1f} s (limit {int(limit_s)} s); "
            f"{confirmed} blocks confirmed, {not_confirmed} announced not confirmed"
        )

    # ---- the setup --------------------------------------------------------------------------------------------------

    @classmethod
    async def _run_setup(cls, connection: Any, transfer: _Transfer) -> int | None:
        step_goal: int | None = None
        commands = cls.QUICK_SETUP_COMMANDS if ConnectionSetup.watch_setup_done else cls.SETUP_COMMANDS
        logger.info(f"H5600: LifeLog setup: {len(commands)} reads" + (" (the watch's setup is done)" if ConnectionSetup.watch_setup_done else ""))
        for command in commands:
            if transfer.lost:
                break
            logger.debug(f"H5600: setup 0x{command:x} -> watch")
            cls._setup_waiting = True
            try:
                await cls._write(connection, transfer, HANDLE_READ_REQUEST, bytes([command]))
                reply = await cls._await_setup_reply(transfer, command)
            finally:
                cls._setup_waiting = False
            if reply is None:
                logger.warning(f"H5600: setup 0x{command:x}: no reply within {int(cls.SETUP_REPLY_TIMEOUT_S * 1000)} ms")
                continue
            logger.debug(f"H5600: setup 0x{command:x} <- {_hex(reply)}")
            if command == STEP_GOAL_COMMAND and len(reply) >= 3:
                step_goal = reply[1] | (reply[2] << 8)
            if command in H5600LifeLogSync.ECHO_REPLY_COMMANDS:
                await cls._write(connection, transfer, HANDLE_ALL_FEATURES, write_back_value(command, reply))
        return step_goal

    @classmethod
    async def _await_setup_reply(cls, transfer: _Transfer, command: int) -> bytes | None:
        deadline = time.monotonic() + cls.SETUP_REPLY_TIMEOUT_S
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                candidate = await asyncio.wait_for(transfer.setup_replies.get(), remaining)
            except asyncio.TimeoutError:
                return None
            if candidate is None:  # the link was lost or the attempt ended: no reply will come
                return None
            if candidate[:1] == bytes([command]):
                return candidate

    # ---- writing ----------------------------------------------------------------------------------------------------

    @classmethod
    async def _write_outbox(cls, connection: Any, transfer: _Transfer) -> None:
        """Sends the writes the sequencer decided, in order, and then signals completion."""
        while True:
            item = await transfer.outbox.get()
            if item is None:
                return
            writes, done = item
            for write in writes:
                await cls._send(connection, transfer, write)
            if done:
                transfer.finished.set()

    @classmethod
    async def _send(cls, connection: Any, transfer: _Transfer, write: H5600Write) -> None:
        if write.delay_ms > 0:
            logger.debug(f"H5600: waiting {write.delay_ms} ms (watch busy)")
            await asyncio.sleep(write.delay_ms / 1000)
        logger.info(f"H5600: {write.channel.name} -> {_hex(write.data)}")
        handle = {
            H5600Channel.CONVOY: HANDLE_CONVOY,
            H5600Channel.DRSP: HANDLE_DATA_REQUEST,
            H5600Channel.STATUS: HANDLE_ALL_FEATURES,
        }[write.channel]
        await cls._write(connection, transfer, handle, write.data)

    @classmethod
    async def _write(cls, connection: Any, transfer: _Transfer, handle: int, data: bytes) -> None:
        if transfer.lost:
            return
        try:
            async with transfer.write_lock:
                await connection.write(handle, data)
        except Exception as error:
            # A write that fails means the link is gone: the attempt ends as lost instead of waiting for answers.
            logger.warning(f"H5600: write of {_hex(data)} failed: {error}")
            transfer.lost = True
            transfer.setup_replies.put_nowait(None)
            transfer.finished.set()
