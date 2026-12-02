from __future__ import annotations

from .errors import CorrectionFormatError, ResidualOverflow
from .raster import RESIDUAL_MAX, RESIDUAL_MIN


def zigzag_encode(value: int) -> int:
    if not RESIDUAL_MIN <= value <= RESIDUAL_MAX:
        raise ResidualOverflow(f"residual {value} outside signed 32-bit range")
    return (value << 1) ^ (value >> 31)


def zigzag_decode(value: int) -> int:
    return (value >> 1) ^ -(value & 1)


def encode_unsigned_varint(value: int) -> bytes:
    if value < 0:
        raise CorrectionFormatError("unsigned varint cannot encode negative value")
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def decode_unsigned_varint(data: bytes, offset: int = 0) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        if offset >= len(data):
            raise CorrectionFormatError("truncated LEB128 value")
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, offset
        shift += 7
        if shift > 63:
            raise CorrectionFormatError("LEB128 value is too large")


def encode_residuals(deltas: list[int] | tuple[int, ...]) -> bytes:
    out = bytearray()
    for delta in deltas:
        out.extend(encode_unsigned_varint(zigzag_encode(int(delta))))
    return bytes(out)


def decode_residuals(data: bytes, count: int) -> list[int]:
    values: list[int] = []
    offset = 0
    for _ in range(count):
        encoded, offset = decode_unsigned_varint(data, offset)
        values.append(zigzag_decode(encoded))
    if offset != len(data):
        raise CorrectionFormatError(
            f"residual payload has {len(data) - offset} trailing bytes"
        )
    return values
