"""Protocol for the DW-H5600 (module 3516 family).

Port of GShockAPI's ``H5600Protocol`` (Kotlin).

Steps and LifeLog data come from the DW-H5600 LifeLog transfer; all other features delegate through ``StandardProtocol``.

Routing: every notification reaches ``MessageDispatcher.on_received``, which asks ``extract_key`` for its key.
  - the watch's own ``49`` (connection check), ``47`` (setup), ``39`` and ``3D`` always keep their first byte as key, also in the
    middle of a transfer;
  - while a LifeLog transfer is active everything else is routed to it by channel (DRSP, CONVOY, STATUS), because its bulk
    fragments carry no command byte;
  - otherwise the first byte is the key, as for every other watch.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from gshock_api.iolib.h5600_connection import ConnectionKeepAlive
from gshock_api.iolib.h5600_health_io import H5600HealthIO
from gshock_api.iolib.h5600_lifelog_sync import H5600Channel, H5600LifeLogSync
from gshock_api.model.step_counter_data import StepCounterData
from gshock_api.protocols.standard_protocol import StandardProtocol

if TYPE_CHECKING:
    from gshock_api.connection import Connection


class H5600Protocol(StandardProtocol):
    UNSOLICITED_ALWAYS: frozenset[int] = frozenset({0x49, 0x47, 0x39, 0x3D})

    @property
    def data_received_handlers(self) -> dict[int, Callable[[bytes], None]]:
        handlers = dict(super().data_received_handlers)
        handlers[ConnectionKeepAlive.CHECK] = ConnectionKeepAlive.on_check
        handlers[ConnectionKeepAlive.SETUP] = ConnectionKeepAlive.on_setup
        handlers[H5600Channel.DRSP.key] = H5600HealthIO.on_drsp
        handlers[H5600Channel.CONVOY.key] = H5600HealthIO.on_convoy
        handlers[H5600Channel.STATUS.key] = H5600HealthIO.on_status
        return handlers

    def extract_key(self, data: bytes) -> int | None:
        if not data:
            return None
        first = data[0]
        if first in self.UNSOLICITED_ALWAYS:
            return first
        if H5600HealthIO.is_active():
            return H5600LifeLogSync.channel_of(bytes(data)).key
        return super().extract_key(data)

    async def get_step_count(self, connection: "Connection", peek: bool = False) -> StepCounterData:
        return await H5600HealthIO.request(connection, peek=peek)


H5600_PROTOCOL = H5600Protocol()
