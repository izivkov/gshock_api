from __future__ import annotations

from typing import TYPE_CHECKING, Any

from gshock_api.model.step_counter_data import StepCounterData
from gshock_api.protocols.standard_protocol import StandardProtocol

if TYPE_CHECKING:
    from gshock_api.connection import Connection


class H5600Protocol(StandardProtocol):
    """Protocol for the DW-H5600 (module 3516 family).

    Steps and LifeLog data come from the DW-H5600 LifeLog transfer protocol.
    All other features delegate through StandardProtocol.
    """

    UNSOLICITED_ALWAYS: set[int] = {0x49, 0x47, 0x39, 0x3D}

    async def get_step_count(self, connection: Connection, peek: bool = False) -> StepCounterData:
        from gshock_api.iolib.h5600_health_io import H5600HealthIO

        return await H5600HealthIO.request(connection, peek=peek)


H5600_PROTOCOL = H5600Protocol()
