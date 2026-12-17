"""The tagged groups of the current values section 0x65: each group is one tag byte and a fixed-size content.

Port of GShockAPI's ``H5600CurrentValues``. On a recorded transfer the body starts with group 0x5B, and the heart rate group
0x5E lands at body offset 87, where the health decoder reads the day's heart rate: the sizes below reproduce that layout.
"""

from __future__ import annotations

import datetime as dt

from gshock_api.iolib.h5600_body_decoder import H5600BodyDecoder
from gshock_api.model.h5600_health_data import CardioStatus


class H5600CurrentValues:
    TAG_CARDIO = 0x5B

    # Content bytes after the tag. 0x61 is 24 times 2 BCD bytes plus one padding byte.
    _GROUP_BYTES = {0x5D: 4, 0x5C: 10, TAG_CARDIO: 9, 0x60: 4, 0x62: 21, 0x61: 49, 0x5E: 6}

    @classmethod
    def groups(cls, body: bytes) -> dict[int, int]:
        """Body offset of the content of each group, walked from the start; the walk stops at an unknown tag or a cut group."""
        out: dict[int, int] = {}
        at = 0
        while at < len(body):
            tag = body[at]
            size = cls._GROUP_BYTES.get(tag)
            if size is None or at + 1 + size > len(body):
                break
            out.setdefault(tag, at + 1)
            at += 1 + size
        return out

    @classmethod
    def cardio(cls, body: bytes | None, date: dt.date) -> CardioStatus | None:
        """Today's cardio load from group 0x5B, dated ``date``; None without the group or without any value."""
        if body is None:
            return None
        at = cls.groups(body).get(cls.TAG_CARDIO)
        if at is None:
            return None
        return H5600BodyDecoder.cardio_block(body, at, date)
