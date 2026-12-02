from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .correction import (
    CorrectionReader,
    DecodedPreviewBase,
    SelectiveMissingBaseSource,
    compose_block,
    build_correction,
    reconstruct_raster,
)
from .errors import ArchiveError, DigestMismatch
from .grid import Grid
from .png import read_png_bytes, read_png_file, write_png_bytes
from .preview import adapt_preview, create_tone_proxy, mapping_contract
from .raster import Raster


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def archive_size_summary(root: str | Path) -> dict[str, int]:
    root = Path(root)
    sizes = {path.name: path.stat().st_size for path in root.iterdir() if path.is_file()}
    preview_size = sizes.get("preview.png", 0)
    correction_size = sizes.get("correction.delta", 0)
    return {
        "preview_layer_bytes": preview_size,
        "correction_layer_bytes": correction_size,
        "two_layer_total_bytes": preview_size + correction_size,
        "proxy_bytes": sizes.get("tone_proxy.png", 0),
        "manifest_bytes": sizes.get("manifest.json", 0),
        "archive_directory_total_bytes": sum(sizes.values()),
    }


def _hex_pixels(raster: Raster, x: int, y: int) -> dict[str, Any]:
    samples = raster.pixel(x, y)
    return {
        "samples": samples,
        "hex": " ".join(f"{value:0{2 if raster.bit_depth == 8 else 4}X}" for value in samples),
        "canonical_bytes_hex": raster.canonical_bytes()[
            (y * raster.width + x) * raster.channels * (raster.bit_depth // 8) :
            (y * raster.width + x + 1) * raster.channels * (raster.bit_depth // 8)
        ].hex().upper(),
        "bit_depth": raster.bit_depth,
        "channel_order": raster.channel_order,
    }


@dataclass
class BuildResult:
    root: Path
    manifest: dict[str, Any]
    preview_decoded: Raster
    proxy_decoded: Raster | None
    correction_bytes: bytes


def build_archive(
    source: Raster,
    out_dir: str | Path,
    *,
    block_size: int = 16,
    base_tile_width: int = 24,
    base_tile_height: int = 24,
    include_proxy: bool = True,
    probe_points: list[dict[str, Any]] | None = None,
) -> BuildResult:
    root = Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)
    if block_size <= 0 or base_tile_width <= 0 or base_tile_height <= 0:
        raise ValueError("block and tile sizes must be positive")

    contract = mapping_contract(source, discard_low_bits=2)
    preview_adapted = adapt_preview(source, discard_low_bits=2)
    preview_png = write_png_bytes(preview_adapted)
    preview_decoded = read_png_bytes(preview_png)
    if preview_decoded.canonical_bytes() != preview_adapted.canonical_bytes():
        raise ArchiveError("PNG round-trip changed the adapted preview pixels")

    source_digest = source.pixel_digest()
    base_pixel_digest = preview_decoded.pixel_digest()
    base_png_digest = sha256_bytes(preview_png)
    base_grid = Grid(base_tile_width, base_tile_height, 0, 0)

    correction_bytes = build_correction(
        source=source,
        preview_decoded=preview_decoded,
        contract=contract,
        block_size=block_size,
        base_grid=base_grid,
        source_digest_hex=source_digest,
        base_pixel_digest_hex=base_pixel_digest,
        base_png_digest_hex=base_png_digest,
    )

    (root / "preview.png").write_bytes(preview_png)
    (root / "correction.delta").write_bytes(correction_bytes)

    proxy_decoded: Raster | None = None
    proxy_record: dict[str, Any] | None = None
    if include_proxy:
        proxy_raster = create_tone_proxy(source)
        proxy_png = write_png_bytes(proxy_raster)
        proxy_decoded = read_png_bytes(proxy_png)
        if proxy_decoded.canonical_bytes() != proxy_raster.canonical_bytes():
            raise ArchiveError("proxy PNG round-trip changed proxy pixels")
        (root / "tone_proxy.png").write_bytes(proxy_png)
        proxy_record = {
            "path": "tone_proxy.png",
            "role": "visual-tone-mapped-thumbnail-proxy-not-correction-base",
            "encoding": "standard PNG; lossless container around deterministic tone mapping",
            "width": proxy_decoded.width,
            "height": proxy_decoded.height,
            "channels": proxy_decoded.channels,
            "bit_depth": proxy_decoded.bit_depth,
            "channel_order": proxy_decoded.channel_order,
            "tone_map": "p=floor(source_reference*255/256); for unsigned 8-bit nonzero values p=v-1",
            "decode_contract": "Decode PNG as integer samples with sRGB intent and straight alpha; do not substitute this proxy for preview.png.",
            "digest_png": sha256_bytes(proxy_png),
            "digest_pixels": proxy_decoded.pixel_digest(),
            "bytes": len(proxy_png),
        }

    probe_records = []
    for point in probe_points or []:
        x, y = int(point["x"]), int(point["y"])
        if not (0 <= x < source.width and 0 <= y < source.height):
            raise ValueError(f"probe point ({x},{y}) is outside image")
        record = {
            **point,
            "source": source.pixel(x, y),
            "preview_decoded": preview_decoded.pixel(x, y),
        }
        if proxy_decoded is not None:
            record["proxy_decoded"] = proxy_decoded.pixel(x, y)
            record["proxy_minus_source"] = [
                proxy_decoded.sample(x, y, c) - source.sample(x, y, c)
                for c in range(source.channels)
            ]
        probe_records.append(record)

    preview_record = {
        "path": "preview.png",
        "role": "layer-1-independent-lossy-preview",
        "encoding": "standard PNG with sRGB chunk; PNG compression is lossless after deterministic lossy adaptation",
        "width": preview_decoded.width,
        "height": preview_decoded.height,
        "channels": preview_decoded.channels,
        "bit_depth": preview_decoded.bit_depth,
        "channel_order": preview_decoded.channel_order,
        "color_interpretation": "sRGB integer code values; no ICC or application color transform; RGB channels are encoded color, alpha is straight",
        "adaptation": contract["adaptation"],
        "decode_contract": "The decoded PNG integer samples are the unique base pixels for correction.delta.",
        "digest_png": base_png_digest,
        "digest_pixels": base_pixel_digest,
        "bytes": len(preview_png),
    }
    correction_record = {
        "path": "correction.delta",
        "role": "layer-2-block-residual-correction",
        "format": "DARCDEL1",
        "codec": "zigzag-signed-32-bit + unsigned-LEB128, with per-block zlib when smaller; per-block CRC32; whole-file SHA-256",
        "block_size": block_size,
        "base_grid": base_grid.to_dict(),
        "mapping": contract,
        "residual_contract": "delta = checked_delta(source_sample, expand_base_sample(decoded_preview_sample, mapping)); residual is never computed against a pre-encode intermediate image.",
        "block_count": CorrectionReader(correction_bytes).header.block_count,
        "digest_file": sha256_bytes(correction_bytes),
        "bytes": len(correction_bytes),
    }

    preview_size = (root / "preview.png").stat().st_size
    correction_size = (root / "correction.delta").stat().st_size
    proxy_size = (root / "tone_proxy.png").stat().st_size if proxy_record else 0
    source_raw_bytes = source.sample_count * (source.bit_depth // 8)
    statistics = {
        "preview_layer_bytes": preview_size,
        "correction_layer_bytes": correction_size,
        "two_layer_total_bytes": preview_size + correction_size,
        "proxy_bytes": proxy_size,
        "source_canonical_raw_bytes": source_raw_bytes,
        "two_layer_over_raw_ratio": round((preview_size + correction_size) / source_raw_bytes, 6),
    }

    manifest: dict[str, Any] = {
        "format": "dual-image-archive",
        "format_version": 1,
        "source": {
            "width": source.width,
            "height": source.height,
            "channels": source.channels,
            "bit_depth": source.bit_depth,
            "channel_order": source.channel_order,
            "color_space": source.color_space,
            "alpha_mode": source.alpha_mode,
            "supported_sample_range": [0, source.max_sample],
            "color_interpretation": "Exact integer raster; sRGB-encoded color samples and straight alpha unless another order is declared.",
            "source_digest": source_digest,
            "digest_algorithm": "sha256(canonical big-endian samples plus raster metadata)",
        },
        "layers": {
            "preview": preview_record,
            "correction": correction_record,
            "proxy": proxy_record,
        },
        "probe_points": probe_records,
        "statistics": statistics,
    }

    (root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    return BuildResult(root=root, manifest=manifest, preview_decoded=preview_decoded,
                       proxy_decoded=proxy_decoded, correction_bytes=correction_bytes)


class ArchiveSession:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        manifest_path = self.root / "manifest.json"
        if not manifest_path.is_file():
            raise ArchiveError(f"manifest.json not found in {self.root}")
        self.manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        layers = self.manifest["layers"]
        self.preview_path = self.root / layers["preview"]["path"]
        self.correction_path = self.root / layers["correction"]["path"]
        self.proxy_path = self.root / layers["proxy"]["path"] if layers.get("proxy") else None

        self.preview = read_png_file(self.preview_path)
        self.reader = CorrectionReader(self.correction_path.read_bytes())
        self.proxy = read_png_file(self.proxy_path) if self.proxy_path and self.proxy_path.is_file() else None

        correction_meta = layers["correction"]
        self.contract = correction_meta["mapping"]
        if self.contract.get("kind") != self.reader.contract_kind:
            raise DigestMismatch("manifest mapping and correction header mapping code disagree")
        grid_dict = correction_meta["base_grid"]
        self.base_grid = Grid(
            tile_width=int(grid_dict["tile_width"]),
            tile_height=int(grid_dict["tile_height"]),
            origin_x=int(grid_dict.get("origin_x", 0)),
            origin_y=int(grid_dict.get("origin_y", 0)),
        )
        self.block_size = int(correction_meta["block_size"])
        self.channel_order = self.manifest["source"]["channel_order"]
        self._reconstructed: Raster | None = None
        self._verification: dict[str, Any] | None = None

    @property
    def source_digest(self) -> str:
        return self.manifest["source"]["source_digest"]

    def check_binding(self) -> None:
        layers = self.manifest["layers"]
        preview_meta = layers["preview"]
        correction_meta = layers["correction"]

        actual_preview_file_digest = sha256_file(self.preview_path)
        if actual_preview_file_digest != preview_meta["digest_png"]:
            raise DigestMismatch(
                "preview.png byte digest differs from manifest; base image was replaced or modified"
            )
        actual_preview_pixel_digest = self.preview.pixel_digest()
        if actual_preview_pixel_digest != preview_meta["digest_pixels"]:
            raise DigestMismatch(
                "decoded preview pixel digest differs from correction binding"
            )

        actual_correction_digest = sha256_file(self.correction_path)
        if actual_correction_digest != correction_meta["digest_file"]:
            raise DigestMismatch("correction.delta byte digest differs from manifest")

        self.reader.verify_binding(
            source_digest_hex=self.source_digest,
            base_pixel_digest_hex=preview_meta["digest_pixels"],
            base_png_digest_hex=preview_meta["digest_png"],
        )
        self.reader.verify_all_blocks()

        if self.proxy is not None and layers.get("proxy"):
            proxy_meta = layers["proxy"]
            if sha256_file(self.proxy_path) != proxy_meta["digest_png"]:
                raise DigestMismatch("tone_proxy.png byte digest differs from manifest")
            if self.proxy.pixel_digest() != proxy_meta["digest_pixels"]:
                raise DigestMismatch("decoded tone proxy pixel digest differs from manifest")

    def verify(self, *, force: bool = False) -> dict[str, Any]:
        if self._verification is not None and not force:
            return self._verification
        errors: list[str] = []
        try:
            self.check_binding()
            reconstructed = self.reconstruct()
            if reconstructed.pixel_digest() != self.source_digest:
                errors.append("reconstructed source digest does not match bound source digest")
        except Exception as exc:  # verification report must collect mismatch reasons
            errors.append(f"{type(exc).__name__}: {exc}")
            reconstructed = None

        statistics = dict(self.manifest.get("statistics", {}))
        statistics.update(archive_size_summary(self.root))
        report = {
            "ok": not errors,
            "errors": errors,
            "source_digest": self.source_digest,
            "preview_pixel_digest": self.preview.pixel_digest(),
            "correction_blocks": self.reader.header.block_count,
            "reconstructed_digest": reconstructed.pixel_digest() if reconstructed else None,
            "statistics": statistics,
        }
        self._verification = report
        return report

    def reconstruct(self) -> Raster:
        self.check_binding()
        result = reconstruct_raster(
            reader=self.reader,
            preview=self.preview,
            contract=self.contract,
            block_size=self.block_size,
            base_grid=self.base_grid,
            channel_order=self.channel_order,
        )
        if result.pixel_digest() != self.source_digest:
            raise DigestMismatch("applied residuals do not recover the bound source digest")
        self._reconstructed = result
        return result

    def reconstructed_png_bytes(self) -> bytes:
        return write_png_bytes(self.reconstruct())

    def state(self) -> dict[str, Any]:
        report = self.verify()
        source_meta = self.manifest["source"]
        return {
            "format": self.manifest["format"],
            "format_version": self.manifest["format_version"],
            "root": str(self.root),
            "width": source_meta["width"],
            "height": source_meta["height"],
            "channels": source_meta["channels"],
            "bit_depth": source_meta["bit_depth"],
            "channel_order": self.channel_order,
            "supported_sample_range": source_meta["supported_sample_range"],
            "color_interpretation": source_meta["color_interpretation"],
            "block_size": self.block_size,
            "base_grid": self.base_grid.to_dict(),
            "probe_points": self.manifest.get("probe_points", []),
            "verification": report,
            "assets": {
                "preview": "/preview.png",
                "proxy": "/proxy.png" if self.proxy is not None else None,
                "reconstructed": "/reconstruct.png",
                "sample": "/api/sample",
                "verify": "/api/verify",
            },
            "statistics": report["statistics"],
        }

    def sample_comparison(self, x: int, y: int, *, simulate_missing_base: bool = False) -> dict[str, Any]:
        width, height = self.preview.width, self.preview.height
        if not (0 <= x < width and 0 <= y < height):
            raise ArchiveError(f"sample coordinate ({x},{y}) outside {width}x{height}")

        bx, by = x // self.block_size, y // self.block_size
        normal_composition = compose_block(
            self.reader,
            DecodedPreviewBase(self.preview),
            bx,
            by,
            self.contract,
            self.base_grid,
            self.channel_order,
        )
        if normal_composition.raster is None:
            raise ArchiveError("normal block composition failed")

        rect = normal_composition.rect
        local_x = x - rect.x
        local_y = y - rect.y
        pixel_index = local_y * rect.width + local_x
        channel_start = pixel_index * self.preview.channels
        block_residuals = normal_composition.deltas[
            channel_start : channel_start + self.preview.channels
        ]
        exact_samples = normal_composition.raster.pixel(local_x, local_y)

        full = self.reconstruct()
        full_samples = full.pixel(x, y)
        local_matches_full = exact_samples == full_samples

        preview_reading = _hex_pixels(self.preview, x, y)
        proxy_reading = _hex_pixels(self.proxy, x, y) if self.proxy is not None else None

        response: dict[str, Any] = {
            "x": x,
            "y": y,
            "block": {
                "correction": [bx, by],
                "correction_rect": rect.to_dict(),
                "base_region": normal_composition.base_region.to_dict()
                if normal_composition.base_region else None,
                "base_tiles": normal_composition.base_tiles,
                "status": "ok",
            },
            "readings": {
                "preview": preview_reading,
                "proxy": proxy_reading,
                "exact": {
                    **_hex_pixels(normal_composition.raster, local_x, local_y),
                    "coordinate_space": "local block composition",
                },
            },
            "residuals_in_source_domain": block_residuals,
            "differences": {
                "exact_minus_preview_expanded": [
                    exact_samples[c]
                    - self._preview_base_in_source_domain(x, y, c)
                    for c in range(self.preview.channels)
                ],
                "exact_minus_proxy": (
                    [exact_samples[c] - self.proxy.sample(x, y, c) for c in range(self.proxy.channels)]
                    if self.proxy is not None
                    else None
                ),
                "proxy_minus_preview": (
                    [self.proxy.sample(x, y, c) - self.preview.sample(x, y, c) for c in range(self.proxy.channels)]
                    if self.proxy is not None
                    else None
                ),
            },
            "local_composition_matches_full_reconstruction": local_matches_full,
            "binding": {
                "preview_pixel_digest": self.preview.pixel_digest(),
                "bound_preview_pixel_digest": self.manifest["layers"]["preview"]["digest_pixels"],
                "correction_base_binding": True,
            },
        }

        if simulate_missing_base:
            missing_tx, missing_ty = self.base_grid.tile_coordinates(x, y)
            faulty_source = SelectiveMissingBaseSource(
                self.preview,
                self.base_grid,
                missing_tiles={(missing_tx, missing_ty)},
            )
            faulty = compose_block(
                self.reader,
                faulty_source,
                bx,
                by,
                self.contract,
                self.base_grid,
                self.channel_order,
            )
            response["block"]["status"] = faulty.status
            response["block"]["error"] = faulty.error
            response["block"]["simulated_missing_base_tile"] = [missing_tx, missing_ty]
            response["readings"]["exact"] = None
            response["differences"]["exact_minus_preview_expanded"] = None
            response["local_composition_matches_full_reconstruction"] = None
            response["unverifiable_reason"] = (
                "Required base block is disconnected; correction residuals alone cannot recover this region."
            )
        return response

    def _preview_base_in_source_domain(self, x: int, y: int, channel: int) -> int:
        from .preview import expand_base_sample

        return expand_base_sample(self.preview.sample(x, y, channel), self.contract)


def verify_archive(root: str | Path) -> dict[str, Any]:
    return ArchiveSession(root).verify()
