import asyncio
import json

from gshock_api.iolib import h5600_workout_decoder as decoder
from gshock_api.iolib import h5600_settings_io, h5600_workout_io
from gshock_api.message_dispatcher import MessageDispatcher
from gshock_api.model.h5600_settings import SmartAlarm, SoundMode
from gshock_api.protocols import h5600_protocol
from gshock_api.iolib.h5600_health_io import H5600HealthIO

FRAMES = {
    0x13: bytes([0x13, 0x01, 0x00]) + bytes(14),
    0x42: bytes([0x42, 0x0A, 1, 2, 3, 4]),
    0x50: bytes([0x50, 7, 30, 0x81, 30]),
    0x51: bytes([0x51, 1, 0, 0, 0, 0]),
}


class SettingsWatch:
    def __init__(self) -> None:
        self.frames = dict(FRAMES)
        self.protocol = h5600_protocol.H5600Protocol()

    async def request(self, data: bytes) -> None:
        asyncio.get_running_loop().call_soon(MessageDispatcher.on_received, self.frames[data[0]], self.protocol)

    async def write(self, handle: int, data: bytes) -> None:
        self.frames[data[0]] = bytes(data)


def test_settings_change_only_what_was_asked(monkeypatch) -> None:
    monkeypatch.setattr(h5600_protocol, "SETTLE", 0)

    async def run() -> None:
        watch = SettingsWatch()
        protocol = watch.protocol
        await protocol.set_settings(watch, json.dumps({"hourly_chime": True, "button_tone": False}))
        assert watch.frames[0x13][1] == 0x03 and watch.frames[0x13][12] == 0x20
        await protocol.set_sound_mode(watch, SoundMode.VIBE_ONLY)
        assert await protocol.get_sound_mode(watch) == SoundMode.VIBE_ONLY
        await protocol.set_smart_alarm(watch, SmartAlarm(6, 45, True, True, 20))
        assert watch.frames[0x50] == bytes([0x50, 6, 45, 0x83, 20])  # the unknown flag bit is kept
        await protocol.set_watch_face(watch, 2)
        await protocol.set_watch_face_item(watch, 3, 10)
        face = await protocol.get_watch_face(watch)
        assert face.face == 2 and face.items == [0, 0, 10, 0]

    asyncio.run(run())


def framed(data: bytes) -> bytes:
    """A chunk as the watch sends it: inverted, followed by the CRC of what is on the wire."""
    wire = bytes(b ^ 0xFF for b in data)
    return wire + decoder.crc16_kermit(wire).to_bytes(2, "little")


def block(payload: bytes) -> bytes:
    head = bytes([0, 0]) + len(payload).to_bytes(2, "little") + bytes(3) + b"\xff\xff\xff\xff" + bytes(5)
    return (head + payload).ljust(decoder.BLOCK_SIZE, b"\0")


def workout_memory() -> dict[tuple[int, int], bytes]:
    group = bytearray([0xFF] * 1024)
    group[0] = 0xFE  # slot 0 is used, nothing fetched
    header = bytearray(256)
    header[0], header[2] = 1, 4
    header[10:14] = header[18:22] = (0).to_bytes(4, "little")
    header[33:40] = bytes([0x26, 0x20, 0x12, 0x23, 0x07, 0x30, 0x00])
    sample = bytes(8 + decoder.layout_size(decoder.SAMPLES[1]))
    header[10:14] = len(sample).to_bytes(4, "little")
    header[47:51] = (8192).to_bytes(4, "little")
    memory = {(0x1D, i * 256): bytes(group[i * 256:(i + 1) * 256]) for i in range(4)}
    memory[0x1E, 4096] = bytes(header)
    memory[0x1F, 8192] = block(sample)
    return memory


class WorkoutWatch:
    def __init__(self) -> None:
        self.memory = workout_memory()
        self.marks = 0

    async def write(self, handle: int, data: bytes) -> None:
        convoy, drsp = H5600HealthIO.on_convoy, H5600HealthIO.on_drsp
        if handle == 0x14:
            if data == bytes(3):
                convoy(bytes(3))
            elif data[0] == 4:
                convoy(bytes([4, 0]))
            elif data[0] == 6:
                convoy(bytes([6]) + bytes(8))
            elif data[0] == 7:
                self.marks += 1
                convoy(bytes([7, 0]))
        elif data[0] == 0 and len(data) == 10:
            drsp(data)  # echo
            category = data[1]
            if category == 0x1C:
                return
            address = int.from_bytes(data[2:6], "little")
            content, size = self.memory[category, address], 512 if category >= 0x1F else 256
            for at in range(0, len(content), size):
                wire = framed(content[at:at + size])
                for i in range(0, len(wire), 200):
                    convoy(b"\x05" + wire[i:i + 200])
            drsp(bytes([9, category]))


def test_workout_read(monkeypatch) -> None:
    monkeypatch.setattr(h5600_workout_io, "BLOCK_GAP", 0)

    async def run() -> None:
        watch = WorkoutWatch()
        workouts = await h5600_workout_io.read_workouts(watch)
        assert [w.sport_name for w in workouts] == ["Running"]
        assert len(workouts[0].samples) == 1 and watch.marks == 0
        assert workouts[0].start_utc.year == 2026
        assert not H5600HealthIO.is_active()

    asyncio.run(run())


def test_home_location_and_workout_header_parity() -> None:
    frame = h5600_settings_io.home_location_frame(50.846557, 4.351697)
    assert frame[:3] == bytes([0x24, 0x00, 0x01])
    assert frame[-1] == 0x04
    assert len(frame) == 20

    header = bytearray(256)
    header[0], header[2] = 1, 4
    header[32] = 0xFC
    header[33:40] = bytes([0x26, 0x20, 0x12, 0x23, 0x07, 0x30, 0x00])
    parsed = decoder.parse_header(bytes(header))
    assert parsed is not None
    assert parsed["utc_offset_raw"] == -4
    assert parsed["format_version"] == 4
