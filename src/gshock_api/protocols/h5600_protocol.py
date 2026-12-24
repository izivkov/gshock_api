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
from gshock_api.iolib.h5600_connection_setup import ConnectionSetup
from gshock_api.iolib.h5600_health_io import H5600HealthIO
from gshock_api.iolib.h5600_lifelog_sync import H5600Channel, H5600LifeLogSync
from gshock_api.logger import logger
from gshock_api.model.step_counter_data import StepCounterData
from gshock_api.protocols.standard_protocol import StandardProtocol

if TYPE_CHECKING:
    from gshock_api.connection import Connection


def _with_setup(standard: Callable[[bytes], None] | None, setup: Callable[[bytes], None]) -> Callable[[bytes], None]:
    """The standard handler of a code, then the connection setup's. The setup reads several codes on its own, and the standard
    handlers raise for a reply nobody asked for (their ``result`` is not set): that is not an error here."""

    def handler(data: bytes) -> None:
        if standard is not None:
            try:
                standard(data)
            except Exception as error:
                logger.debug(f"H5600: reply 0x{data[0]:02x} not awaited by its IO class ({type(error).__name__}: {error})")
        setup(bytes(data))

    return handler


class H5600Protocol(StandardProtocol):
    UNSOLICITED_ALWAYS: frozenset[int] = frozenset({0x49, 0x47, 0x39, 0x3D})

    @property
    def data_received_handlers(self) -> dict[int, Callable[[bytes], None]]:
        handlers = dict(super().data_received_handlers)
        for code, setup in (
            (0x10, ConnectionSetup.on_kind),
            (0x11, ConnectionSetup.on_ble),
            (0x23, ConnectionSetup.on_23),
            (0x28, ConnectionSetup.on_28),
            (0x3A, ConnectionSetup.on_3a),
            (0x3B, ConnectionSetup.on_3b),
            (0x39, ConnectionSetup.on_39),
        ):
            handlers[code] = _with_setup(handlers.get(code), setup)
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

# The connection setup waits for a running transfer, and a transfer waits for the setup.
ConnectionSetup.busy = H5600HealthIO.is_active  # type: ignore[assignment]
