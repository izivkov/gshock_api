"""The connection upkeep the DW-H5600 expects.

Port of GShockAPI's ``ConnectionKeepAlive`` and ``ConnectionSetup.writeBackValue`` (Kotlin).

The watch checks the link: it notifies ``49 00`` and expects ``49 01`` back at once, or it may drop the connection. It notifies
``47 01`` when its setup is done and ``47 02`` to ask for the Link Loss alert level 1. These arrive at any time, also in the
middle of a LifeLog transfer, so the H5600 protocol always routes them here (see ``H5600Protocol.extract_key``).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Coroutine
from typing import Any

from gshock_api.logger import logger

CODE_BLE = 0x11
CODE_3A = 0x3A

HANDLE_READ_REQUEST = 0x0C
HANDLE_ALL_FEATURES = 0x0E


def link_loss_frame(level: int) -> bytes:
    return bytes([0x00, level])


def write_back_value(code: int, reply: bytes) -> bytes:
    """The value written back after reading ``code``: 0x11 with bit 2 of value index 4 cleared, 0x3A with value index 7 and 8
    set to ``DC 05``, every other value as read. Used by the LifeLog setup (and by the connection setup), so both write the
    same bytes."""
    b = bytearray(reply)
    if code == CODE_BLE and len(b) >= 6:
        b[5] &= ~0x04 & 0xFF
    if code == CODE_3A and len(b) >= 10:
        b[8] = 0xDC
        b[9] = 0x05
    return bytes(b)


class H5600Link:
    """The live connection, for the writes that answer a notification. Attached when the connection is made."""

    connection: Any = None
    _tasks: set[asyncio.Task] = set()

    @classmethod
    def attach(cls, connection: Any) -> None:
        cls.connection = connection

    @classmethod
    def detach(cls) -> None:
        cls.connection = None

    @classmethod
    def _schedule(cls, handle: int, data: bytes) -> None:
        connection = cls.connection
        if connection is None:
            logger.warning(f"H5600 write of {data.hex()} dropped: no connection")
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.warning(f"H5600 write of {data.hex()} dropped: no running event loop")
            return
        task = loop.create_task(cls._write(connection, handle, data))
        cls._tasks.add(task)
        task.add_done_callback(cls._tasks.discard)

    @staticmethod
    async def _write(connection: Any, handle: int, data: bytes) -> None:
        try:
            await connection.write(handle, data)
        except Exception as error:  # a write that fails must not break the notification path
            logger.warning(f"H5600 write of {data.hex()} failed: {error}")

    @classmethod
    def spawn(cls, coroutine: Coroutine[Any, Any, None]) -> None:
        """Runs ``coroutine`` in the background (kept referenced until it ends)."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coroutine.close()
            logger.warning("H5600: a background step was dropped: no running event loop")
            return
        task = loop.create_task(coroutine)
        cls._tasks.add(task)
        task.add_done_callback(cls._tasks.discard)

    @classmethod
    def write_all_features(cls, data: bytes) -> None:
        """A write with response to the all-features characteristic (used for ``49 01``, ``0x11``, ``0x3A``)."""
        cls._schedule(HANDLE_ALL_FEATURES, bytes(data))

    @classmethod
    def request(cls, code: int) -> None:
        """A read request for ``code``; the reply arrives as a notification."""
        cls._schedule(HANDLE_READ_REQUEST, bytes([code]))

    @classmethod
    def write_link_loss(cls, level: int) -> None:
        cls._schedule(HANDLE_ALL_FEATURES, link_loss_frame(level))


class ConnectionKeepAlive:
    CHECK = 0x49
    SETUP = 0x47

    #: True once the watch said (47 01) that its own setup is done on this link.
    watch_setup_done: bool = False
    #: Called when ``47 01`` arrives.
    on_setup_done: Callable[[], None] = staticmethod(lambda: None)  # type: ignore[assignment]
    #: When the last keep-alive message arrived, as ``time.monotonic()``; None before the first.
    last_seen: float | None = None

    @classmethod
    def reset(cls) -> None:
        """A new link: the watch's setup starts again."""
        cls.watch_setup_done = False
        cls.last_seen = None

    @classmethod
    def on_check(cls, data: bytes) -> None:
        cls.last_seen = time.monotonic()
        value = data[1] if len(data) > 1 else None
        if value == 0:
            H5600Link.write_all_features(bytes([0x49, 0x01]))
            logger.info("H5600: 49 00 received, 49 01 written")
        else:
            logger.info(f"H5600: 49 {'?' if value is None else f'{value:02X}'} received (not answered)")

    @classmethod
    def on_setup(cls, data: bytes) -> None:
        cls.last_seen = time.monotonic()
        value = data[1] if len(data) > 1 else None
        if value == 1:
            cls.watch_setup_done = True
            logger.info("H5600: 47 01 received: the watch's setup is done")
            try:
                cls.on_setup_done()
            except Exception as error:
                logger.warning(f"H5600: the setup-done hook failed: {error}")
        elif value == 2:
            H5600Link.write_link_loss(1)
            logger.info("H5600: 47 02 received, Link Loss alert level 1 written")
        else:
            logger.info(f"H5600: 47 {'?' if value is None else f'{value:02X}'} received (ignored)")
