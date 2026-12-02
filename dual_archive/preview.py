from __future__ import annotations

from array import array

from .raster import Raster

MAPPING_U8_QUANTIZED = "u8-clear-low-bits-expand-identity"
MAPPING_U16_HIGH_BYTE = "u16-high-byte-expand-shift-left-8"
PROXY_TONE_MAP = "u8-scale-255-over-256-floor"


def mapping_contract(source: Raster, discard_low_bits: int = 2) -> dict:
    if source.bit_depth == 8:
        if not 0 <= discard_low_bits <= 7:
            raise ValueError("discard_low_bits must be between 0 and 7")
        return {
            "kind": MAPPING_U8_QUANTIZED,
            "source_bit_depth": 8,
            "preview_bit_depth": 8,
            "adaptation": f"clear_low_{discard_low_bits}_bits",
            "discard_low_bits": discard_low_bits,
            "formula": f"preview = source & (0xFF >> {discard_low_bits} << {discard_low_bits})",
            "expand": "identity",
            "residual_domain": "unsigned-8-bit-source-samples",
        }
    if source.bit_depth == 16:
        return {
            "kind": MAPPING_U16_HIGH_BYTE,
            "source_bit_depth": 16,
            "preview_bit_depth": 8,
            "adaptation": "take_high_byte",
            "formula": "preview = source >> 8",
            "expand": "base_in_source_domain = preview << 8",
            "residual_domain": "unsigned-16-bit-source-samples",
        }
    raise ValueError("unsupported source bit depth")


def adapt_preview(source: Raster, discard_low_bits: int = 2) -> Raster:
    contract = mapping_contract(source, discard_low_bits)
    out = array("B")
    if source.bit_depth == 8:
        mask = ((1 << (8 - discard_low_bits)) - 1) << discard_low_bits
        out.extend((int(value) & mask) for value in source.samples)
    else:
        out.extend((int(value) >> 8) for value in source.samples)

    return Raster(
        width=source.width,
        height=source.height,
        channels=source.channels,
        bit_depth=8,
        samples=out,
        color_space=source.color_space,
        alpha_mode=source.alpha_mode,
        channel_order=source.channel_order,
    )


def expand_base_sample(preview_value: int, contract: dict) -> int:
    preview_value = int(preview_value)
    if contract["kind"] == MAPPING_U8_QUANTIZED:
        return preview_value
    if contract["kind"] == MAPPING_U16_HIGH_BYTE:
        return preview_value << 8
    raise ValueError(f"unknown base mapping {contract['kind']!r}")


def tone_map_u8(value: int) -> int:
    return (int(value) * 255) // 256


def create_tone_proxy(source: Raster) -> Raster:
    out = array("B")
    if source.bit_depth == 8:
        out.extend(tone_map_u8(int(value)) for value in source.samples)
    elif source.bit_depth == 16:
        out.extend(tone_map_u8(int(value) >> 8) for value in source.samples)
    else:
        raise ValueError("unsupported source bit depth")

    return Raster(
        width=source.width,
        height=source.height,
        channels=source.channels,
        bit_depth=8,
        samples=out,
        color_space=source.color_space,
        alpha_mode=source.alpha_mode,
        channel_order=source.channel_order,
    )
