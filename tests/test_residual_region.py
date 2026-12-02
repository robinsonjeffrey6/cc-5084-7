from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from dual_archive.archive import ArchiveSession, build_archive, verify_archive
from dual_archive.cli import main as cli_main
from dual_archive.correction import HEADER_SIZE, TABLE_ENTRY_SIZE
from dual_archive.errors import CorrectionChunkMissing, RegionRequestError
from dual_archive.fixtures import make_demo_raster, make_extended_raster
from dual_archive.grid import Rect
from dual_archive.png import read_png_bytes, read_png_file
from dual_archive.residual import (
    ChunkDirectoryStore,
    ResidualArchive,
    normalize_key_list,
)
from dual_archive.spatial import ReadLedger, SpatialIndex, load_index_from_delta
from dual_archive.viewer import create_server

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

CROSS_RECT = (47, 32, 2, 1)
H_STRIP_RECT = (0, 30, 96, 1)
V_STRIP_RECT = (47, 0, 1, 64)
EXPANDING_WINDOWS = [
    (0, 0, 16, 16),
    (0, 0, 32, 32),
    (0, 0, 48, 48),
    (0, 0, 64, 48),
    (0, 0, 96, 64),
]


class ResidualRegionTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "archive"
        self.source, self.probes = make_demo_raster()
        build_archive(self.source, self.root, probe_points=self.probes)
        self.kernel = ResidualArchive(self.root)

    def tearDown(self) -> None:
        self.kernel.close()
        self.temp.cleanup()

    def assert_region_matches_source(self, read, rect) -> None:
        rect = Rect(*rect) if not isinstance(rect, Rect) else rect
        self.assertEqual(read.status, "exact", read.plan.to_dict())
        exact = read.exact_region
        self.assertEqual((exact.width, exact.height), (rect.width, rect.height))
        for y in range(rect.height):
            for x in range(rect.width):
                gx, gy = rect.x + x, rect.y + y
                self.assertEqual(
                    list(exact.pixel(x, y)),
                    list(self.source.pixel(gx, gy)),
                    f"exact_region mismatch at ({gx},{gy})",
                )
        for patch in read.patches:
            pr = patch.intersection
            for y in range(pr.height):
                for x in range(pr.width):
                    gx, gy = pr.x + x, pr.y + y
                    self.assertEqual(
                        list(patch.raster.pixel(x, y)),
                        list(self.source.pixel(gx, gy)),
                        f"patch {patch.key} mismatch at ({gx},{gy})",
                    )

    def decode_overlay(self, data: dict):
        raw = base64.b64decode(data["overlay_png_base64"])
        self.assertTrue(raw.startswith(PNG_SIGNATURE))
        return read_png_bytes(raw)


class SpatialIndexTests(ResidualRegionTestBase):
    def test_index_build_reads_only_header_and_table(self) -> None:
        ledger = ReadLedger()
        index, bytes_read = load_index_from_delta(self.root / "correction.delta", ledger)
        expected = HEADER_SIZE + 24 * TABLE_ENTRY_SIZE
        self.assertEqual(expected, 728)
        self.assertEqual(bytes_read, expected)
        self.assertEqual(ledger.total_bytes, expected)
        self.assertEqual(ledger.payload_bytes, 0)
        self.assertEqual(
            {item.purpose for item in ledger.ranges},
            {"correction-header", "block-table"},
        )
        self.assertEqual(index.block_count, 24)
        self.assertEqual((index.columns, index.rows), (6, 4))

    def test_serialized_index_is_bounded_and_round_trips(self) -> None:
        raw = self.kernel.index.serialize()
        self.assertEqual(len(raw), 42 + 24 * 24)  # 42-byte header + 24 records
        self.assertEqual(len(raw), 618)
        restored = SpatialIndex.from_bytes(raw)
        self.assertEqual(restored.serialize(), raw)
        self.assertEqual(restored.to_dict()["entries"], self.kernel.index.to_dict()["entries"])

        path = self.kernel.materialize_index()
        self.assertEqual(path, self.root / "residual" / "spatial_index.idx")
        self.assertEqual(path.read_bytes(), raw)
        reread = SpatialIndex.read_file(path)
        self.assertEqual(reread.block_count, 24)
        self.assertEqual(reread.serialize(), raw)

    def test_rect_to_block_keys_for_mandated_shapes(self) -> None:
        index = self.kernel.index
        self.assertEqual(index.keys_for_rect(Rect(*CROSS_RECT)), [(2, 2), (3, 2)])
        self.assertEqual(
            index.keys_for_rect(Rect(*H_STRIP_RECT)),
            [(bx, 1) for bx in range(6)],
        )
        self.assertEqual(
            index.keys_for_rect(Rect(*V_STRIP_RECT)),
            [(2, by) for by in range(4)],
        )
        expected_counts = [1, 4, 9, 12, 24]
        actual = [len(index.keys_for_rect(Rect(*rect))) for rect in EXPANDING_WINDOWS]
        self.assertEqual(actual, expected_counts)

    def test_fresh_kernel_never_pre_reads_payloads(self) -> None:
        fresh = ResidualArchive(self.root)
        try:
            self.assertEqual(fresh.store.kind, "delta-stream")
            self.assertEqual(fresh.store.index_ledger.total_bytes, 728)
            self.assertEqual(fresh.store.index_ledger.payload_bytes, 0)
            self.assertEqual(fresh.store.index_ledger.block_keys_read, [])
            file_size = (self.root / "correction.delta").stat().st_size
            self.assertGreater(file_size, 728)
        finally:
            fresh.close()

    def test_index_summary_reports_size_and_cost(self) -> None:
        summary = self.kernel.index_summary()
        self.assertEqual(summary["store_kind"], "delta-stream")
        self.assertEqual(summary["index"]["index_bytes"], 618)
        self.assertEqual(summary["cost"]["index_load_bytes"], 728)
        self.assertEqual(summary["cost"]["index_bytes"], 618)
        self.assertEqual(summary["cost"]["correction_file_bytes"],
                         (self.root / "correction.delta").stat().st_size)


class RegionAccuracyAndReadRangeTests(ResidualRegionTestBase):
    def test_cross_block_selection_is_bit_exact_with_bounded_ranges(self) -> None:
        ledger = ReadLedger()
        read = self.kernel.read_region(CROSS_RECT, ledger=ledger)
        self.assert_region_matches_source(read, Rect(*CROSS_RECT))

        self.assertEqual(read.status, "exact")
        self.assertEqual(ledger.block_keys_read, [(2, 2), (3, 2)])
        expected_payload = sum(
            self.kernel.index.entries[key].length for key in ((2, 2), (3, 2))
        )
        self.assertEqual(expected_payload, 155)  # 84 B block (2,2) + 71 B block (3,2)
        self.assertEqual(ledger.payload_bytes, expected_payload)
        self.assertEqual(len(ledger.ranges), 2)
        self.assertTrue(all(item.purpose == "chunk-payload" for item in ledger.ranges))

        data = read.to_dict()
        self.assertEqual(data["coverage"], {
            "pixels_total": 2, "pixels_exact": 2, "pixels_waiting": 0,
            "blocks_required": 2, "blocks_exact": 2, "blocks_waiting": 0,
        })
        fraction = data["ledger"]["fraction_of_correction_file_read"]
        self.assertIsNotNone(fraction)
        self.assertLess(fraction, 0.1)
        overlay = self.decode_overlay(data)
        self.assertEqual((overlay.width, overlay.height), (2, 1))
        self.assertEqual(list(overlay.pixel(0, 0)), list(self.source.pixel(47, 32)))
        self.assertEqual(list(overlay.pixel(1, 0)), list(self.source.pixel(48, 32)))

    def test_horizontal_narrow_strip_reads_exactly_one_block_row(self) -> None:
        ledger = ReadLedger()
        read = self.kernel.read_region(H_STRIP_RECT, ledger=ledger)
        self.assert_region_matches_source(read, Rect(*H_STRIP_RECT))
        self.assertEqual(ledger.block_keys_read, [(bx, 1) for bx in range(6)])
        self.assertEqual(len(ledger.ranges), 6)
        expected = sum(self.kernel.index.entries[(bx, 1)].length for bx in range(6))
        self.assertEqual(ledger.payload_bytes, expected)
        self.assertEqual(expected, 875)
        data = read.to_dict()
        self.assertEqual(data["coverage"]["pixels_exact"], 96)
        self.assertEqual(data["coverage"]["blocks_exact"], 6)

    def test_vertical_narrow_strip_reads_exactly_one_block_column(self) -> None:
        ledger = ReadLedger()
        read = self.kernel.read_region(V_STRIP_RECT, ledger=ledger)
        self.assert_region_matches_source(read, Rect(*V_STRIP_RECT))
        self.assertEqual(ledger.block_keys_read, [(2, by) for by in range(4)])
        self.assertEqual(len(ledger.ranges), 4)
        expected = sum(self.kernel.index.entries[(2, by)].length for by in range(4))
        self.assertEqual(ledger.payload_bytes, expected)
        data = read.to_dict()
        self.assertEqual(data["coverage"]["pixels_exact"], 64)
        self.assertEqual(data["coverage"]["blocks_exact"], 4)

    def test_progressively_expanding_windows_stay_exact_and_grow_reads(self) -> None:
        previous_bytes = 0
        previous_blocks = 0
        for rect in EXPANDING_WINDOWS:
            with self.subTest(rect=rect):
                ledger = ReadLedger()
                read = self.kernel.read_region(rect, ledger=ledger)
                self.assert_region_matches_source(read, Rect(*rect))
                self.assertEqual(read.status, "exact")
                self.assertGreaterEqual(ledger.total_bytes, previous_bytes)
                self.assertGreaterEqual(len(ledger.block_keys_read), previous_blocks)
                previous_bytes = ledger.total_bytes
                previous_blocks = len(ledger.block_keys_read)
        full_ledger = ReadLedger()
        full_read = self.kernel.read_region((0, 0, 96, 64), ledger=full_ledger)
        self.assertEqual(len(full_ledger.block_keys_read), 24)
        all_payload = sum(entry.length for entry in self.kernel.index.entries.values())
        self.assertEqual(full_ledger.payload_bytes, all_payload)
        # The whole stream's payloads are read only for the whole-image selection;
        # header + table (728 B) are never part of a region ledger.
        self.assertEqual(full_ledger.total_bytes, all_payload)

    def test_local_patches_match_legacy_full_reconstruction(self) -> None:
        session = ArchiveSession(self.root)
        full = session.reconstruct()
        self.assertEqual(list(full.samples), list(self.source.samples))
        for rect in (CROSS_RECT, H_STRIP_RECT, V_STRIP_RECT, (13, 7, 37, 29)):
            read = self.kernel.read_region(rect)
            self.assert_region_matches_source(read, Rect(*rect))
            for y in range(rect[3]):
                for x in range(rect[2]):
                    gx, gy = rect[0] + x, rect[1] + y
                    self.assertEqual(
                        list(read.exact_region.pixel(x, y)),
                        list(full.pixel(gx, gy)),
                        f"kernel vs legacy reconstruction differ at ({gx},{gy})",
                    )

    def test_boundary_pixels_and_alpha_are_exact(self) -> None:
        # Probe A/B at (47,32)/(48,32) are deliberately overwritten semi-transparent
        # special pixels straddling correction blocks (2,2) and (3,2).
        read_a = self.kernel.read_region((47, 32, 1, 1))
        self.assertEqual(list(read_a.exact_region.pixel(0, 0)), [12, 200, 80, 137])
        self.assertEqual(list(self.source.pixel(47, 32)), [12, 200, 80, 137])
        read_b = self.kernel.read_region((48, 32, 1, 1))
        self.assertEqual(list(read_b.exact_region.pixel(0, 0)), [24, 180, 90, 138])
        self.assertEqual(list(self.source.pixel(48, 32)), [24, 180, 90, 138])
        self.assertTrue(0 < self.source.sample(48, 32, 3) < 255)
        edge = self.kernel.read_region((95, 63, 1, 1))
        self.assertEqual(
            list(edge.exact_region.pixel(0, 0)), list(self.source.pixel(95, 63))
        )


class DependencyClassificationTests(ResidualRegionTestBase):
    def test_forced_missing_chunk_classifies_partial_and_skips_its_range(self) -> None:
        ledger = ReadLedger()
        read = self.kernel.read_region(CROSS_RECT, missing_blocks=[[3, 2]], ledger=ledger)
        self.assertEqual(read.status, "partial")
        self.assertEqual(read.coverage(), {
            "pixels_total": 2, "pixels_exact": 1, "pixels_waiting": 1,
            "blocks_required": 2, "blocks_exact": 1, "blocks_waiting": 1,
        })
        self.assertEqual(read.plan.waiting_rects, [Rect(48, 32, 1, 1)])
        self.assertEqual(read.plan.recoverable_rects, [Rect(47, 32, 1, 1)])
        statuses = {block.key: block.status for block in read.plan.blocks}
        self.assertEqual(statuses, {(2, 2): "ready", (3, 2): "missing_chunk"})
        missing_block = next(b for b in read.plan.blocks if b.key == (3, 2))
        self.assertIn("deliberately unavailable", missing_block.reason)

        self.assertEqual(ledger.block_keys_read, [(2, 2)])
        self.assertEqual(ledger.total_bytes, 84)
        self.assertFalse(any(item.key == (3, 2) for item in ledger.ranges))

        # The blocked pixel stays transparent in the overlay: never faked.
        self.assertEqual(list(read.overlay.pixel(0, 0)), [12, 200, 80, 137])
        self.assertEqual(list(read.overlay.pixel(1, 0)), [0, 0, 0, 0])
        data = read.to_dict()
        overlay = self.decode_overlay(data)
        self.assertEqual(overlay.sample(0, 0, 3), 137)
        self.assertEqual(overlay.sample(1, 0, 3), 0)
        self.assertEqual(data["waiting_rects"], [{"x": 48, "y": 32, "width": 1, "height": 1}])
        self.assertIn("missing_chunk", {b["status"] for b in data["blocks"]})

    def test_region_fully_inside_missing_chunk_must_wait(self) -> None:
        read = self.kernel.read_region((48, 32, 1, 1), missing_blocks="3,2")
        self.assertEqual(read.status, "waiting")
        self.assertEqual(read.patches, [])
        self.assertEqual(read.coverage()["pixels_exact"], 0)
        self.assertEqual(list(read.overlay.pixel(0, 0)), [0, 0, 0, 0])
        plan = self.kernel.plan_rect((48, 32, 1, 1), missing_blocks=["3,2"])
        self.assertFalse(plan.fully_recoverable)
        self.assertEqual(plan.overall_status, "waiting")

    def test_missing_base_tile_classifies_missing_base(self) -> None:
        ledger = ReadLedger()
        read = self.kernel.read_region(
            CROSS_RECT, missing_base_tiles=[(2, 1)], ledger=ledger
        )
        statuses = {block.key: block.status for block in read.plan.blocks}
        self.assertEqual(statuses, {(2, 2): "ready", (3, 2): "missing_base"})
        self.assertEqual(read.status, "partial")
        self.assertEqual(read.plan.waiting_rects, [Rect(48, 32, 1, 1)])
        self.assertEqual(ledger.block_keys_read, [(2, 2)])
        blocked = next(b for b in read.plan.blocks if b.key == (3, 2))
        self.assertIn("(2, 1)", blocked.reason)

        waiting_only = self.kernel.read_region(
            (48, 32, 1, 1), missing_base_tiles=["2,1"]
        )
        self.assertEqual(waiting_only.status, "waiting")
        self.assertEqual(waiting_only.patches, [])

    def test_prefetch_neighbor_chunks_are_tagged_and_metered(self) -> None:
        plain = self.kernel.read_region(CROSS_RECT)
        self.assertEqual(plain.prefetched, [])
        self.assertEqual(plain.ledger.block_keys_read, [(2, 2), (3, 2)])

        ledger = ReadLedger()
        read = self.kernel.read_region(
            CROSS_RECT, prefetch_neighbors=True, prefetch_radius=1, ledger=ledger
        )
        self.assertEqual(read.status, "exact")
        self.assertEqual(len(read.prefetched), 10)
        prefetch_keys = {tuple(item["block"]) for item in read.prefetched}
        self.assertEqual(
            prefetch_keys,
            {
                (1, 1), (2, 1), (3, 1), (4, 1),
                (1, 2), (4, 2),
                (1, 3), (2, 3), (3, 3), (4, 3),
            },
        )
        self.assertIn("prefetch-chunk-payload", ledger.bytes_by_purpose())
        self.assertIn("chunk-payload", ledger.bytes_by_purpose())
        self.assertEqual(len(ledger.block_keys_read), 12)
        plan_dict = read.plan.to_dict()
        self.assertEqual(len(plan_dict["prefetch_blocks"]), 10)
        self.assertTrue(all(block["prefetch"] for block in plan_dict["prefetch_blocks"]))
        file_size = (self.root / "correction.delta").stat().st_size
        self.assertLess(ledger.total_bytes, file_size)

    def test_physical_chunk_directory_with_deleted_file_is_detected_at_disk(self) -> None:
        export = self.kernel.export_chunk_directory()
        self.assertEqual(export["chunk_count"], 24)
        self.assertEqual(export["index_bytes"], 618)
        chunk_dir = self.root / "residual" / "chunks"
        self.assertTrue((chunk_dir / "3_2.darc").is_file())
        self.assertTrue((self.root / "residual" / "spatial_index.idx").is_file())

        (chunk_dir / "3_2.darc").unlink()
        directory_kernel = ResidualArchive(self.root)
        try:
            self.assertIsInstance(directory_kernel.store, ChunkDirectoryStore)
            self.assertFalse(directory_kernel.store.has_chunk((3, 2)))

            with self.assertRaises(CorrectionChunkMissing):
                directory_kernel.store.load_payload((3, 2), ReadLedger())

            read = directory_kernel.read_region(CROSS_RECT)
            self.assertEqual(read.status, "partial")
            self.assertEqual(read.plan.waiting_rects, [Rect(48, 32, 1, 1)])
            self.assertEqual(read.ledger.block_keys_read, [(2, 2)])
            self.assertTrue(
                all(item.purpose == "chunk-file" for item in read.ledger.ranges)
            )
            self.assertEqual(list(read.overlay.pixel(1, 0)), [0, 0, 0, 0])

            waiting = directory_kernel.read_region((48, 32, 1, 1))
            self.assertEqual(waiting.status, "waiting")
            self.assertEqual(waiting.patches, [])
        finally:
            directory_kernel.close()


class PersistedRequestTests(ResidualRegionTestBase):
    def test_save_open_verify_partial_request_with_independent_context(self) -> None:
        saved = self.kernel.save_request(
            "跨块缺块测试", CROSS_RECT, {"missing_blocks": [[3, 2]]}
        )
        record = saved["request"]
        request_id = record["id"]
        self.assertTrue(request_id.startswith("req_"))
        self.assertEqual(record["params"]["missing_blocks"], [(3, 2)])
        self.assertTrue((self.root / "region_project.json").is_file())
        context_path = self.root / "region_context" / f"{request_id}.json"
        self.assertTrue(context_path.is_file())
        context = json.loads(context_path.read_text(encoding="utf-8"))
        self.assertEqual(context["format"], "dual-archive-region-context-v1")
        self.assertEqual(len(context["patches"]), 1)
        self.assertEqual(context["patches"][0]["block"], [2, 2])
        self.assertIn("canonical_hex", context["patches"][0])

        opened = self.kernel.open_request(request_id)
        self.assertTrue(opened["context_verified"], opened["mismatches"])
        self.assertEqual(opened["mismatches"], [])
        self.assertEqual(opened["result"].status, "partial")
        self.assertEqual(opened["result"].coverage()["pixels_exact"], 1)

        records = self.kernel.list_requests()
        self.assertEqual([item["id"] for item in records], [request_id])

        self.kernel.delete_request(request_id)
        self.assertFalse(context_path.exists())
        self.assertEqual(self.kernel.list_requests(), [])
        with self.assertRaises(RegionRequestError):
            self.kernel.open_request(request_id)

    def test_save_open_verify_exact_strip_request(self) -> None:
        saved = self.kernel.save_request("水平窄条", H_STRIP_RECT)
        request_id = saved["request"]["id"]
        opened = self.kernel.open_request(request_id)
        self.assertTrue(opened["context_verified"], opened["mismatches"])
        self.assertEqual(opened["result"].status, "exact")
        digest = opened["result"].exact_region.pixel_digest()
        self.assertEqual(saved["result"].exact_region.pixel_digest(), digest)
        payload = opened["result"].to_dict(include_hex=True)
        self.assertEqual(len(payload["patches"]), 6)
        self.assertTrue(all(patch["canonical_hex"] for patch in payload["patches"]))

    def test_invalid_rects_and_keys_are_rejected(self) -> None:
        for bad_rect in (
            (-1, 0, 2, 1),
            (0, -1, 2, 1),
            (0, 0, 0, 1),
            (0, 0, 1, 0),
            (0, 0, 97, 1),
            (0, 0, 96, 65),
            (96, 0, 1, 1),
            (0, 64, 1, 1),
        ):
            with self.subTest(bad_rect=bad_rect):
                with self.assertRaises(RegionRequestError):
                    self.kernel.read_region(bad_rect)
        with self.assertRaises(RegionRequestError):
            normalize_key_list(["3,2,1"])
        with self.assertRaises(RegionRequestError):
            self.kernel.save_request("bad", (0, 0, 1, 1), {"missing_blocks": ["nope"]})
        with self.assertRaises(RegionRequestError):
            self.kernel.open_request("req_does_not_exist")

    def test_legacy_whole_image_path_still_works_with_region_artifacts(self) -> None:
        self.kernel.save_request("保留旧路径", (0, 0, 16, 16))
        self.kernel.materialize_index()
        report = verify_archive(self.root)
        self.assertTrue(report["ok"], report["errors"])

        session = ArchiveSession(self.root)
        restored = session.reconstruct()
        self.assertEqual(list(restored.samples), list(self.source.samples))
        preview = read_png_file(self.root / "preview.png")
        self.assertEqual((preview.width, preview.height), (96, 64))
        self.assertTrue((self.root / "region_project.json").is_file())
        self.assertTrue((self.root / "residual" / "spatial_index.idx").is_file())


class RegionHttpApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.archive = Path(self.temp.name) / "archive"
        source, probes = make_demo_raster()
        build_archive(source, self.archive, probe_points=probes)
        self.server = create_server(self.archive, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temp.cleanup()

    def _url(self, route: str, query: dict | None = None) -> str:
        base = f"http://127.0.0.1:{self.port}{route}"
        if query:
            return f"{base}?{urllib.parse.urlencode(query)}"
        return base

    def get_json(self, route: str, query: dict | None = None):
        with urllib.request.urlopen(self._url(route, query), timeout=10) as response:
            self.assertEqual(response.status, 200)
            return json.loads(response.read().decode("utf-8"))

    def post_json(self, route: str, payload: dict):
        request = urllib.request.Request(
            self._url(route),
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            self.assertEqual(response.status, 200)
            return json.loads(response.read().decode("utf-8"))

    def post_expect_400(self, route: str, payload: dict) -> dict:
        request = urllib.request.Request(
            self._url(route),
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(request, timeout=10)
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)
            return json.loads(exc.read().decode("utf-8"))
        self.fail("expected HTTP 400")

    def test_index_and_fresh_request_list(self) -> None:
        index_data = self.get_json("/api/residual/index")
        self.assertEqual(index_data["index"]["block_count"], 24)
        self.assertEqual(index_data["index"]["index_bytes"], 618)
        self.assertEqual(index_data["cost"]["index_load_bytes"], 728)
        requests_data = self.get_json("/api/region/requests")
        self.assertEqual(requests_data["requests"], [])

    def test_post_region_read_cross_block_with_missing(self) -> None:
        data = self.post_json("/api/region/read", {
            "rect": {"x": 47, "y": 32, "width": 2, "height": 1},
            "missing_blocks": [[3, 2]],
        })
        self.assertEqual(data["status"], "partial")
        self.assertEqual(data["coverage"]["pixels_exact"], 1)
        self.assertEqual(data["waiting_rects"], [{"x": 48, "y": 32, "width": 1, "height": 1}])
        self.assertEqual(data["ledger"]["blocks_read"], [[2, 2]])
        overlay = base64.b64decode(data["overlay_png_base64"])
        self.assertTrue(overlay.startswith(PNG_SIGNATURE))
        decoded = read_png_bytes(overlay)
        self.assertEqual(decoded.sample(1, 0, 3), 0)

    def test_get_region_read_strip_query(self) -> None:
        data = self.get_json("/api/region/read", {"rect": "0,30,96,1"})
        self.assertEqual(data["status"], "exact")
        self.assertEqual(data["coverage"]["pixels_exact"], 96)
        self.assertEqual(data["ledger"]["range_count"], 6)

    def test_array_rect_accepted_by_read_and_save(self) -> None:
        data = self.post_json("/api/region/read", {"rect": [0, 30, 96, 1]})
        self.assertEqual(data["status"], "exact")
        self.assertEqual(data["coverage"]["pixels_exact"], 96)
        saved = self.post_json("/api/region/save", {"name": "数组矩形请求", "rect": [47, 32, 2, 1]})
        self.assertTrue(saved["request"]["id"].startswith("req_"))
        self.assertEqual(saved["result"]["status"], "exact")

    def test_plan_endpoint_classifies_dependencies(self) -> None:
        plan = self.post_json("/api/region/plan", {
            "x": 47, "y": 32, "width": 2, "height": 1,
            "missing_blocks": "3,2",
        })["plan"]
        self.assertEqual(plan["status"], "partial")
        self.assertEqual([block["block"] for block in plan["blocks"]], [[2, 2], [3, 2]])
        self.assertEqual(plan["blocks"][1]["status"], "missing_chunk")

    def test_save_open_list_delete_over_http(self) -> None:
        saved = self.post_json("/api/region/save", {
            "name": "HTTP 保存请求",
            "rect": {"x": 47, "y": 32, "width": 2, "height": 1},
            "params": {"missing_blocks": [[3, 2]]},
        })
        request_id = saved["request"]["id"]
        self.assertTrue(request_id.startswith("req_"))

        opened = self.get_json("/api/region/open", {"id": request_id})
        self.assertTrue(opened["context_verified"], opened["mismatches"])
        self.assertEqual(opened["result"]["status"], "partial")

        listed = self.get_json("/api/region/requests")
        self.assertEqual([item["id"] for item in listed["requests"]], [request_id])

        deleted = self.post_json("/api/region/delete", {"id": request_id})
        self.assertEqual(deleted["deleted"], request_id)
        listed_after = self.get_json("/api/region/requests")
        self.assertEqual(listed_after["requests"], [])

    def test_bad_rect_returns_400_with_kernel_error(self) -> None:
        error = self.post_expect_400("/api/region/read", {
            "rect": {"x": 0, "y": 0, "width": 999, "height": 1},
        })
        self.assertFalse(error["ok"])
        self.assertEqual(error["error_type"], "RegionRequestError")

    def test_legacy_sample_and_reconstruct_routes_still_coexist(self) -> None:
        state = self.get_json("/api/state")
        self.assertTrue(state["verification"]["ok"])
        sample = self.get_json("/api/sample", {"x": 47, "y": 32})
        self.assertEqual(sample["readings"]["exact"]["samples"], [12, 200, 80, 137])
        with urllib.request.urlopen(self._url("/reconstruct.png"), timeout=10) as response:
            png = response.read()
        self.assertTrue(png.startswith(PNG_SIGNATURE))
        decoded = read_png_bytes(png)
        source, _ = make_demo_raster()
        self.assertEqual(list(decoded.samples), list(source.samples))

    def test_viewer_wires_region_kernel_into_compression_window(self) -> None:
        html = urllib.request.urlopen(self._url("/"), timeout=10).read().decode("utf-8")
        self.assertIn("双层图像归档查看器", html)
        self.assertIn("残差归档", html)
        self.assertIn('id="regionCard"', html)
        self.assertIn('id="missingBlockInput"', html)
        self.assertIn('id="saveRegionBtn"', html)
        js = urllib.request.urlopen(self._url("/viewer.js"), timeout=10).read().decode("utf-8")
        for marker in (
            "/api/region/read",
            "/api/region/save",
            "/api/region/open",
            "restoreRegion",
            "renderRegionReport",
            "drawWaitingRect",
            "pointerdown",
            "dataset.zoom",
        ):
            self.assertIn(marker, js, f"viewer.js missing wiring marker {marker}")


class Uint16RegionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "archive"
        self.source = make_extended_raster()
        build_archive(
            self.source, self.root,
            block_size=8, base_tile_width=16, base_tile_height=16,
        )
        self.kernel = ResidualArchive(self.root)

    def tearDown(self) -> None:
        self.kernel.close()
        self.temp.cleanup()

    def test_u16_region_keeps_full_depth_and_overlay_uses_shifted_preview_space(self) -> None:
        read = self.kernel.read_region((0, 0, 16, 8))
        self.assertEqual(read.status, "exact", read.plan.to_dict())
        self.assertEqual(read.exact_region.bit_depth, 16)
        self.assertEqual(list(read.exact_region.pixel(7, 0)), list(self.source.pixel(7, 0)))
        self.assertEqual(read.exact_region.sample(7, 0, 0), 65535)
        self.assertEqual(read.exact_region.sample(3, 0, 0), 256)
        self.assertEqual(list(read.exact_region.samples), list(self.source.samples))
        # The canvas overlay is RGBA8: u16 exact samples are quantized by >>8,
        # never composed against a differently-sized preview.
        self.assertEqual(read.overlay.bit_depth, 8)
        self.assertEqual(read.overlay.sample(7, 0, 0), 255)
        self.assertEqual(read.overlay.sample(3, 0, 0), 1)
        data = read.to_dict(include_hex=True)
        self.assertEqual(data["overlay"]["source_bit_depth"], 16)
        self.assertTrue(data["exact_canonical_hex"])


class CliRegionCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "archive"
        source, probes = make_demo_raster()
        build_archive(source, self.root, probe_points=probes)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_cli(self, argv: list[str]):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            rc = cli_main(argv)
        return rc, buffer.getvalue()

    def test_index_command_json_and_write(self) -> None:
        rc, output = self.run_cli(["index", str(self.root), "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(output)
        self.assertEqual(data["index"]["block_count"], 24)
        self.assertEqual(data["index"]["index_bytes"], 618)

        rc, output = self.run_cli(["index", str(self.root), "--write"])
        self.assertEqual(rc, 0)
        self.assertIn("sidecar written", output)
        self.assertTrue((self.root / "residual" / "spatial_index.idx").is_file())

    def test_region_read_command_with_missing_and_overlay(self) -> None:
        overlay_path = Path(self.temp.name) / "overlay.png"
        rc, output = self.run_cli([
            "region-read", str(self.root),
            "--rect", "47,32,2,1",
            "--missing", "3,2",
            "--out", str(overlay_path),
            "--json",
        ])
        self.assertEqual(rc, 0, output)
        data = json.loads(output)
        self.assertEqual(data["status"], "partial")
        self.assertEqual(data["coverage"]["pixels_exact"], 1)
        self.assertTrue(overlay_path.is_file())
        self.assertTrue(overlay_path.read_bytes().startswith(PNG_SIGNATURE))
        decoded = read_png_bytes(overlay_path.read_bytes())
        self.assertEqual(decoded.sample(1, 0, 3), 0)

    def test_region_read_human_output_reports_ranges(self) -> None:
        rc, output = self.run_cli([
            "region-read", str(self.root), "--rect", "0,30,96,1",
        ])
        self.assertEqual(rc, 0, output)
        self.assertIn("status=exact", output)
        self.assertIn("6 ranges · 875 bytes", output)
        self.assertIn("(0, 1)", output)

    def test_chunk_export_command(self) -> None:
        dest = Path(self.temp.name) / "chunks"
        rc, output = self.run_cli([
            "chunk-export", str(self.root), "--out", str(dest), "--json",
        ])
        self.assertEqual(rc, 0, output)
        data = json.loads(output)
        self.assertEqual(data["chunk_count"], 24)
        self.assertEqual(data["index_bytes"], 618)
        self.assertTrue((dest / "3_2.darc").is_file())
        self.assertTrue((dest.parent / "spatial_index.idx").is_file())


if __name__ == "__main__":
    unittest.main()
