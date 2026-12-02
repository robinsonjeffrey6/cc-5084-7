from __future__ import annotations

import hashlib
import sys
from array import array
from dataclasses import dataclass
from typing import Iterable, Sequence

from .errors import ResidualOverflow, UnsupportedRaster

RESIDUAL_SIGNED_BITS = 32
RESIDUAL_MIN = -(1 << (RESIDUAL_SIGNED_BITS - 1))
RESIDUAL_MAX = (1 << (RESIDUAL_SIGNED_BITS - 1)) - 1


@dataclass
class Raster:
    width: int
    height: int
    channels: int
    bit_depth: int
    samples: Sequence[int] | array
    color_space: str = "sRGB"
    alpha_mode: str = "straight"
    channel_order: str = "RGBA"

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise UnsupportedRaster("width and height must be positive")
        if self.channels not in (1, 2, 3, 4):
            raise UnsupportedRaster("only 1 through 4 channels are supported")
        if self.bit_depth not in (8, 16):
            raise UnsupportedRaster("only unsigned 8-bit and 16-bit samples are supported")
        expected_order = {1: "Y", 2: "YA", 3: "RGB", 4: "RGBA"}[self.channels]
        if self.channel_order != expected_order:
            raise UnsupportedRaster(
                f"channel_order {self.channel_order!r} does not match {self.channels} channels; "
                f"use {expected_order!r}"
            )

        code = "B" if self.bit_depth == 8 else "H"
        if not isinstance(self.samples, array):
            self.samples = array(code, (int(v) for v in self.samples))
        elif self.samples.typecode != code:
            self.samples = array(code, self.samples)

        expected_count = self.width * self.height * self.channels
        if len(self.samples) != expected_count:
            raise UnsupportedRaster(
                f"sample count {len(self.samples)} != {expected_count} for "
                f"{self.width}x{self.height}x{self.channels}"
            )
        maximum = (1 << self.bit_depth) - 1
        for value in self.samples:
            if not 0 <= int(value) <= maximum:
                raise UnsupportedRaster(
                    f"sample {value!r} is outside supported unsigned {self.bit_depth}-bit range "
                    f"[0, {maximum}]"
                )

    @property
    def max_sample(self) -> int:
        return (1 << self.bit_depth) - 1

    @property
    def sample_count(self) -> int:
        return self.width * self.height * self.channels

    def index(self, x: int, y: int, channel: int = 0) -> int:
        return (y * self.width + x) * self.channels + channel

    def pixel(self, x: int, y: int) -> list[int]:
        start = self.index(x, y, 0)
        return [int(self.samples[start + c]) for c in range(self.channels)]

    def sample(self, x: int, y: int, channel: int = 0) -> int:
        return int(self.samples[self.index(x, y, channel)])

    def set_sample(self, x: int, y: int, channel: int, value: int) -> None:
        value = int(value)
        if not 0 <= value <= self.max_sample:
            raise UnsupportedRaster(f"sample {value} outside [0, {self.max_sample}]")
        self.samples[self.index(x, y, channel)] = value

    def set_pixel(self, x: int, y: int, values: Iterable[int]) -> None:
        values = list(values)
        if len(values) != self.channels:
            raise ValueError("pixel channel count does not match raster")
        start = self.index(x, y, 0)
        for channel, value in enumerate(values):
            value = int(value)
            if not 0 <= value <= self.max_sample:
                raise UnsupportedRaster(f"sample {value} outside [0, {self.max_sample}]")
            self.samples[start + channel] = value

    def canonical_bytes(self) -> bytes:
        data = array(self.samples.typecode, self.samples)
        if sys.byteorder != "big":
            data.byteswap()
        return data.tobytes()

    def pixel_digest(self) -> str:
        metadata = (
            "dual-archive-raster-v1\n"
            f"width={self.width}\n"
            f"height={self.height}\n"
            f"channels={self.channels}\n"
            f"bit_depth={self.bit_depth}\n"
            f"channel_order={self.channel_order}\n"
            f"color_space={self.color_space}\n"
            f"alpha_mode={self.alpha_mode}\n"
            "sample_encoding=big-endian-unsigned\n"
        ).encode("utf-8")
        return hashlib.sha256(metadata + b"\x00" + self.canonical_bytes()).hexdigest()

    def crop(self, x: int, y: int, width: int, height: int) -> "Raster":
        if x < 0 or y < 0 or width <= 0 or height <= 0:
            raise ValueError("invalid crop rectangle")
        if x + width > self.width or y + height > self.height:
            raise ValueError("crop rectangle extends outside raster")
        out = array("B" if self.bit_depth == 8 else "H")
        for row in range(y, y + height):
            start = (row * self.width + x) * self.channels
            out.extend(self.samples[start : start + width * self.channels])
        return Raster(
            width,
            height,
            self.channels,
            self.bit_depth,
            out,
            color_space=self.color_space,
            alpha_mode=self.alpha_mode,
            channel_order=self.channel_order,
        )

    def paste(self, other: "Raster", x: int, y: int) -> None:
        if other.width > self.width - x or other.height > self.height - y:
            raise ValueError("pasted raster extends outside destination")
        for row in range(other.height):
            src_start = row * other.width * other.channels
            dst_x = x
            dst_y = y + row
            dst_start = (dst_y * self.width + dst_x) * self.channels
            count = other.width * other.channels
            self.samples[dst_start : dst_start + count] = other.samples[
                src_start : src_start + count
            ]

    def clone(self) -> "Raster":
        return Raster(
            self.width,
            self.height,
            self.channels,
            self.bit_depth,
            array(self.samples.typecode, self.samples),
            color_space=self.color_space,
            alpha_mode=self.alpha_mode,
            channel_order=self.channel_order,
        )


def checked_delta(source_sample: int, base_sample: int) -> int:
    delta = int(source_sample) - int(base_sample)
    if not RESIDUAL_MIN <= delta <= RESIDUAL_MAX:
        raise ResidualOverflow(
            f"residual {delta} does not fit signed {RESIDUAL_SIGNED_BITS}-bit storage"
        )
    return delta


def make_raster(
    width: int,
    height: int,
    channels: int,
    bit_depth: int,
    values: Sequence[int] | None = None,
) -> Raster:
    count = width * height * channels
    if values is None:
        values = [0] * count
    if len(values) != count:
        raise ValueError("values length does not match raster dimensions")
    order = {1: "Y", 2: "YA", 3: "RGB", 4: "RGBA"}[channels]
    return Raster(width, height, channels, bit_depth, values, channel_order=order)
