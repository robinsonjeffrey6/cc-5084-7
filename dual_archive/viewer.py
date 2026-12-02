from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .archive import ArchiveSession

WEB_DIR = Path(__file__).resolve().parent / "web"


class ViewerHandler(BaseHTTPRequestHandler):
    session: ArchiveSession = None  # type: ignore[assignment]

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_bytes(self, body: bytes, content_type: str, status: int = 200, cache: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if cache:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, value: object, status: int = 200) -> None:
        self._send_bytes(
            json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"),
            "application/json; charset=utf-8",
            status=status,
        )

    def _send_static(self, relative: str, content_type: str) -> None:
        path = (WEB_DIR / relative).resolve()
        if WEB_DIR not in path.parents and path != WEB_DIR:
            self._send_json({"error": "invalid static path"}, 400)
            return
        if not path.is_file():
            self._send_json({"error": f"missing {relative}"}, 404)
            return
        self._send_bytes(path.read_bytes(), content_type)

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler name
        parsed = urlparse(self.path)
        route = parsed.path
        query = parse_qs(parsed.query)
        session = self.session

        try:
            if route == "/" or route == "/index.html":
                self._send_static("viewer.html", "text/html; charset=utf-8")
                return
            if route == "/viewer.js":
                self._send_static("viewer.js", "text/javascript; charset=utf-8")
                return
            if route == "/api/state":
                self._send_json(session.state())
                return
            if route == "/api/verify":
                self._send_json(session.verify(force=True))
                return
            if route == "/preview.png":
                self._send_bytes(session.preview_path.read_bytes(), "image/png")
                return
            if route == "/proxy.png":
                if session.proxy_path is None or not session.proxy_path.is_file():
                    self._send_json({"error": "proxy layer absent"}, 404)
                else:
                    self._send_bytes(session.proxy_path.read_bytes(), "image/png")
                return
            if route == "/reconstruct.png":
                self._send_bytes(session.reconstructed_png_bytes(), "image/png", cache=True)
                return
            if route == "/api/sample":
                try:
                    x = int(query.get("x", [""])[0])
                    y = int(query.get("y", [""])[0])
                except ValueError:
                    self._send_json({"error": "x and y must be integers"}, 400)
                    return
                fault_value = query.get("fault", [""])[0].lower()
                simulate_missing = fault_value in {"1", "true", "yes", "missing-base"}
                try:
                    data = session.sample_comparison(
                        x, y, simulate_missing_base=simulate_missing
                    )
                except Exception as exc:
                    self._send_json(
                        {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                        status=409,
                    )
                    return
                self._send_json(data)
                return
            self._send_json({"error": "not found", "route": route}, 404)
        except Exception as exc:
            self._send_json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)


def create_server(archive: str | Path, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    session = ArchiveSession(archive)
    handler = type("ArchiveViewerHandler", (ViewerHandler,), {"session": session})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def serve(archive: str | Path, host: str = "127.0.0.1", port: int = 8000) -> None:
    server = create_server(archive, host=host, port=port)
    actual_port = server.server_address[1]
    print(f"Dual-archive viewer: http://{host}:{actual_port}/")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
