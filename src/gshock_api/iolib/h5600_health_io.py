from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from gshock_api.iolib.h5600_health_decoder import H5600HealthDecoder
from gshock_api.iolib.h5600_lifelog_sync import H5600Channel, H5600LifeLogSync
from gshock_api.model.step_counter_data import StepCounterData

if TYPE_CHECKING:
    from gshock_api.connection import Connection


class H5600HealthIO:
    """Imperative shell for DW-H5600 LifeLog transfer over BLE."""

    SETUP_REPLY_TIMEOUT_S: float = 1.2
    POLL_RETRY_S: float = 3.5
    OVERALL_TIMEOUT_S: float = 180.0

    UUID_DRSP: str = "26eb0023-b012-49a8-b1f8-394fb2032b0f"
    UUID_CONVOY: str = "26eb0024-b012-49a8-b1f8-394fb2032b0f"
    UUID_STATUS: str = "26eb002d-b012-49a8-b1f8-394fb2032b0f"
    UUID_FEATURE_REQUEST: str = "26eb002c-b012-49a8-b1f8-394fb2032b0f"

    @classmethod
    async def request(cls, connection: Connection, peek: bool = True) -> StepCounterData:
        if not connection.client or not connection.client.is_connected:
            return StepCounterData.unavailable()

        inbox: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue()

        def notification_handler(char, data):
            inbox.put_nowait((char.uuid, bytes(data)))

        for uuid in (cls.UUID_DRSP, cls.UUID_CONVOY, cls.UUID_STATUS):
            if uuid in connection.characteristics_map:
                try:
                    await connection.client.start_notify(uuid, notification_handler)
                except Exception:
                    pass

        # Execute setup commands
        setup_char = connection.client.services.get_characteristic(cls.UUID_FEATURE_REQUEST)

        step_goal = None
        watch_condition = None

        if setup_char:
            for cmd in H5600LifeLogSync.SETUP_COMMANDS:
                try:
                    await connection.client.write_gatt_char(setup_char.uuid, bytes([cmd]), response=False)
                except Exception:
                    continue

                reply = await cls._wait_reply(inbox, cmd, cls.SETUP_REPLY_TIMEOUT_S)
                if reply:
                    if cmd == 0x43 and len(reply) >= 3:
                        step_goal = (reply[1] & 0xFF) | ((reply[2] & 0xFF) << 8)
                    if cmd == 0x28:
                        watch_condition = reply
                    if cmd in H5600LifeLogSync.ECHO_REPLY_COMMANDS:
                        try:
                            await connection.client.write_gatt_char(cls.UUID_STATUS, reply, response=True)
                        except Exception:
                            pass

        # Write START to DRSP
        try:
            await connection.client.write_gatt_char(cls.UUID_DRSP, H5600LifeLogSync.START, response=True)
        except Exception:
            pass

        sync = H5600LifeLogSync()
        notifications: list[bytes] = []
        announcements: dict[int, int] = {}

        for w in sync.start():
            await cls._write(connection, w)

        deadline = asyncio.get_event_loop().time() + cls.OVERALL_TIMEOUT_S
        while not sync.is_finished:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                break
            try:
                uuid, data = await asyncio.wait_for(inbox.get(), timeout=min(remaining, cls.POLL_RETRY_S + 5))
            except TimeoutError:
                if sync.is_polling:
                    for w in sync.on_message(H5600Channel.CONVOY, b"\x00\x01\x04"):
                        await cls._write(connection, w)
                continue

            channel = H5600LifeLogSync.channel_of(data)
            if channel == H5600Channel.CONVOY:
                notifications.append(data)
                if data[:2] == b"\x00\x01":
                    await asyncio.sleep(cls.POLL_RETRY_S)
            elif channel == H5600Channel.DRSP:
                if data[:2] == b"\x00\2e" and len(data) >= 6 and data[2] != 0xFF:
                    idx = data[2]
                    length = (data[3] & 0xFF) | ((data[4] & 0xFF) << 8) | ((data[5] & 0xFF) << 16)
                    announcements[idx] = length

            for w in sync.on_message(channel, data):
                await cls._write(connection, w)

        decoded = H5600HealthDecoder.decode(
            notifications=notifications,
            announced_lengths=announcements,
            step_goal=step_goal,
            watch_condition=watch_condition,
        )
        return decoded if decoded is not None else StepCounterData.unavailable()

    @classmethod
    async def _write(cls, connection: Connection, write_item) -> None:
        if write_item.delay_ms > 0:
            await asyncio.sleep(write_item.delay_ms / 1000.0)
        uuid = cls.UUID_DRSP if write_item.channel == H5600Channel.DRSP else cls.UUID_CONVOY
        response = write_item.channel == H5600Channel.DRSP
        if connection.client and connection.client.is_connected:
            try:
                await connection.client.write_gatt_char(uuid, write_item.data, response=response)
            except Exception:
                pass

    @classmethod
    async def _wait_reply(cls, inbox: asyncio.Queue[tuple[str, bytes]], cmd: int, timeout: float) -> bytes | None:
        deadline = asyncio.get_event_loop().time() + timeout
        held = []
        found = None
        while asyncio.get_event_loop().time() < deadline and found is None:
            try:
                uuid, data = await asyncio.wait_for(inbox.get(), timeout=max(0.1, deadline - asyncio.get_event_loop().time()))
            except TimeoutError:
                break
            if uuid.lower() == cls.UUID_STATUS and data and data[0] == cmd:
                found = data
            else:
                held.append((uuid, data))
        for item in held:
            inbox.put_nowait(item)
        return found
