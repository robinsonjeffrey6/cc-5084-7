from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .archive import ArchiveSession
from .errors import RegionRequestError
from .residual import ResidualArchive

WEB_DIR = Path(__file__).resolve().parent / "web"


def _as_int(value: object, name: str) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise RegionRequestError(f"parameter {name} must be an integer") from exc


def _parse_block_list(value: object) -> list[list[int]]:
    if value is None:
        return []
    if isinstance(value, str):
        raw_entries = [value]
    elif isinstance(value, (list, tuple)):
        raw_entries = list(value)
    else:
        raise RegionRequestError("block list must be a list of 'bx,by' pairs")
    keys: list[list[int]] = []
    for entry in raw_entries:
        if isinstance(entry, (list, tuple)) and len(entry) == 2:
            keys.append([_as_int(entry[0], "bx"), _as_int(entry[1], "by")])
        elif isinstance(entry, dict) and "bx" in entry and "by" in entry:
            keys.append([_as_int(entry["bx"], "bx"), _as_int(entry["by"], "by")])
        elif isinstance(entry, str):
            for chunk in entry.split(";"):
                chunk = chunk.strip().replace(":", ",")
                if not chunk:
                    continue
                parts = [part.strip() for part in chunk.split(",") if part.strip()]
                if len(parts) != 2:
                    raise RegionRequestError(f"invalid block key {entry!r}; expected 'bx,by'")
                keys.append([_as_int(parts[0], "bx"), _as_int(parts[1], "by")])
        else:
            raise RegionRequestError(f"invalid block key {entry!r}")
    return keys


class ViewerHandler(BaseHTTPRequestHandler):
    session: ArchiveSession = None  # type: ignore[assignment]
    residual: ResidualArchive = None  # type: ignore[assignment]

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

    def _send_region_error(self, exc: Exception) -> None:
        status = 400 if isinstance(exc, RegionRequestError) else 409
        self._send_json(
            {"ok": False, "error": f"{type(exc).__name__}: {exc}", "error_type": type(exc).__name__},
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

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            value = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise RegionRequestError(f"request body is not valid JSON: {exc}") from exc
        if not isinstance(value, dict):
            raise RegionRequestError("request body must be a JSON object")
        return value

    @staticmethod
    def _truthy(value: str | None) -> bool:
        return (value or "").lower() in {"1", "true", "yes", "on"}

    def _region_arguments(
        self, query: dict[str, list[str]], body: dict
    ) -> tuple[dict, dict]:
        """Build ``rect`` and kernel keyword params from GET query or POST JSON."""
        rect_value = body.get("rect")
        if isinstance(rect_value, dict):
            rect = {
                key: _as_int(rect_value[key], key)
                for key in ("x", "y", "width", "height")
                if key in rect_value
            }
            if len(rect) != 4:
                raise RegionRequestError("rect must contain x,y,width,height")
        elif isinstance(rect_value, (list, tuple)) and len(rect_value) == 4:
            rect = {
                key: _as_int(value, key)
                for key, value in zip(("x", "y", "width", "height"), rect_value)
            }
        elif all(key in body for key in ("x", "y", "width", "height")):
            rect = {key: _as_int(body[key], key) for key in ("x", "y", "width", "height")}
        elif "rect" in query:
            parts = query["rect"][0].split(",")
            if len(parts) != 4:
                raise RegionRequestError("rect query must be x,y,width,height")
            rect = {
                "x": _as_int(parts[0], "x"),
                "y": _as_int(parts[1], "y"),
                "width": _as_int(parts[2], "width"),
                "height": _as_int(parts[3], "height"),
            }
        else:
            try:
                rect = {
                    key: _as_int(query[key][0], key)
                    for key in ("x", "y", "width", "height")
                    if key in query
                }
            except RegionRequestError:
                raise
            if len(rect) != 4:
                raise RegionRequestError("region requires x,y,width,height")

        params: dict[str, object] = {}
        if "missing_blocks" in body:
            params["missing_blocks"] = _parse_block_list(body["missing_blocks"])
        elif "missing_blocks" in query:
            params["missing_blocks"] = _parse_block_list(query["missing_blocks"])
        elif "missing_block" in query:
            params["missing_blocks"] = _parse_block_list(query["missing_block"])

        if "missing_base_tiles" in body:
            params["missing_base_tiles"] = _parse_block_list(body["missing_base_tiles"])
        elif "missing_base_tiles" in query:
            params["missing_base_tiles"] = _parse_block_list(query["missing_base_tiles"])
        elif "missing_base" in query:
            params["missing_base_tiles"] = _parse_block_list(query["missing_base"])

        if "prefetch_neighbors" in body:
            params["prefetch_neighbors"] = bool(body["prefetch_neighbors"])
        elif "prefetch" in query:
            params["prefetch_neighbors"] = self._truthy(query["prefetch"][0])
        if "prefetch_radius" in body:
            params["prefetch_radius"] = _as_int(body["prefetch_radius"], "prefetch_radius")
        elif "prefetch_radius" in query:
            params["prefetch_radius"] = _as_int(
                query["prefetch_radius"][0], "prefetch_radius"
            )

        include_hex = bool(body.get("include_hex", False)) or self._truthy(
            query.get("hex", [""])[0] if "hex" in query else None
        )
        params["_include_hex"] = include_hex
        return rect, params

    def _handle_region_get(self, route: str, query: dict[str, list[str]]) -> bool:
        residual = self.residual
        if route == "/api/residual/index":
            self._send_json(residual.index_summary())
            return True
        if route == "/api/region/requests":
            self._send_json({"ok": True, "requests": residual.list_requests()})
            return True
        if route == "/api/region/open":
            request_id = query.get("id", [""])[0]
            if not request_id:
                raise RegionRequestError("id query parameter is required")
            opened = residual.open_request(request_id)
            self._send_json(
                {
                    "ok": True,
                    "request": opened["request"],
                    "context_verified": opened["context_verified"],
                    "mismatches": opened["mismatches"],
                    "result": opened["result"].to_dict(include_hex=False),
                }
            )
            return True
        if route in ("/api/region/plan", "/api/region/read"):
            rect, params = self._region_arguments(query, {})
            include_hex = bool(params.pop("_include_hex", False))
            if route == "/api/region/plan":
                plan = residual.plan_rect(rect, **params)  # type: ignore[arg-type]
                self._send_json({"ok": True, "plan": plan.to_dict()})
            else:
                result = residual.read_region(rect, **params)  # type: ignore[arg-type]
                self._send_json(result.to_dict(include_hex=include_hex))
            return True
        return False

    def _handle_region_post(self, route: str, body: dict) -> bool:
        residual = self.residual
        if route == "/api/region/plan":
            rect, params = self._region_arguments({}, body)
            params.pop("_include_hex", None)
            plan = residual.plan_rect(rect, **params)  # type: ignore[arg-type]
            self._send_json({"ok": True, "plan": plan.to_dict()})
            return True
        if route == "/api/region/read":
            rect, params = self._region_arguments({}, body)
            include_hex = bool(params.pop("_include_hex", False))
            result = residual.read_region(rect, **params)  # type: ignore[arg-type]
            self._send_json(result.to_dict(include_hex=include_hex))
            return True
        if route == "/api/region/save":
            rect = body.get("rect") or {
                key: body[key] for key in ("x", "y", "width", "height") if key in body
            }
            if not rect:
                raise RegionRequestError("save requires a rect")
            name = str(body.get("name", "") or "")
            request_params = body.get("params")
            if request_params is None:
                _rect, request_params = self._region_arguments({}, body)
            saved = residual.save_request(name, rect, request_params)
            self._send_json(
                {
                    "ok": True,
                    "request": saved["request"],
                    "result": saved["result"].to_dict(include_hex=False),
                }
            )
            return True
        if route == "/api/region/open":
            request_id = str(body.get("id", "") or "")
            if not request_id:
                raise RegionRequestError("save/open requires an id")
            opened = residual.open_request(request_id)
            self._send_json(
                {
                    "ok": True,
                    "request": opened["request"],
                    "context_verified": opened["context_verified"],
                    "mismatches": opened["mismatches"],
                    "result": opened["result"].to_dict(include_hex=bool(body.get("include_hex", False))),
                }
            )
            return True
        if route == "/api/region/delete":
            request_id = str(body.get("id", "") or "")
            if not request_id:
                raise RegionRequestError("delete requires an id")
            residual.delete_request(request_id)
            self._send_json({"ok": True, "deleted": request_id})
            return True
        return False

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
            if route.startswith("/api/region") or route == "/api/residual/index":
                if self._handle_region_get(route, query):
                    return
            self._send_json({"error": "not found", "route": route}, 404)
        except RegionRequestError as exc:
            self._send_region_error(exc)
        except Exception as exc:
            self._send_json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler name
        parsed = urlparse(self.path)
        route = parsed.path
        try:
            body = self._read_json_body()
            if route.startswith("/api/region"):
                if self._handle_region_post(route, body):
                    return
            self._send_json({"error": "not found", "route": route}, 404)
        except RegionRequestError as exc:
            self._send_region_error(exc)
        except Exception as exc:
            self._send_json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)


def create_server(archive: str | Path, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    session = ArchiveSession(archive)
    residual = ResidualArchive(archive, session=session)
    handler = type(
        "ArchiveViewerHandler",
        (ViewerHandler,),
        {"session": session, "residual": residual},
    )
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def serve(archive: str | Path, host: str = "127.0.0.1", port: int = 8000) -> None:
    server = create_server(archive, host=host, port=port)
    actual_port = server.server_address[1]
    print(f"Dual-archive viewer: http://{host}:{actual_port}/")
    print("Region restore: drag a rectangle on the canvas in the 残差归档 panel.")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
