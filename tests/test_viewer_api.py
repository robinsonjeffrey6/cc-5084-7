from __future__ import annotations

import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from dual_archive.archive import build_archive
from dual_archive.fixtures import make_demo_raster
from dual_archive.png import read_png_bytes
from dual_archive.viewer import create_server


class ViewerApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.archive = Path(self.temp.name) / "archive"
        self.source, self.probes = make_demo_raster()
        build_archive(self.source, self.archive, probe_points=self.probes)
        self.server = create_server(self.archive, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temp.cleanup()

    def get(self, route: str) -> bytes:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{route}", timeout=10) as response:
            self.assertEqual(response.status, 200)
            return response.read()

    def test_html_js_and_state(self) -> None:
        html = self.get("/").decode("utf-8")
        self.assertIn("双层图像归档查看器", html)
        self.assertIn("完整恢复", html)
        js = self.get("/viewer.js").decode("utf-8")
        self.assertIn("selectPoint", js)
        self.assertIn("/api/sample", js)

        state = json_loads(self.get("/api/state"))
        self.assertTrue(state["verification"]["ok"], state["verification"])
        self.assertEqual(state["width"], 96)
        self.assertEqual(len(state["probe_points"]), 2)

    def test_sample_endpoint_compares_proxy_preview_and_exact(self) -> None:
        data = json_loads(self.get("/api/sample?x=47&y=32"))
        self.assertEqual(data["readings"]["proxy"]["samples"], [11, 199, 79, 136])
        self.assertEqual(data["readings"]["preview"]["samples"], [12, 200, 80, 136])
        self.assertEqual(data["readings"]["exact"]["samples"], [12, 200, 80, 137])
        self.assertEqual(data["differences"]["exact_minus_proxy"], [1, 1, 1, 1])
        self.assertTrue(data["local_composition_matches_full_reconstruction"])

        restored_png = self.get("/reconstruct.png")
        self.assertTrue(restored_png.startswith(b"\x89PNG\r\n\x1a\n"))
        decoded = read_png_bytes(restored_png)
        self.assertEqual(list(decoded.samples), list(self.source.samples))

    def test_fault_endpoint_marks_region_unverifiable(self) -> None:
        data = json_loads(self.get("/api/sample?x=48&y=32&fault=missing-base"))
        self.assertEqual(data["block"]["status"], "unverifiable")
        self.assertIsNone(data["readings"]["exact"])
        self.assertIsNotNone(data["readings"]["proxy"])


def json_loads(data: bytes):
    import json

    return json.loads(data.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
