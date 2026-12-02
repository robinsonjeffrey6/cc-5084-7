from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from dual_archive.archive import ArchiveSession, build_archive, verify_archive
from dual_archive.codec import decode_residuals, encode_residuals
from dual_archive.correction import (
    DecodedPreviewBase,
    SelectiveMissingBaseSource,
    compose_block,
)
from dual_archive.errors import DigestMismatch, ResidualOverflow
from dual_archive.fixtures import make_demo_raster, make_extended_raster, make_sharp_raster
from dual_archive.png import read_png_bytes, read_png_file, write_png_bytes, write_png_file
from dual_archive.raster import checked_delta, make_raster


class PngCodecTests(unittest.TestCase):
    def test_png_round_trip_8_and_16_bit_rgba(self) -> None:
        for bit_depth, values in (
            (8, [0, 1, 127, 128, 255, 254, 64, 200]),
            (16, [0, 1, 255, 256, 1000, 32767, 65534, 65535]),
        ):
            with self.subTest(bit_depth=bit_depth):
                raster = make_raster(2, 1, 4, bit_depth, values)
                data = write_png_bytes(raster)
                decoded = read_png_bytes(data)
                self.assertEqual(decoded.bit_depth, bit_depth)
                self.assertEqual(list(decoded.samples), values)
                self.assertEqual(decoded.pixel_digest(), raster.pixel_digest())

    def test_png_file_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "image.png"
            raster = make_raster(3, 2, 3, 8, [i % 256 for i in range(18)])
            write_png_file(path, raster)
            decoded = read_png_file(path)
            self.assertEqual(list(decoded.samples), list(raster.samples))


class ArchiveScenarioTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "archive"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def build_demo(self, **kwargs):
        source, probes = make_demo_raster()
        result = build_archive(
            source,
            self.root,
            block_size=kwargs.get("block_size", 16),
            base_tile_width=kwargs.get("base_tile_width", 24),
            base_tile_height=kwargs.get("base_tile_height", 24),
            probe_points=probes,
        )
        return source, probes, result

    def test_smooth_gradient_sharp_graphics_transparent_edges_bit_exact(self) -> None:
        source, probes, result = self.build_demo()
        report = verify_archive(self.root)
        self.assertTrue(report["ok"], report["errors"])

        session = ArchiveSession(self.root)
        restored = session.reconstruct()
        self.assertEqual(list(restored.samples), list(source.samples))
        self.assertEqual(restored.pixel_digest(), source.pixel_digest())

        names = sorted(path.name for path in self.root.iterdir() if path.is_file())
        self.assertEqual(names, ["correction.delta", "manifest.json", "preview.png", "tone_proxy.png"])
        manifest = json.loads((self.root / "manifest.json").read_text(encoding="utf-8"))
        self.assertNotIn("original", "".join(names).lower())
        self.assertGreater(manifest["statistics"]["correction_layer_bytes"], 0)
        self.assertEqual(
            manifest["statistics"]["two_layer_total_bytes"],
            manifest["statistics"]["preview_layer_bytes"]
            + manifest["statistics"]["correction_layer_bytes"],
        )

        for point in probes:
            x, y = point["x"], point["y"]
            self.assertGreater(source.sample(x, y, 3), 0)
            self.assertLess(source.sample(x, y, 3), 255)
            comparison = session.sample_comparison(x, y)
            self.assertEqual(comparison["readings"]["exact"]["samples"], source.pixel(x, y))
            self.assertEqual(
                comparison["differences"]["exact_minus_proxy"],
                [1, 1, 1, 1],
            )
            self.assertTrue(comparison["local_composition_matches_full_reconstruction"])

        self.assertEqual((47 // 16, 32 // 16), (2, 2))
        self.assertEqual((48 // 16, 32 // 16), (3, 2))
        self.assertEqual(
            session.sample_comparison(47, 32)["residuals_in_source_domain"],
            [0, 0, 0, 1],
        )
        self.assertEqual(
            session.sample_comparison(48, 32)["residuals_in_source_domain"],
            [0, 0, 2, 2],
        )
        self.assertEqual(
            result.manifest["probe_points"][0]["proxy_minus_source"],
            [-1, -1, -1, -1],
        )

    def test_misaligned_grids_expanded_region_local_composition_matches_full(self) -> None:
        source, _probes, _result = self.build_demo()
        session = ArchiveSession(self.root)
        full = session.reconstruct()
        saw_multi_base_region = False

        for bx, by in session.reader.all_block_keys():
            composition = compose_block(
                session.reader,
                DecodedPreviewBase(session.preview),
                bx,
                by,
                session.contract,
                session.base_grid,
                session.channel_order,
            )
            self.assertEqual(composition.status, "ok", composition.error)
            self.assertIsNotNone(composition.raster)
            self.assertTrue(composition.base_region.contains(composition.rect.x, composition.rect.y))
            if len(composition.base_tiles) > 1:
                saw_multi_base_region = True

            rect = composition.rect
            block_raster = composition.raster
            for y in range(rect.height):
                for x in range(rect.width):
                    for channel in range(source.channels):
                        self.assertEqual(
                            block_raster.sample(x, y, channel),
                            full.sample(rect.x + x, rect.y + y, channel),
                            f"block ({bx},{by}) local sample mismatch at {rect.x + x},{rect.y + y}",
                        )

        self.assertTrue(saw_multi_base_region, "24px base grid must straddle at least one 16px correction block")

    def test_sharp_graphic_residuals_restore_hard_edges(self) -> None:
        source = make_sharp_raster()
        build_archive(source, self.root, block_size=8, base_tile_width=16, base_tile_height=16)
        session = ArchiveSession(self.root)
        restored = session.reconstruct()
        self.assertEqual(list(restored.samples), list(source.samples))

        edge = session.sample_comparison(4, 4)
        self.assertEqual(edge["readings"]["preview"]["samples"], [252, 252, 252, 252])
        self.assertEqual(edge["residuals_in_source_domain"], [3, 3, 3, 3])
        self.assertEqual(edge["readings"]["exact"]["samples"], [255, 255, 255, 255])

        red_edge = session.sample_comparison(20, 20)
        self.assertEqual(red_edge["readings"]["exact"]["samples"], [255, 0, 0, 255])

        transparent_marker = session.sample_comparison(16, 16)
        self.assertEqual(transparent_marker["readings"]["exact"]["samples"], [0, 0, 255, 129])
        self.assertEqual(transparent_marker["readings"]["preview"]["samples"], [0, 0, 252, 128])
        self.assertEqual(transparent_marker["residuals_in_source_domain"], [0, 0, 3, 1])

    def test_replaced_base_preview_is_rejected(self) -> None:
        self.build_demo()
        shutil.copyfile(self.root / "tone_proxy.png", self.root / "preview.png")

        report = verify_archive(self.root)
        self.assertFalse(report["ok"])
        self.assertTrue(any("preview.png byte digest" in error for error in report["errors"]))

        session = ArchiveSession(self.root)
        with self.assertRaises(DigestMismatch):
            session.reconstruct()

    def test_wrong_correction_binding_and_tampered_correction_rejected(self) -> None:
        self.build_demo()
        other_root = self.root.parent / "other_archive"
        other_source = make_sharp_raster()
        build_archive(other_source, other_root)

        session_a = ArchiveSession(self.root)
        session_b = ArchiveSession(other_root)
        with self.assertRaises(DigestMismatch):
            session_b.reader.verify_binding(
                source_digest_hex=session_a.source_digest,
                base_pixel_digest_hex=session_a.preview.pixel_digest(),
                base_png_digest_hex=session_a.manifest["layers"]["preview"]["digest_png"],
            )

        correction_path = self.root / "correction.delta"
        data = bytearray(correction_path.read_bytes())
        data[-1] ^= 0xFF
        correction_path.write_bytes(data)
        report = verify_archive(self.root)
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("correction.delta byte digest" in error or "CRC" in error for error in report["errors"])
        )

    def test_disconnected_base_block_leaves_region_unverifiable(self) -> None:
        self.build_demo()
        session = ArchiveSession(self.root)
        missing_tile = {(2, 1)}  # base 24px tile containing probe B at (48,32)
        faulty_source = SelectiveMissingBaseSource(
            session.preview, session.base_grid, missing_tiles=missing_tile
        )
        blocked = compose_block(
            session.reader,
            faulty_source,
            3,
            2,
            session.contract,
            session.base_grid,
            session.channel_order,
        )
        self.assertEqual(blocked.status, "unverifiable")
        self.assertIsNone(blocked.raster)
        self.assertIn("disconnected", blocked.error or "")

        neighboring = compose_block(
            session.reader,
            DecodedPreviewBase(session.preview),
            2,
            2,
            session.contract,
            session.base_grid,
            session.channel_order,
        )
        self.assertEqual(neighboring.status, "ok")
        full = session.reconstruct()
        self.assertEqual(
            neighboring.raster.pixel(0, 0),
            full.pixel(neighboring.rect.x, neighboring.rect.y),
        )

        fault_sample = session.sample_comparison(48, 32, simulate_missing_base=True)
        self.assertEqual(fault_sample["block"]["status"], "unverifiable")
        self.assertIsNone(fault_sample["readings"]["exact"])
        self.assertIsNotNone(fault_sample["readings"]["proxy"])
        self.assertIsNotNone(fault_sample["readings"]["preview"])

    def test_uint16_extended_range_safe_residuals(self) -> None:
        source = make_extended_raster()
        build_archive(source, self.root, block_size=8, base_tile_width=16, base_tile_height=16)
        report = verify_archive(self.root)
        self.assertTrue(report["ok"], report["errors"])

        session = ArchiveSession(self.root)
        restored = session.reconstruct()
        self.assertEqual(list(restored.samples), list(source.samples))
        self.assertEqual(restored.sample(7, 0, 0), 65535)
        self.assertEqual(restored.sample(3, 0, 0), 256)

        encoded = encode_residuals([-65535, 0, 65535])
        self.assertEqual(decode_residuals(encoded, 3), [-65535, 0, 65535])
        self.assertEqual(checked_delta(65535, 0), 65535)
        with self.assertRaises(ResidualOverflow):
            checked_delta(1 << 31, 0)


if __name__ == "__main__":
    unittest.main()
