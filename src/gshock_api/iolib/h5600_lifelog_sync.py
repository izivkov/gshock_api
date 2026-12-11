from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto


class H5600Channel(Enum):
    DRSP = 0x100
    CONVOY = 0x101
    STATUS = 0x102


@dataclass
class H5600Write:
    channel: H5600Channel
    data: bytes
    delay_ms: float = 0.0


class H5600LifeLogSync:
    """Pure core of the DW-H5600 LifeLog transfer: given a message, decide which writes follow.

    No I/O, so the sequence can be unit-tested against recorded traffic.
    """

    class Phase(Enum):
        IDLE = auto()
        POLLING = auto()
        SETUP = auto()
        SETUP_WAIT = auto()
        TRANSFER = auto()
        DONE = auto()

    SETUP_COMMANDS: list[int] = [0x23, 0x10, 0x11, 0x3B, 0x3A, 0x26, 0x28, 0x20, 0x2F, 0x43, 0x13, 0x45]
    ECHO_REPLY_COMMANDS: set[int] = {0x11, 0x3B, 0x3A, 0x2F, 0x13, 0x45}

    BUSY_RETRY_MS: float = 3500.0
    BULK_PREFIX: int = 0x05
    READY: bytes = b"\x00\x00\x00"
    SETUP_FIRST: bytes = b"\x04" + b"\x00" * 9
    SETUP_SECOND: bytes = bytes([0x04, 0x01, 0x18, 0x00, 0x18, 0x00, 0x00, 0x00, 0xDC, 0x05])
    SETUP_THIRD: bytes = b"\x06" + b"\x00" * 13
    ACK_FRAGMENT: bytes = b"\x07" + b"\x00" * 14
    START: bytes = b"\x00\x2e\xff\xff\xff\xff\xff"

    def __init__(self) -> None:
        self.phase = H5600LifeLogSync.Phase.IDLE
        self.sent_second_setup_write = False
        self.six_echo_count = 0

    @property
    def is_finished(self) -> bool:
        return self.phase == H5600LifeLogSync.Phase.DONE

    @property
    def is_polling(self) -> bool:
        return self.phase == H5600LifeLogSync.Phase.POLLING

    def start(self) -> list[H5600Write]:
        self.phase = H5600LifeLogSync.Phase.POLLING
        return [self._poll()]

    def on_message(self, channel: H5600Channel, data: bytes) -> list[H5600Write]:
        if channel == H5600Channel.CONVOY:
            return self._on_convoy(data)
        elif channel == H5600Channel.DRSP:
            return self._on_drsp(data)
        return []

    def _on_convoy(self, data: bytes) -> list[H5600Write]:
        if self.phase == H5600LifeLogSync.Phase.POLLING:
            if data == self.READY:
                self.phase = H5600LifeLogSync.Phase.SETUP
                return [H5600Write(H5600Channel.CONVOY, self.SETUP_FIRST)]
            else:
                return [self._poll(delay_ms=self.BUSY_RETRY_MS)]
        elif self.phase == H5600LifeLogSync.Phase.SETUP:
            if data[:2] == b"\x04\x00":
                if not self.sent_second_setup_write:
                    self.sent_second_setup_write = True
                    return [H5600Write(H5600Channel.CONVOY, self.SETUP_SECOND)]
                else:
                    self.phase = H5600LifeLogSync.Phase.SETUP_WAIT
                    return [H5600Write(H5600Channel.CONVOY, self.SETUP_THIRD)]
            return []
        elif self.phase == H5600LifeLogSync.Phase.SETUP_WAIT:
            if len(data) == 9 and data[0] == 0x06:
                self.six_echo_count += 1
                if self.six_echo_count == 1:
                    return [H5600Write(H5600Channel.CONVOY, bytes(data))]
                else:
                    self.phase = H5600LifeLogSync.Phase.TRANSFER
                    return [H5600Write(H5600Channel.DRSP, self.START)]
            return []
        elif self.phase == H5600LifeLogSync.Phase.TRANSFER:
            if data and data[0] == self.BULK_PREFIX:
                return [H5600Write(H5600Channel.CONVOY, self.ACK_FRAGMENT)]
            return []
        return []

    def _on_drsp(self, data: bytes) -> list[H5600Write]:
        if self.phase != H5600LifeLogSync.Phase.TRANSFER:
            return []
        if data[:2] == b"\x00\x2e" or data[:2] == b"\x07\x2e":
            return [H5600Write(H5600Channel.DRSP, bytes(data))]
        elif data[:2] == b"\x04\x2e":
            self.phase = H5600LifeLogSync.Phase.DONE
            return [H5600Write(H5600Channel.DRSP, bytes(data))]
        return []

    def _poll(self, delay_ms: float = 0.0) -> H5600Write:
        return H5600Write(H5600Channel.CONVOY, bytes(self.READY), delay_ms=delay_ms)

    @classmethod
    def channel_of(cls, data: bytes) -> H5600Channel:
        if data[:2] in (b"\x00\x2e", b"\x07\x2e", b"\x04\x2e"):
            return H5600Channel.DRSP
        if data and data[0] == cls.BULK_PREFIX:
            return H5600Channel.CONVOY
        if data == cls.READY or data[:2] in (b"\x00\x01", b"\x04\x00"):
            return H5600Channel.CONVOY
        if len(data) == 9 and data[0] == 0x06:
            return H5600Channel.CONVOY
        return H5600Channel.STATUS
