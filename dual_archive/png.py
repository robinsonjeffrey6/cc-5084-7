from __future__ import annotations

import struct
import sys
import zlib
from array import array
from pathlib import Path

from .errors import PngDecodeError, UnsupportedRaster
from .raster import Raster

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
COLOR_TYPE_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
CHANNEL_ORDER = {0: "Y", 2: "RGB", 4: "YA", 6: "RGBA"}


def _chunk(chunk_type: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + chunk_type
        + data
        + struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF)
    )


def write_png_bytes(raster: Raster) -> bytes:
    if raster.bit_depth not in (8, 16):
        raise UnsupportedRaster("PNG writer supports 8-bit and 16-bit rasters")
    color_type = {1: 0, 2: 4, 3: 2, 4: 6}[raster.channels]
    bytes_per_sample = raster.bit_depth // 8
    stride = raster.width * raster.channels * bytes_per_sample
    pixel_data = raster.canonical_bytes()
    if len(pixel_data) != raster.height * stride:
        raise PngDecodeError("canonical raster byte length does not match PNG scanline")

    scanlines = bytearray()
    for y in range(raster.height):
        scanlines.append(0)
        start = y * stride
        scanlines.extend(pixel_data[start : start + stride])

    ihdr = struct.pack(
        ">IIBBBBB",
        raster.width,
        raster.height,
        raster.bit_depth,
        color_type,
        0,
        0,
        0,
    )
    compressed = zlib.compress(bytes(scanlines), level=9)
    return (
        PNG_SIGNATURE
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"sRGB", b"\x00")
        + _chunk(b"IDAT", compressed)
        + _chunk(b"IEND", b"")
    )


def write_png_file(path: str | Path, raster: Raster) -> None:
    Path(path).write_bytes(write_png_bytes(raster))


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def read_png_bytes(data: bytes) -> Raster:
    if not data.startswith(PNG_SIGNATURE):
        raise PngDecodeError("not a PNG file")

    position = len(PNG_SIGNATURE)
    width = height = bit_depth = color_type = interlace = None
    idat = bytearray()
    while position + 8 <= len(data):
        length = struct.unpack_from(">I", data, position)[0]
        chunk_type = data[position + 4 : position + 8]
        chunk_start = position + 8
        chunk_end = chunk_start + length
        if chunk_end + 4 > len(data):
            raise PngDecodeError("truncated PNG chunk")
        chunk_data = data[chunk_start:chunk_end]
        if chunk_type == b"IHDR":
            if length != 13:
                raise PngDecodeError("invalid IHDR length")
            width, height, bit_depth, color_type, compression, filter_method, interlace = (
                struct.unpack(">IIBBBBB", chunk_data)
            )
            if compression != 0 or filter_method != 0:
                raise PngDecodeError("unsupported PNG compression or filter method")
        elif chunk_type == b"IDAT":
            idat.extend(chunk_data)
        elif chunk_type == b"IEND":
            break
        position = chunk_end + 4

    if width is None or height is None or bit_depth is None or color_type is None:
        raise PngDecodeError("PNG missing IHDR")
    if interlace != 0:
        raise PngDecodeError("interlaced PNG is not supported")
    if bit_depth not in (8, 16):
        raise PngDecodeError(f"PNG bit depth {bit_depth} is not supported")
    if color_type == 3:
        raise PngDecodeError("palette PNG is not supported by the integer archive path")
    channels = COLOR_TYPE_CHANNELS.get(color_type)
    if channels is None:
        raise PngDecodeError(f"unsupported PNG color type {color_type}")

    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error as exc:
        raise PngDecodeError(f"cannot decompress IDAT: {exc}") from exc

    bytes_per_sample = bit_depth // 8
    bytes_per_pixel = channels * bytes_per_sample
    stride = width * bytes_per_pixel
    expected_length = height * (1 + stride)
    if len(raw) != expected_length:
        raise PngDecodeError(
            f"PNG scanline data length {len(raw)} != expected {expected_length}"
        )

    decoded = bytearray()
    previous = bytearray(stride)
    offset = 0
    for _y in range(height):
        filter_type = raw[offset]
        offset += 1
        line = bytearray(raw[offset : offset + stride])
        offset += stride
        for i in range(stride):
            left = line[i - bytes_per_pixel] if i >= bytes_per_pixel else 0
            above = previous[i]
            upper_left = previous[i - bytes_per_pixel] if i >= bytes_per_pixel else 0
            if filter_type == 0:
                value = line[i]
            elif filter_type == 1:
                value = (line[i] + left) & 0xFF
            elif filter_type == 2:
                value = (line[i] + above) & 0xFF
            elif filter_type == 3:
                value = (line[i] + ((left + above) // 2)) & 0xFF
            elif filter_type == 4:
                value = (line[i] + _paeth(left, above, upper_left)) & 0xFF
            else:
                raise PngDecodeError(f"unsupported PNG filter type {filter_type}")
            line[i] = value
        decoded.extend(line)
        previous = line

    if bit_depth == 8:
        samples = array("B", decoded)
    else:
        samples = array("H")
        samples.frombytes(decoded)
        if sys.byteorder == "little":
            samples.byteswap()

    return Raster(
        width=width,
        height=height,
        channels=channels,
        bit_depth=bit_depth,
        samples=samples,
        color_space="sRGB",
        alpha_mode="straight" if color_type in (4, 6) else "opaque",
        channel_order=CHANNEL_ORDER[color_type],
    )


def read_png_file(path: str | Path) -> Raster:
    return read_png_bytes(Path(path).read_bytes())
