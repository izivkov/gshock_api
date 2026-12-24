"""The connection setup of the DW-H5600, as the official app does it. Port of GShockAPI's ``ConnectionSetup`` (Kotlin).

The watch answers the library's read of ``0x10`` with its connection *kind*; from that answer the setup runs as a chain of
reads, each answer written back, and ends with the time step. When the watch is satisfied it notifies ``47 01``; only then
does it accept a LifeLog or workout transfer without the 12 setup reads that the transfer would otherwise have to replay.

Kinds (byte 8 of the ``0x10`` answer): 4 is a connection made by a long press on the watch (the first pairing), 9 and 10 are
the watch's "always connected" reconnects, 13 and 14 are connections the watch makes by itself ("self connect").
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from enum import Enum, auto
from typing import Any

from gshock_api.iolib.h5600_connection import ConnectionKeepAlive, H5600Link, write_back_value
from gshock_api.logger import logger

CODE_KIND = 0x10
CODE_BLE = 0x11
CODE_3A = 0x3A
CODE_3B = 0x3B
CODE_NAME = 0x23
CODE_CONDITION = 0x28
CODE_TIME_MANAGER = 0x39
CODE_DEVICE_INFO = 0x26


class _Step(Enum):
    IDLE = auto()
    WAIT_KIND = auto()
    WAIT_11 = auto()
    WAIT_3B = auto()
    WAIT_3A = auto()
    WAIT_23 = auto()
    WAIT_39 = auto()
    DONE = auto()


class SetupWait(Enum):
    DONE = auto()
    LINK_GONE = auto()
    TIMED_OUT = auto()


def _log(message: str) -> None:
    logger.info(f"H5600 setup: {message}")


class ConnectionSetup:
    LEAP_SECONDS = bytes([0x25, 0x18, 0x18, 0x17, 0x20, 0x01, 0x01])
    ALWAYS_CONNECT_KINDS = frozenset({9, 10})
    SELF_CONNECT_KINDS = frozenset({13, 14})
    WATCHED_CODES = frozenset({CODE_KIND, CODE_BLE, CODE_3A, CODE_3B, CODE_NAME, CODE_CONDITION, CODE_TIME_MANAGER})
    SETUP_WAIT_S = 20.0

    #: Called once with the ``0x28`` condition when the setup is done (the workout download of the Kotlin library).
    after_setup: Callable[[list[int]], None] = staticmethod(lambda condition: None)  # type: ignore[assignment]
    #: True while a transfer runs: a setup that would collide with it starts after it.
    busy: Callable[[], bool] = staticmethod(lambda: False)  # type: ignore[assignment]
    #: Writes the time (and DST) and then calls ``then``. Replaceable.
    time_writer: Callable[[Callable[[], None]], None]

    watch_setup_wait_s: float = SETUP_WAIT_S
    watch_setup_done = False
    last_kind: int | None = None

    _step = _Step.IDLE
    _self_connect = False
    _reconnect_kind = False
    _workouts_offered = False
    _condition: list[int] = []
    _deferred_kind: bytes | None = None
    _link_losses = 0

    # ---- state ------------------------------------------------------------------------------------------------------

    @classmethod
    def step_name(cls) -> str:
        return cls._step.name

    @classmethod
    def is_running(cls) -> bool:
        return cls._step in (_Step.WAIT_11, _Step.WAIT_3B, _Step.WAIT_3A, _Step.WAIT_23, _Step.WAIT_39)

    @classmethod
    def is_automatic_connect(cls) -> bool:
        return cls.last_kind in cls.SELF_CONNECT_KINDS

    @classmethod
    def reset(cls) -> None:
        """A new link: the watch's setup starts again, from its kind answer."""
        cls.watch_setup_done = False
        cls.last_kind = None
        cls._deferred_kind = None
        cls._step = _Step.WAIT_KIND
        cls._reconnect_kind = False
        cls._workouts_offered = False
        cls._self_connect = False
        cls._condition = []

    @classmethod
    def on_link_lost(cls) -> None:
        cls._link_losses += 1
        cls.reset()

    @classmethod
    def on_watch_setup_done(cls) -> None:
        cls.watch_setup_done = True

    @classmethod
    def on_transfer_ended(cls) -> None:
        """A transfer ended: a setup that was deferred because of it starts now."""
        data = cls._deferred_kind
        if data is None or cls.busy():
            return
        cls._deferred_kind = None
        _log("transfer ended: deferred setup starts")
        cls.on_kind(data)

    @classmethod
    def ensure_started(cls) -> None:
        """The setup starts from the answer to the read of ``0x10``. A program that never reads it (the library does not read
        it on its own) would wait for a setup that cannot start: ask for it here."""
        if cls._step == _Step.WAIT_KIND and cls.last_kind is None:
            _log("no connection kind yet: 0x10 requested")
            H5600Link.request(CODE_KIND)

    # ---- waiting ----------------------------------------------------------------------------------------------------

    @classmethod
    async def await_idle(cls, timeout_s: float | None = None, poll_s: float = 0.1) -> bool:
        """Waits while the setup runs, so that a transfer does not collide with it. True when it is not running."""
        timeout_s = cls.SETUP_WAIT_S if timeout_s is None else timeout_s
        if not cls.is_running():
            return True
        _log(f"waiting for the connection setup ({cls._step.name}) before starting")
        deadline = time.monotonic() + timeout_s
        while cls.is_running():
            if time.monotonic() > deadline:
                _log(f"connection setup still at {cls._step.name} after {int(timeout_s)} s, going on")
                return False
            await asyncio.sleep(poll_s)
        return True

    @classmethod
    async def await_watch_setup_result(cls, timeout_s: float | None = None) -> SetupWait:
        """Waits for the watch's own ``47 01``: DONE, LINK_GONE when the link drops meanwhile, TIMED_OUT."""
        timeout_s = cls.watch_setup_wait_s if timeout_s is None else timeout_s
        losses = cls._link_losses
        await cls.await_idle()
        deadline = time.monotonic() + timeout_s
        while True:
            if cls._link_losses != losses:
                return SetupWait.LINK_GONE
            if cls.watch_setup_done:
                return SetupWait.DONE
            if time.monotonic() > deadline:
                return SetupWait.TIMED_OUT
            await asyncio.sleep(0.1)

    # ---- the steps --------------------------------------------------------------------------------------------------

    @classmethod
    def on_kind(cls, data: bytes) -> None:
        if len(data) > 8:
            cls.last_kind = data[8]
        if cls._step != _Step.WAIT_KIND:
            _log(f"Connection kind answer: setup skipped, already {cls._step.name}")
            return
        if cls.busy():
            cls._deferred_kind = bytes(data)
            _log("Connection kind answer: setup deferred, a transfer is active")
            return
        if len(data) <= 8:
            return
        kind = data[8]
        cls._reconnect_kind = kind in cls.ALWAYS_CONNECT_KINDS
        cls._self_connect = kind in cls.SELF_CONNECT_KINDS
        _log(f"Connection kind {kind}: setup starts")
        if cls._self_connect:
            _log(f"kind {kind}: 0x11, 0x3A and 0x3B are not written")
            cls._next_name()
            return
        cls._step = _Step.WAIT_11
        H5600Link.request(CODE_BLE)

    @classmethod
    def on_ble(cls, data: bytes) -> None:
        if cls._step != _Step.WAIT_11 or len(data) < 6 or data[0] != CODE_BLE:
            return
        H5600Link.write_all_features(write_back_value(CODE_BLE, bytes(data)))
        _log("0x11 written with bit 2 of byte 4 cleared")
        if cls._reconnect_kind:
            cls._step = _Step.WAIT_3B
            H5600Link.request(CODE_3B)
        else:
            cls._next_name()

    @classmethod
    def _next_name(cls) -> None:
        cls._step = _Step.WAIT_23
        H5600Link.request(CODE_NAME)

    @classmethod
    def on_23(cls, data: bytes) -> None:
        if cls._step != _Step.WAIT_23 or data[:1] != bytes([CODE_NAME]):
            return
        H5600Link.write_all_features(bytes(data))
        _log("0x23 name written back")
        if cls._self_connect:
            cls._step = _Step.WAIT_39
            for code in (0x26, CODE_CONDITION, 0x20, CODE_CONDITION, CODE_TIME_MANAGER):
                H5600Link.request(code)
            _log("read 0x26, 0x28, 0x20, 0x28, 0x39; waiting for the 0x39 value")
            return
        cls._step = _Step.DONE
        if cls._reconnect_kind:
            H5600Link.request(CODE_DEVICE_INFO)
            _log("0x26 requested")
        H5600Link.request(CODE_CONDITION)
        _log("0x28 watch condition requested")
        cls._time_step()
        _log("time and DST write started")

    @classmethod
    def _time_step(cls) -> None:
        H5600Link.write_all_features(bytes(cls.LEAP_SECONDS))
        _log("0x25 leap seconds written: " + " ".join(f"{b:02X}" for b in cls.LEAP_SECONDS))

        def after_time() -> None:
            H5600Link.request(CODE_CONDITION)
            _log("0x28 watch condition requested after the time write")

        cls.time_writer(after_time)

    @classmethod
    def on_3b(cls, data: bytes) -> None:
        if cls._step != _Step.WAIT_3B or data[:1] != bytes([CODE_3B]):
            return
        H5600Link.write_all_features(bytes(data))
        _log("0x3B written back unchanged")
        cls._step = _Step.WAIT_3A
        H5600Link.request(CODE_3A)

    @classmethod
    def on_3a(cls, data: bytes) -> None:
        if cls._step != _Step.WAIT_3A or len(data) < 10 or data[0] != CODE_3A:
            return
        H5600Link.write_all_features(write_back_value(CODE_3A, bytes(data)))
        _log("0x3A written with bytes 7 and 8 set to DC 05")
        cls._next_name()

    @classmethod
    def on_28(cls, data: bytes) -> None:
        if cls._step == _Step.DONE and not cls._workouts_offered and data[:1] == bytes([CODE_CONDITION]):
            cls._workouts_offered = True
            cls._run_after_setup(list(data))
        if not cls._self_connect:
            return
        cls._condition = list(data)
        _log("0x28 received: " + " ".join(f"{b:02X}" for b in cls._condition[:12]))

    @classmethod
    def _run_after_setup(cls, condition: list[int]) -> None:
        try:
            cls.after_setup(condition)
        except Exception as error:
            logger.warning(f"H5600 setup: the step after the setup failed: {error}")

    @classmethod
    def _time_change_allowed(cls) -> bool:
        if len(cls._condition) <= 8:
            _log("0x28 unknown: time change taken as allowed")
            return True
        return cls._condition[8] & 0x04 == 0

    @classmethod
    def on_39(cls, data: bytes) -> None:
        if not cls._self_connect or cls.busy() or len(data) < 2:
            return
        value = data[1]
        _log(f"39 {value:02X} received")
        if value == 0:
            cls._answer(3 if cls._time_change_allowed() else 5)
        elif value == 2:
            cls._time_step()
            _log("time update: time and DST write started")
            cls._step = _Step.DONE
        elif value == 4:
            cls._answer(4)  # time zone, DST and home city are taken as equal: nothing to do
        elif value == 5:
            _log("39 05: the watch aborted (ignored)")
        else:
            _log(f"39 {value:02X}: not handled")

    @classmethod
    def _answer(cls, value: int) -> None:
        H5600Link.write_all_features(bytes([CODE_TIME_MANAGER, value]))
        _log(f"39 {value:02X} written")
        if value != 3:
            cls._step = _Step.DONE
            if not cls._workouts_offered and cls._condition:
                cls._workouts_offered = True
                cls._run_after_setup(list(cls._condition))


def _default_time_writer(then: Callable[[], None]) -> None:
    """Writes the time through the library's own time setter, then calls ``then`` (also when the write failed)."""

    async def run() -> None:
        try:
            from gshock_api.protocols.h5600_protocol import H5600_PROTOCOL

            connection: Any = H5600Link.connection
            if connection is None:
                raise RuntimeError("no connection")
            await H5600_PROTOCOL.set_time(connection, None, 0)
        except Exception as error:
            _log(f"time write failed: {error}")
        finally:
            try:
                then()
            except Exception as error:
                _log(f"the step after the time write failed: {error}")

    H5600Link.spawn(run())


ConnectionSetup.time_writer = staticmethod(_default_time_writer)  # type: ignore[assignment]
ConnectionKeepAlive.on_setup_done = ConnectionSetup.on_watch_setup_done  # type: ignore[method-assign]
