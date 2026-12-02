from __future__ import annotations

import struct
import zlib
from array import array
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .codec import decode_residuals, encode_residuals
from .errors import BaseBlockUnavailable, CorrectionFormatError, DigestMismatch, ReconstructionRangeError
from .grid import Grid, Rect, correction_block_count, correction_block_rect
from .preview import MAPPING_U16_HIGH_BYTE, expand_base_sample
from .raster import Raster, checked_delta

DELTA_MAGIC = b"DARCDEL1"
DELTA_VERSION = 1
CODEC_ZIGZAG_VARINT = 1
CODEC_ZIGZAG_VARINT_ZLIB = 2

MAPPING_CODE = {
    "u8-clear-low-bits-expand-identity": 0,
    MAPPING_U16_HIGH_BYTE: 1,
}
CODE_TO_MAPPING_KIND = {code: kind for kind, code in MAPPING_CODE.items()}

HEADER_STRUCT = struct.Struct("<8sHIIIBBBBHHHI32s32s32sIQQ")
TABLE_ENTRY_STRUCT = struct.Struct("<IIQII")
PAYLOAD_HEADER_STRUCT = struct.Struct("<IIIIIBB")
HEADER_SIZE = HEADER_STRUCT.size
TABLE_ENTRY_SIZE = TABLE_ENTRY_STRUCT.size
PAYLOAD_HEADER_SIZE = PAYLOAD_HEADER_STRUCT.size


@dataclass(frozen=True)
class BlockEntry:
    bx: int
    by: int
    offset: int
    length: int
    crc32: int


@dataclass
class BlockPayload:
    rect: Rect
    sample_count: int
    codec: int
    deltas: list[int]


@dataclass
class CorrectionHeader:
    version: int
    header_size: int
    width: int
    height: int
    channels: int
    source_bit_depth: int
    preview_bit_depth: int
    mapping_code: int
    block_size: int
    base_tile_width: int
    base_tile_height: int
    flags: int
    source_digest: bytes
    base_pixel_digest: bytes
    base_png_digest: bytes
    block_count: int
    table_offset: int
    payload_offset: int


@dataclass
class BlockComposition:
    bx: int
    by: int
    rect: Rect
    base_region: Rect | None
    base_tiles: list[tuple[int, int]] = field(default_factory=list)
    raster: Raster | None = None
    status: str = "ok"
    error: str | None = None
    deltas: list[int] = field(default_factory=list)


class BaseSource(Protocol):
    def read_region(self, rect: Rect) -> Raster: ...


class DecodedPreviewBase:
    def __init__(self, raster: Raster):
        self.raster = raster

    def read_region(self, rect: Rect) -> Raster:
        return self.raster.crop(rect.x, rect.y, rect.width, rect.height)


class SelectiveMissingBaseSource:
    def __init__(
        self,
        raster: Raster,
        base_grid: Grid,
        missing_tiles: set[tuple[int, int]] | None = None,
        missing_rects: list[Rect] | None = None,
    ):
        self.raster = raster
        self.base_grid = base_grid
        self.missing_tiles = set(missing_tiles or [])
        self.missing_rects = list(missing_rects or [])

    def read_region(self, rect: Rect) -> Raster:
        tiles = self.base_grid.overlapping_tiles(rect)
        missing = [tile for tile in tiles if tile in self.missing_tiles]
        intersecting = [item for item in self.missing_rects if item.intersection(rect) is not None]
        if missing or intersecting:
            raise BaseBlockUnavailable(
                f"base region {rect} is disconnected; missing tiles={missing} "
                f"missing_rects={[str(item) for item in intersecting]}",
                rect=rect,
                base_tiles=missing,
            )
        return self.raster.crop(rect.x, rect.y, rect.width, rect.height)


def digest_bytes(digest_hex: str) -> bytes:
    if digest_hex.startswith("sha256:"):
        digest_hex = digest_hex[len("sha256:") :]
    try:
        raw = bytes.fromhex(digest_hex)
    except ValueError as exc:
        raise CorrectionFormatError(f"invalid digest hex {digest_hex!r}") from exc
    if len(raw) != 32:
        raise CorrectionFormatError("digest must be SHA-256 (32 bytes)")
    return raw


def build_correction(
    source: Raster,
    preview_decoded: Raster,
    contract: dict,
    block_size: int,
    base_grid: Grid,
    source_digest_hex: str,
    base_pixel_digest_hex: str,
    base_png_digest_hex: str,
) -> bytes:
    if source.width != preview_decoded.width or source.height != preview_decoded.height:
        raise CorrectionFormatError("source and preview dimensions differ")
    if source.channels != preview_decoded.channels:
        raise CorrectionFormatError("source and preview channel counts differ")
    if preview_decoded.bit_depth != 8:
        raise CorrectionFormatError("correction base must be an 8-bit decoded preview")

    mapping_code = MAPPING_CODE.get(contract["kind"])
    if mapping_code is None:
        raise CorrectionFormatError(f"unsupported mapping {contract['kind']!r}")

    columns, rows = correction_block_count(source.width, source.height, block_size)
    entries: list[BlockEntry] = []
    payloads: list[bytes] = []

    for by in range(rows):
        for bx in range(columns):
            rect = correction_block_rect(bx, by, block_size, source.width, source.height)
            deltas: list[int] = []
            for y in range(rect.y, rect.y1):
                for x in range(rect.x, rect.x1):
                    for channel in range(source.channels):
                        base_sample = expand_base_sample(
                            preview_decoded.sample(x, y, channel), contract
                        )
                        deltas.append(
                            checked_delta(source.sample(x, y, channel), base_sample)
                        )

            residual_bytes = encode_residuals(deltas)
            compressed_residuals = zlib.compress(residual_bytes, level=9)
            if len(compressed_residuals) < len(residual_bytes):
                codec = CODEC_ZIGZAG_VARINT_ZLIB
                encoded_payload = compressed_residuals
            else:
                codec = CODEC_ZIGZAG_VARINT
                encoded_payload = residual_bytes
            payload = PAYLOAD_HEADER_STRUCT.pack(
                rect.x,
                rect.y,
                rect.width,
                rect.height,
                len(deltas),
                codec,
                0,
            ) + encoded_payload
            payload_crc = zlib.crc32(payload) & 0xFFFFFFFF
            entries.append(
                BlockEntry(
                    bx=bx,
                    by=by,
                    offset=0,
                    length=len(payload),
                    crc32=payload_crc,
                )
            )
            payloads.append(payload)

    table_offset = HEADER_SIZE
    payload_offset = table_offset + len(entries) * TABLE_ENTRY_SIZE
    table = bytearray()
    current_offset = payload_offset
    for entry, payload in zip(entries, payloads):
        table.extend(
            TABLE_ENTRY_STRUCT.pack(
                entry.bx,
                entry.by,
                current_offset,
                entry.length,
                entry.crc32,
            )
        )
        current_offset += len(payload)

    header = HEADER_STRUCT.pack(
        DELTA_MAGIC,
        DELTA_VERSION,
        HEADER_SIZE,
        source.width,
        source.height,
        source.channels,
        source.bit_depth,
        preview_decoded.bit_depth,
        mapping_code,
        block_size,
        base_grid.tile_width,
        base_grid.tile_height,
        0,
        digest_bytes(source_digest_hex),
        digest_bytes(base_pixel_digest_hex),
        digest_bytes(base_png_digest_hex),
        len(entries),
        table_offset,
        payload_offset,
    )
    return header + bytes(table) + b"".join(payloads)


def parse_correction_header(data: bytes) -> CorrectionHeader:
    if len(data) < HEADER_SIZE:
        raise CorrectionFormatError("correction file is shorter than header")
    values = HEADER_STRUCT.unpack_from(data, 0)
    (
        magic,
        version,
        header_size,
        width,
        height,
        channels,
        source_bit_depth,
        preview_bit_depth,
        mapping_code,
        block_size,
        base_tile_width,
        base_tile_height,
        flags,
        source_digest,
        base_pixel_digest,
        base_png_digest,
        block_count,
        table_offset,
        payload_offset,
    ) = values
    if magic != DELTA_MAGIC:
        raise CorrectionFormatError("bad correction magic")
    if version != DELTA_VERSION:
        raise CorrectionFormatError(f"unsupported correction version {version}")
    if header_size != HEADER_SIZE:
        raise CorrectionFormatError("correction header size mismatch")
    if table_offset != HEADER_SIZE:
        raise CorrectionFormatError("correction table offset mismatch")
    if payload_offset != HEADER_SIZE + block_count * TABLE_ENTRY_SIZE:
        raise CorrectionFormatError("correction payload offset mismatch")
    return CorrectionHeader(
        version=version,
        header_size=header_size,
        width=width,
        height=height,
        channels=channels,
        source_bit_depth=source_bit_depth,
        preview_bit_depth=preview_bit_depth,
        mapping_code=mapping_code,
        block_size=block_size,
        base_tile_width=base_tile_width,
        base_tile_height=base_tile_height,
        flags=flags,
        source_digest=source_digest,
        base_pixel_digest=base_pixel_digest,
        base_png_digest=base_png_digest,
        block_count=block_count,
        table_offset=table_offset,
        payload_offset=payload_offset,
    )


def parse_block_table(data: bytes, header: CorrectionHeader) -> dict[tuple[int, int], BlockEntry]:
    entries: dict[tuple[int, int], BlockEntry] = {}
    for index in range(header.block_count):
        offset = header.table_offset + index * TABLE_ENTRY_SIZE
        bx, by, entry_offset, length, crc = TABLE_ENTRY_STRUCT.unpack_from(data, offset)
        entries[(bx, by)] = BlockEntry(bx, by, entry_offset, length, crc)
    return entries


class CorrectionReader:
    def __init__(self, data: bytes):
        self.data = data
        self.header = parse_correction_header(data)
        self.entries = parse_block_table(data, self.header)

    @classmethod
    def from_path(cls, path: str | Path) -> "CorrectionReader":
        return cls(Path(path).read_bytes())

    @property
    def contract_kind(self) -> str:
        try:
            return CODE_TO_MAPPING_KIND[self.header.mapping_code]
        except KeyError as exc:
            raise CorrectionFormatError(
                f"unknown mapping code {self.header.mapping_code}"
            ) from exc

    def verify_binding(
        self,
        source_digest_hex: str | None = None,
        base_pixel_digest_hex: str | None = None,
        base_png_digest_hex: str | None = None,
    ) -> None:
        if source_digest_hex is not None and self.header.source_digest != digest_bytes(
            source_digest_hex
        ):
            raise DigestMismatch("correction source digest does not match archive manifest")
        if base_pixel_digest_hex is not None and self.header.base_pixel_digest != digest_bytes(
            base_pixel_digest_hex
        ):
            raise DigestMismatch(
                "correction is not bound to the actual decoded preview pixel digest"
            )
        if base_png_digest_hex is not None and self.header.base_png_digest != digest_bytes(
            base_png_digest_hex
        ):
            raise DigestMismatch("correction base PNG byte digest does not match preview file")

    def read_block(self, bx: int, by: int) -> BlockPayload:
        key = (bx, by)
        if key not in self.entries:
            raise CorrectionFormatError(f"correction block {key} does not exist")
        entry = self.entries[key]
        end = entry.offset + entry.length
        if entry.offset < 0 or end > len(self.data):
            raise CorrectionFormatError(f"correction block {key} is outside file")
        payload = self.data[entry.offset : end]
        return decode_block_payload(payload, key, expected_crc=entry.crc32)

    def all_block_keys(self) -> list[tuple[int, int]]:
        return sorted(self.entries)

    def verify_all_blocks(self) -> None:
        for key in self.all_block_keys():
            self.read_block(*key)


def decode_block_payload(
    payload: bytes, key: tuple[int, int], expected_crc: int | None = None
) -> BlockPayload:
    """Validate and decode one bounded correction chunk payload.

    Shared by the whole-file reader and the metered random-access residual
    reader so both paths apply identical CRC, header and codec rules.
    """
    if expected_crc is not None and zlib.crc32(payload) & 0xFFFFFFFF != expected_crc:
        raise CorrectionFormatError(f"CRC mismatch for correction block {key}")
    if len(payload) < PAYLOAD_HEADER_SIZE:
        raise CorrectionFormatError(f"truncated correction block header {key}")
    x, y, width, height, count, codec, _flags = PAYLOAD_HEADER_STRUCT.unpack_from(payload, 0)
    body = payload[PAYLOAD_HEADER_SIZE:]
    if codec == CODEC_ZIGZAG_VARINT:
        residual_data = body
    elif codec == CODEC_ZIGZAG_VARINT_ZLIB:
        try:
            residual_data = zlib.decompress(body)
        except zlib.error as exc:
            raise CorrectionFormatError(f"cannot decompress block {key} residuals: {exc}") from exc
    else:
        raise CorrectionFormatError(f"unsupported residual codec {codec}")
    deltas = decode_residuals(residual_data, count)
    return BlockPayload(
        rect=Rect(x, y, width, height),
        sample_count=count,
        codec=codec,
        deltas=deltas,
    )


def compose_block(
    reader: CorrectionReader,
    base_source: BaseSource,
    bx: int,
    by: int,
    contract: dict,
    base_grid: Grid,
    channel_order: str,
) -> BlockComposition:
    payload = reader.read_block(bx, by)
    rect = payload.rect
    base_region = base_grid.expanded_region(rect, reader.header.width, reader.header.height)
    base_tiles = base_grid.overlapping_tiles(rect)
    try:
        region_raster = base_source.read_region(base_region)
    except BaseBlockUnavailable as exc:
        return BlockComposition(
            bx=bx,
            by=by,
            rect=rect,
            base_region=base_region,
            base_tiles=base_tiles,
            status="unverifiable",
            error=str(exc),
            deltas=payload.deltas,
        )

    values = array("B" if reader.header.source_bit_depth == 8 else "H")
    channels = reader.header.channels
    for index, delta in enumerate(payload.deltas):
        pixel_in_block = index // channels
        channel = index % channels
        row = pixel_in_block // rect.width
        column = pixel_in_block % rect.width
        global_x = rect.x + column
        global_y = rect.y + row
        region_x = global_x - base_region.x
        region_y = global_y - base_region.y
        decoded_base = region_raster.sample(region_x, region_y, channel)
        base_in_source_domain = expand_base_sample(decoded_base, contract)
        reconstructed = base_in_source_domain + int(delta)
        maximum = (1 << reader.header.source_bit_depth) - 1
        if not 0 <= reconstructed <= maximum:
            raise ReconstructionRangeError(
                f"reconstructed sample ({global_x},{global_y},c={channel})={reconstructed} "
                f"outside [0,{maximum}]; base={decoded_base}, delta={delta}"
            )
        values.append(reconstructed)

    raster = Raster(
        width=rect.width,
        height=rect.height,
        channels=channels,
        bit_depth=reader.header.source_bit_depth,
        samples=values,
        channel_order=channel_order,
    )
    return BlockComposition(
        bx=bx,
        by=by,
        rect=rect,
        base_region=base_region,
        base_tiles=base_tiles,
        raster=raster,
        status="ok",
        deltas=payload.deltas,
    )


def reconstruct_raster(
    reader: CorrectionReader,
    preview: Raster,
    contract: dict,
    block_size: int,
    base_grid: Grid,
    channel_order: str,
) -> Raster:
    output = Raster(
        width=reader.header.width,
        height=reader.header.height,
        channels=reader.header.channels,
        bit_depth=reader.header.source_bit_depth,
        samples=array("B" if reader.header.source_bit_depth == 8 else "H",
                     [0] * (reader.header.width * reader.header.height * reader.header.channels)),
        channel_order=channel_order,
    )
    base_source = DecodedPreviewBase(preview)
    for bx, by in reader.all_block_keys():
        composition = compose_block(
            reader, base_source, bx, by, contract, base_grid, channel_order
        )
        if composition.status != "ok" or composition.raster is None:
            raise BaseBlockUnavailable(
                composition.error or f"block ({bx},{by}) is not verifiable",
                rect=composition.rect,
                base_tiles=composition.base_tiles,
            )
        output.paste(composition.raster, composition.rect.x, composition.rect.y)
    return output
