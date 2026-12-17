"""The DW-H5600 LifeLog sync sequencer: pure state machine, no BLE and no timing.

Port of GShockAPI's ``H5600LifeLogSync`` (Kotlin). It takes the messages the watch sends and says what to write back; the transfer
(``H5600HealthIO``) does the sending, the waiting and the timeouts.

Channels (the watch does not label them; they are told apart by the characteristic or, failing that, by the bytes):
  CONVOY  the bulk channel: the readiness poll, the setup frames and the bulk data fragments (prefix 05)
  DRSP    the data-request channel: the section announcements (00 2E ...) and their echoes
  STATUS  the ordinary replies to the setup reads
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class H5600Channel(Enum):
    DRSP = 0x100
    CONVOY = 0x101
    STATUS = 0x102

    @property
    def key(self) -> int:
        return self.value


@dataclass(frozen=True)
class H5600Write:
    channel: H5600Channel
    data: bytes
    delay_ms: int = 0


class _Phase(Enum):
    IDLE = 0
    POLLING = 1
    REFUSED = 2
    SETUP = 3
    SETUP_WAIT = 4
    TRANSFER = 5
    DONE = 6


def _bytes(*values: int) -> bytes:
    return bytes(values)


def _starts(data: bytes, *prefix: int) -> bool:
    return len(data) >= len(prefix) and all(data[i] == prefix[i] for i in range(len(prefix)))


class H5600LifeLogSync:
    SETUP_COMMANDS: tuple[int, ...] = (0x23, 0x10, 0x11, 0x3B, 0x3A, 0x26, 0x28, 0x20, 0x2F, 0x43, 0x13, 0x45)
    ECHO_REPLY_COMMANDS: frozenset[int] = frozenset({0x11, 0x3B, 0x3A, 0x2F, 0x13, 0x45})
    BUSY_RETRY_MS = 1_000

    REASON_BATTERY_LOW = 1
    REASON_TOO_COLD = 2
    REASON_BUSY = 4

    NINE_BYTES = 9
    BULK_PREFIX = 0x05
    READY = _bytes(0x00, 0x00, 0x00)
    SETUP_FIRST = _bytes(0x04) + bytes(9)
    SETUP_SECOND = _bytes(0x04, 0x01, 0x18, 0x00, 0x18, 0x00, 0x00, 0x00, 0xDC, 0x05)
    SETUP_THIRD = _bytes(0x06) + bytes(13)
    ACK_FRAGMENT = _bytes(0x07) + bytes(14)
    START = _bytes(0x00, 0x2E, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF)

    def __init__(self) -> None:
        self._phase = _Phase.IDLE
        self._sent_second_setup_write = False
        self._six_echo_count = 0
        self.refused_reason: int | None = None

    # ---- state ------------------------------------------------------------------------------------------------------

    @property
    def is_finished(self) -> bool:
        return self._phase == _Phase.DONE

    @property
    def is_polling(self) -> bool:
        return self._phase == _Phase.POLLING

    @property
    def is_transferring(self) -> bool:
        return self._phase == _Phase.TRANSFER

    def start(self) -> list[H5600Write]:
        self._phase = _Phase.POLLING
        return [self._poll()]

    def on_message(self, channel: H5600Channel, data: bytes) -> list[H5600Write]:
        if channel == H5600Channel.CONVOY:
            return self._on_convoy(data)
        if channel == H5600Channel.DRSP:
            return self._on_drsp(data)
        return []

    # ---- the channels -----------------------------------------------------------------------------------------------

    def _on_convoy(self, data: bytes) -> list[H5600Write]:
        phase = self._phase
        if phase == _Phase.POLLING:
            if data == self.READY:
                self._phase = _Phase.SETUP
                return [self._convoy(self.SETUP_FIRST)]
            reason = self.not_ready_reason(data)
            if reason in (self.REASON_BATTERY_LOW, self.REASON_TOO_COLD):
                self.refused_reason = reason
                self._phase = _Phase.REFUSED
                return []
            return [self._poll(delay_ms=self.BUSY_RETRY_MS)]
        if phase == _Phase.SETUP:
            if _starts(data, 0x04, 0x00):
                if not self._sent_second_setup_write:
                    self._sent_second_setup_write = True
                    return [self._convoy(self.SETUP_SECOND)]
                self._phase = _Phase.SETUP_WAIT
                return [self._convoy(self.SETUP_THIRD)]
            return []
        if phase == _Phase.SETUP_WAIT:
            if len(data) == self.NINE_BYTES and data[0] == 0x06:
                self._six_echo_count += 1
                if self._six_echo_count == 1:
                    return [self._convoy(data)]
                self._phase = _Phase.TRANSFER
                return [H5600Write(H5600Channel.DRSP, self.START)]
            return []
        if phase == _Phase.TRANSFER:
            return [self._convoy(self.ACK_FRAGMENT)] if data[:1] == bytes([self.BULK_PREFIX]) else []
        return []

    def _on_drsp(self, data: bytes) -> list[H5600Write]:
        if self._phase != _Phase.TRANSFER:
            return []
        if _starts(data, 0x00, 0x2E) or _starts(data, 0x07, 0x2E):
            return [H5600Write(H5600Channel.DRSP, bytes(data))]
        if _starts(data, 0x04, 0x2E):
            self._phase = _Phase.DONE
            return [H5600Write(H5600Channel.DRSP, bytes(data))]
        return []

    # ---- readiness --------------------------------------------------------------------------------------------------

    @classmethod
    def not_ready_reason(cls, data: bytes) -> int | None:
        """Why the watch is not ready: the third byte of its poll answer ``00 xx rr``, or None for any other message."""
        if len(data) >= 3 and data[0] == 0 and data != cls.READY:
            return data[2]
        return None

    @classmethod
    def reason_text(cls, reason: int) -> str:
        return {cls.REASON_BATTERY_LOW: "battery low", cls.REASON_TOO_COLD: "too cold", 7: "in preparation"}.get(reason, "busy")

    @classmethod
    def channel_of(cls, data: bytes) -> H5600Channel:
        """The channel a message belongs to, from its bytes (used when the characteristic is not known)."""
        if _starts(data, 0x00, 0x2E) or _starts(data, 0x07, 0x2E) or _starts(data, 0x04, 0x2E):
            return H5600Channel.DRSP
        if data[:1] == bytes([cls.BULK_PREFIX]):
            return H5600Channel.CONVOY
        if data == cls.READY:
            return H5600Channel.CONVOY
        if _starts(data, 0x00, 0x01) or _starts(data, 0x04, 0x00):
            return H5600Channel.CONVOY
        if len(data) == cls.NINE_BYTES and data[0] == 0x06:
            return H5600Channel.CONVOY
        return H5600Channel.STATUS

    # ---- writes -----------------------------------------------------------------------------------------------------

    @classmethod
    def _poll(cls, delay_ms: int = 0) -> H5600Write:
        return H5600Write(H5600Channel.CONVOY, bytes(cls.READY), delay_ms)

    @staticmethod
    def _convoy(data: bytes) -> H5600Write:
        return H5600Write(H5600Channel.CONVOY, bytes(data))


class NotReadyAnswers:
    """One log line per reason the watch gives for not being ready, so a long wait does not repeat itself."""

    def __init__(self) -> None:
        self._seen: set[int] = set()

    def line(self, data: bytes) -> str | None:
        reason = H5600LifeLogSync.not_ready_reason(data)
        if reason is None or reason in self._seen:
            return None
        self._seen.add(reason)
        hex_text = " ".join(f"{b:02x}" for b in data)
        return f"LifeLog poll: not ready, answer {hex_text} (reason {reason}: {H5600LifeLogSync.reason_text(reason)})"
