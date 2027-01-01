"""The DW-H5600 port, checked against the captures and expected values of the Kotlin library (GShockAPI)."""
import asyncio
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from gshock_api.iolib import h5600_health_decoder as decoder
from gshock_api.iolib.h5600_health_io import H5600HealthIO
from gshock_api.message_dispatcher import MessageDispatcher
from gshock_api.protocols.h5600_protocol import H5600Protocol
from examples.api_tests import format_h5600_health

DATA = Path(__file__).parent / "data"
BRUSSELS = ZoneInfo("Europe/Brussels")


def lines(name: str) -> list[str]:
    return [x for x in (DATA / name).read_text().splitlines() if x and not x.startswith("#")]


def capture() -> tuple[list[bytes], dict[int, int]]:
    notifications, announced = [], {}
    for parts in (x.split() for x in lines("h5600_lifelog_2026-10-28.txt")):
        if parts[0] == "A":
            announced[int(parts[1], 16)] = int(parts[2])
        else:
            notifications.append(bytes.fromhex(parts[1]))
    return notifications, announced


def test_recorded_lifelog_decodes_with_valid_checksums() -> None:
    notifications, announced = capture()
    assert decoder.checksum_failure(notifications, announced) is None
    data = decoder.decode(notifications, announced, ZoneInfo("America/Toronto"))
    assert data is not None
    assert data.current_day_steps is not None
    assert any(data.hourly_by_hour)


def test_h5600_health_formats_user_readable_summary() -> None:
    notifications, announced = capture()
    data = decoder.decode(notifications, announced, ZoneInfo("America/Toronto"))
    assert data is not None
    formatted = format_h5600_health(data)
    assert "H5600 Health" in formatted
    assert "Daily activity:" in formatted
    assert "Heart rate:" in formatted
    assert "Sleep:" in formatted
    assert "Closed days:" in formatted


def test_recorded_night() -> None:
    night_record, stage_record = (bytes.fromhex(x.replace(" ", "")) for x in lines("h5600_night_2026-11-28.txt"))
    sleep = decoder.decode_sleep(stage_record, night_record, BRUSSELS)
    night = sleep.nights[-1]
    assert night.date == date(2026, 11, 28)
    assert night.fell_asleep == datetime(2026, 11, 28, 3, 22)
    assert night.woke_up == datetime(2026, 11, 28, 7, 24)
    assert night.sleep_score == 52
    stages = sleep.stages_by_night[night.date]
    assert stages[0].stage == "awake"
    assert stages[1].time == datetime(2026, 11, 28, 3, 22, 30)


class FakeWatch:
    """Plays the watch's side of the transfer with the recorded frames."""

    def __init__(self) -> None:
        self.notifications, self.announced = capture()
        self.sent: Counter = Counter()

    async def write(self, handle: int, data: bytes) -> None:
        self.sent[handle, data[0]] += 1
        convoy, drsp = H5600HealthIO.on_convoy, H5600HealthIO.on_drsp
        if handle == 0x14:
            if data == bytes(3):
                convoy(bytes(3))
            elif data[0] == 0x04:
                convoy(bytes([0x04, 0x00]))
            elif data[0] == 0x06:
                if len(data) == 14:
                    convoy(bytes([0x06]) + bytes(8))
                else:
                    convoy(bytes(data))
        elif data[0] == 0x00 and self.sent[handle, 0x00] == 2:
            for index, length in self.announced.items():
                drsp(bytes([0x00, 0x2E, index]) + length.to_bytes(3, "little"))
            for notification in self.notifications:
                convoy(notification)
            drsp(bytes([0x04, 0x2E, 0x00]))


def test_transfer_reads_what_the_watch_sends() -> None:
    watch = FakeWatch()
    data = asyncio.run(H5600HealthIO.request(watch))
    assert data.h5600 is not None
    assert data.raw == decoder.lifelog_stream(watch.notifications, watch.announced)
    assert watch.sent[0x14, 0x07] == sum(n[0] == 0x05 for n in watch.notifications)
    assert not H5600HealthIO.is_active()


class FakeH5600(FakeWatch):
    """Adds the connection setup: answers on the all-features characteristic."""

    async def send_message(self, message: str) -> None:
        await MessageDispatcher.send_to_watch(message)

    async def request(self, data: bytes | str) -> None:
        raw = bytes.fromhex(data) if isinstance(data, str) else data
        code = raw[0]
        if code == 0x10:
            reply = bytes([0x10]) + bytes(7) + bytes([1]) + bytes(10)
        else:
            reply = bytes([code, 0x40, 0x1F]) + bytes(9)
        asyncio.get_running_loop().call_soon(MessageDispatcher.on_received, reply, self.protocol)

    async def write(self, handle: int, data: bytes | str) -> None:
        data = bytes.fromhex(data) if isinstance(data, str) else data
        if handle != 0x0E:
            await super().write(handle, data)
            return
        self.sent[handle, data[0]] += 1
        if data[0] == 0x09:  # the time write ends the setup: the watch says it is done
            asyncio.get_running_loop().call_soon(MessageDispatcher.on_received, bytes([0x47, 0x01]), self.protocol)


def test_connection_setup_then_health_read() -> None:
    async def run() -> None:
        watch = FakeH5600()
        watch.protocol = H5600Protocol()
        await watch.protocol.get_pressed_button(watch)
        data = await watch.protocol.get_step_count(watch)
        assert data.h5600 is not None
        assert data.h5600.step_goal == 8000
        assert watch.sent[0x0E, 0x11] == 1 and watch.sent[0x0E, 0x23] == 1

    asyncio.run(run())
