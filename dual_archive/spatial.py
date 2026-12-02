"""Spatial index and metered random-access IO for the bounded correction stream.

The correction stream (``correction.delta``) already stores one bounded payload
per fixed-size image block together with a block table.  This module adds the
missing piece for selective restoration: a standalone spatial index that maps
image rectangles to block keys and to exact byte ranges, plus a metereddirect
``pread`` reader that never loads the whole correction file.

Every disk range touched through :class:`ReadLedger` is recorded, so a region
request can prove which bytes were actually read instead of silently scanning
the whole residual layer.
"""

from __future__ import annotations

import os
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path

from .correction import (
    HEADER_SIZE,
    TABLE_ENTRY_SIZE,
    TABLE_ENTRY_STRUCT,
    BlockEntry,
    parse_correction_header,
)
from .errors import CorrectionFormatError
from .grid import Grid, Rect, correction_block_count, correction_block_rect

INDEX_MAGIC = b"DARCIDX1"
INDEX_VERSION = 1
INDEX_HEADER_STRUCT = struct.Struct("<8sHHIIBBIIIII")
INDEX_HEADER_SIZE = INDEX_HEADER_STRUCT.size


@dataclass(frozen=True)
class ReadRange:
    offset: int
    length: int
    purpose: str
    key: tuple[int, int] | None = None

    @property
    def end(self) -> int:
        return self.offset + self.length

    def to_dict(self) -> dict:
        return {
            "offset": self.offset,
            "length": self.length,
            "end": self.end,
            "purpose": self.purpose,
            "block": list(self.key) if self.key is not None else None,
        }


@dataclass
class ReadLedger:
    """Exact logical byte ranges requested from a residual store."""

    ranges: list[ReadRange] = field(default_factory=list)
    started_at: float = field(default_factory=time.perf_counter)

    def record(
        self,
        offset: int,
        length: int,
        purpose: str,
        key: tuple[int, int] | None = None,
    ) -> ReadRange:
        item = ReadRange(offset=offset, length=length, purpose=purpose, key=key)
        self.ranges.append(item)
        return item

    def extend(self, other: "ReadLedger") -> None:
        self.ranges.extend(other.ranges)

    @property
    def total_bytes(self) -> int:
        return sum(item.length for item in self.ranges)

    @property
    def payload_bytes(self) -> int:
        return sum(
            item.length for item in self.ranges if item.purpose in ("chunk-payload", "chunk-file")
        )

    @property
    def block_keys_read(self) -> list[tuple[int, int]]:
        seen: list[tuple[int, int]] = []
        for item in self.ranges:
            if item.key is not None and item.key not in seen:
                seen.append(item.key)
        return seen

    def bytes_by_purpose(self) -> dict[str, int]:
        totals: dict[str, int] = {}
        for item in self.ranges:
            totals[item.purpose] = totals.get(item.purpose, 0) + item.length
        return dict(sorted(totals.items()))

    def elapsed_ms(self) -> float:
        return round((time.perf_counter() - self.started_at) * 1000.0, 3)

    def to_dict(self, *, file_size: int | None = None) -> dict:
        return {
            "ranges": [item.to_dict() for item in self.ranges],
            "range_count": len(self.ranges),
            "total_bytes_read": self.total_bytes,
            "payload_bytes_read": self.payload_bytes,
            "bytes_by_purpose": self.bytes_by_purpose(),
            "blocks_read": [list(key) for key in self.block_keys_read],
            "blocks_read_count": len(self.block_keys_read),
            "elapsed_ms": self.elapsed_ms(),
            "correction_file_bytes": file_size,
            "fraction_of_correction_file_read": (
                round(self.total_bytes / file_size, 6) if file_size else None
            ),
        }


@dataclass
class BlockDependency:
    key: tuple[int, int]
    rect: Rect
    intersection: Rect
    entry: BlockEntry
    base_tiles: list[tuple[int, int]]


@dataclass
class RegionDependency:
    rect: Rect
    blocks: list[BlockDependency]

    @property
    def keys(self) -> list[tuple[int, int]]:
        return [item.key for item in self.blocks]

    @property
    def required_base_tiles(self) -> list[tuple[int, int]]:
        tiles: list[tuple[int, int]] = []
        for block in self.blocks:
            for tile in block.base_tiles:
                if tile not in tiles:
                    tiles.append(tile)
        return tiles


class SpatialIndex:
    """Image-space spatial index over correction blocks.

    The index is geometry-only plus the table locators; it never contains
    residual samples, so its serialized size is bounded by header plus one
    fixed-size record per block.
    """

    def __init__(
        self,
        *,
        width: int,
        height: int,
        channels: int,
        source_bit_depth: int,
        block_size: int,
        entries: dict[tuple[int, int], BlockEntry],
        flags: int = 0,
        source: str = "correction-stream",
    ):
        self.width = width
        self.height = height
        self.channels = channels
        self.source_bit_depth = source_bit_depth
        self.block_size = block_size
        self.columns, self.rows = correction_block_count(width, height, block_size)
        self.entries = dict(entries)
        self.flags = flags
        self.source = source

    @property
    def block_count(self) -> int:
        return len(self.entries)

    def rect_for(self, key: tuple[int, int]) -> Rect:
        bx, by = key
        return correction_block_rect(bx, by, self.block_size, self.width, self.height)

    def entry_for(self, key: tuple[int, int]) -> BlockEntry:
        try:
            return self.entries[key]
        except KeyError as exc:
            raise CorrectionFormatError(f"spatial index has no block {key}") from exc

    def keys_for_rect(self, rect: Rect) -> list[tuple[int, int]]:
        """All correction blocks whose pixel rect intersects ``rect``."""
        if rect.width <= 0 or rect.height <= 0:
            return []
        bx0 = rect.x // self.block_size
        by0 = rect.y // self.block_size
        bx1 = (rect.x1 - 1) // self.block_size
        by1 = (rect.y1 - 1) // self.block_size
        keys: list[tuple[int, int]] = []
        for by in range(by0, by1 + 1):
            for bx in range(bx0, bx1 + 1):
                key = (bx, by)
                if key in self.entries:
                    keys.append(key)
        return keys

    def dependency_for_rect(self, rect: Rect, base_grid: Grid) -> RegionDependency:
        blocks: list[BlockDependency] = []
        for key in self.keys_for_rect(rect):
            block_rect = self.rect_for(key)
            intersection = block_rect.intersection(rect)
            if intersection is None:
                continue
            blocks.append(
                BlockDependency(
                    key=key,
                    rect=block_rect,
                    intersection=intersection,
                    entry=self.entry_for(key),
                    base_tiles=base_grid.overlapping_tiles(block_rect),
                )
            )
        return RegionDependency(rect=rect, blocks=blocks)

    def serialize(self) -> bytes:
        header = INDEX_HEADER_STRUCT.pack(
            INDEX_MAGIC,
            INDEX_VERSION,
            INDEX_HEADER_SIZE,
            self.width,
            self.height,
            self.channels,
            self.source_bit_depth,
            self.block_size,
            self.columns,
            self.rows,
            self.block_count,
            self.flags,
        )
        table = bytearray()
        for by in range(self.rows):
            for bx in range(self.columns):
                entry = self.entries.get((bx, by))
                if entry is None:
                    continue
                table.extend(
                    TABLE_ENTRY_STRUCT.pack(
                        entry.bx,
                        entry.by,
                        entry.offset,
                        entry.length,
                        entry.crc32,
                    )
                )
        return header + bytes(table)

    def write_file(self, path: str | Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.serialize())
        return path

    @classmethod
    def from_bytes(cls, data: bytes, *, source: str = "sidecar") -> "SpatialIndex":
        if len(data) < INDEX_HEADER_SIZE:
            raise CorrectionFormatError("spatial index is shorter than its header")
        (
            magic,
            version,
            header_size,
            width,
            height,
            channels,
            source_bit_depth,
            block_size,
            columns,
            rows,
            block_count,
            flags,
        ) = INDEX_HEADER_STRUCT.unpack_from(data, 0)
        if magic != INDEX_MAGIC:
            raise CorrectionFormatError("bad spatial index magic")
        if version != INDEX_VERSION:
            raise CorrectionFormatError(f"unsupported spatial index version {version}")
        if header_size != INDEX_HEADER_SIZE:
            raise CorrectionFormatError("spatial index header size mismatch")
        expected_table = block_count * TABLE_ENTRY_SIZE
        if len(data) < INDEX_HEADER_SIZE + expected_table:
            raise CorrectionFormatError("spatial index table is truncated")
        entries: dict[tuple[int, int], BlockEntry] = {}
        offset = INDEX_HEADER_SIZE
        for _ in range(block_count):
            bx, by, entry_offset, length, crc = TABLE_ENTRY_STRUCT.unpack_from(data, offset)
            offset += TABLE_ENTRY_SIZE
            entries[(bx, by)] = BlockEntry(bx, by, entry_offset, length, crc)
        index = cls(
            width=width,
            height=height,
            channels=channels,
            source_bit_depth=source_bit_depth,
            block_size=block_size,
            entries=entries,
            flags=flags,
            source=source,
        )
        if (index.columns, index.rows) != (columns, rows):
            raise CorrectionFormatError("spatial index grid dimensions disagree with header")
        return index

    @classmethod
    def read_file(cls, path: str | Path) -> "SpatialIndex":
        return cls.from_bytes(Path(path).read_bytes(), source=f"sidecar:{Path(path).name}")

    def to_dict(self) -> dict:
        return {
            "magic": INDEX_MAGIC.decode("ascii"),
            "version": INDEX_VERSION,
            "width": self.width,
            "height": self.height,
            "channels": self.channels,
            "source_bit_depth": self.source_bit_depth,
            "block_size": self.block_size,
            "columns": self.columns,
            "rows": self.rows,
            "block_count": self.block_count,
            "flags": self.flags,
            "source": self.source,
            "index_bytes": len(self.serialize()),
            "entries": [
                {
                    "bx": key[0],
                    "by": key[1],
                    "rect": self.rect_for(key).to_dict(),
                    "offset": entry.offset,
                    "length": entry.length,
                    "crc32": entry.crc32,
                }
                for key, entry in sorted(self.entries.items(), key=lambda item: (item[0][1], item[0][0]))
            ],
        }


class MeteredRandomFile:
    """Raw ``pread`` handle that records every requested byte range.

    Using ``os.pread`` on a raw descriptor avoids Python buffered reads that
    could pull in adjacent chunks and distort the measured disk footprint.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.fd = os.open(self.path, os.O_RDONLY)
        try:
            self.size = os.fstat(self.fd).st_size
        except BaseException:
            os.close(self.fd)
            raise

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass

    def __enter__(self) -> "MeteredRandomFile":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def pread_all(
        self,
        offset: int,
        length: int,
        ledger: ReadLedger | None = None,
        purpose: str = "read",
        key: tuple[int, int] | None = None,
    ) -> bytes:
        if offset < 0 or length < 0:
            raise CorrectionFormatError(f"invalid read range offset={offset} length={length}")
        if offset + length > self.size:
            raise CorrectionFormatError(
                f"read range [{offset}, {offset + length}) exceeds file size {self.size}"
            )
        chunks: list[bytes] = []
        position = offset
        remaining = length
        while remaining > 0:
            chunk = os.pread(self.fd, remaining, position)
            if not chunk:
                break
            chunks.append(chunk)
            read_count = len(chunk)
            position += read_count
            remaining -= read_count
        data = b"".join(chunks)
        if len(data) != length:
            raise CorrectionFormatError(
                f"short read at offset {offset}: wanted {length}, got {len(data)}"
            )
        if ledger is not None:
            ledger.record(offset, length, purpose, key)
        return data


def load_index_from_delta(
    delta_path: str | Path, ledger: ReadLedger | None = None
) -> tuple[SpatialIndex, int]:
    """Read only the correction header and block table via ranged IO.

    Returns the spatial index and the number of bytes touched for the index
    (header + table).  Payload bytes are never read here.
    """
    with MeteredRandomFile(delta_path) as handle:
        header_bytes = handle.pread_all(
            0, HEADER_SIZE, ledger=ledger, purpose="correction-header"
        )
        header = parse_correction_header(header_bytes)
        table_length = header.block_count * TABLE_ENTRY_SIZE
        table_bytes = handle.pread_all(
            header.table_offset,
            table_length,
            ledger=ledger,
            purpose="block-table",
        )
        entries: dict[tuple[int, int], BlockEntry] = {}
        offset = 0
        for _ in range(header.block_count):
            bx, by, entry_offset, length, crc = TABLE_ENTRY_STRUCT.unpack_from(table_bytes, offset)
            offset += TABLE_ENTRY_SIZE
            entries[(bx, by)] = BlockEntry(bx, by, entry_offset, length, crc)
        index = SpatialIndex(
            width=header.width,
            height=header.height,
            channels=header.channels,
            source_bit_depth=header.source_bit_depth,
            block_size=header.block_size,
            entries=entries,
            flags=header.flags,
            source="correction-stream-table",
        )
        return index, HEADER_SIZE + table_length
