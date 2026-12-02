"""Residual archive kernel: bounded chunk access, spatial planning, selective restore.

This module is the kernel behind the viewer's region-restore workflow.  It sits
on top of the existing dual-layer archive (standalone ``preview.png`` plus the
``DARCDEL1`` correction stream) and adds:

* a :class:`~dual_archive.spatial.SpatialIndex` mapping image rectangles to
  bounded correction chunks and exact byte ranges;
* metered random-access chunk stores (monolithic ``correction.delta`` or a
  directory of per-chunk files) that never read the whole residual layer;
* dependency-range planning that classifies every block intersecting a
  selection as ``ready`` / ``missing_chunk`` / ``missing_base``;
* bounded composition of only the selected pixels, with an RGBA8 overlay for
  canvas compositing and full-depth exact samples for verification;
* persisted region requests with an independent exact-patch context that can
  be reopened and re-verified.

The legacy whole-image reconstruction and the standalone preview/proxy views
remain untouched.
"""

from __future__ import annotations

import base64
import json
import uuid
from array import array
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .correction import BlockPayload, decode_block_payload
from .errors import (
    BaseBlockUnavailable,
    CorrectionChunkMissing,
    CorrectionFormatError,
    DualArchiveError,
    ReconstructionRangeError,
    RegionRequestError,
)
from .grid import Grid, Rect
from .png import read_png_file, write_png_bytes
from .preview import expand_base_sample
from .raster import Raster, make_raster
from .spatial import (
    ReadLedger,
    SpatialIndex,
    load_index_from_delta,
)
from .archive import ArchiveSession
from .correction import DecodedPreviewBase, SelectiveMissingBaseSource

PROJECT_FILE = "region_project.json"
CONTEXT_DIR = "region_context"
RESIDUAL_DIR = "residual"
INDEX_FILENAME = "spatial_index.idx"
CHUNK_DIRNAME = "chunks"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def coerce_rect(value: Any) -> Rect:
    """Accept a Rect, a mapping, or a ``(x, y, width, height)`` sequence."""
    if isinstance(value, Rect):
        return value
    if isinstance(value, dict):
        try:
            return Rect(
                int(value["x"]),
                int(value["y"]),
                int(value["width"]),
                int(value["height"]),
            )
        except KeyError as exc:
            raise RegionRequestError(f"rectangle missing field {exc}") from exc
    if isinstance(value, (tuple, list)) and len(value) == 4:
        return Rect(int(value[0]), int(value[1]), int(value[2]), int(value[3]))
    raise RegionRequestError(f"invalid rectangle value: {value!r}")


def validate_rect(rect: Rect, width: int, height: int) -> Rect:
    if rect.width <= 0 or rect.height <= 0:
        raise RegionRequestError("region width and height must be positive")
    if rect.x < 0 or rect.y < 0:
        raise RegionRequestError("region origin must be non-negative")
    if rect.x + rect.width > width or rect.y + rect.height > height:
        raise RegionRequestError(
            f"region {rect.to_dict()} outside image {width}x{height}"
        )
    return rect


def normalize_key_list(values: Any) -> set[tuple[int, int]]:
    """Normalize ``[[bx, by], ...]`` or ``["3,2", ...]`` into block keys."""
    if not values:
        return set()
    keys: set[tuple[int, int]] = set()
    if isinstance(values, str):
        values = [values]
    for item in values:
        if isinstance(item, str):
            cleaned = item.replace(":", ",").replace(";", ",")
            parts = [part.strip() for part in cleaned.split(",") if part.strip() != ""]
            if len(parts) != 2:
                raise RegionRequestError(f"invalid block key {item!r}; expected 'bx,by'")
            bx, by = int(parts[0]), int(parts[1])
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            bx, by = int(item[0]), int(item[1])
        elif isinstance(item, dict) and "bx" in item and "by" in item:
            bx, by = int(item["bx"]), int(item["by"])
        else:
            raise RegionRequestError(f"invalid block key {item!r}")
        if bx < 0 or by < 0:
            raise RegionRequestError(f"block key {(bx, by)} is negative")
        keys.add((bx, by))
    return keys


def normalize_params(params: dict | None) -> dict[str, Any]:
    params = dict(params or {})
    return {
        "missing_blocks": sorted(normalize_key_list(params.get("missing_blocks"))),
        "missing_base_tiles": sorted(normalize_key_list(params.get("missing_base_tiles"))),
        "prefetch_neighbors": bool(params.get("prefetch_neighbors", False)),
        "prefetch_radius": int(params.get("prefetch_radius", 1) or 1),
    }


@dataclass
class PlannedBlock:
    key: tuple[int, int]
    rect: Rect
    intersection: Rect
    base_tiles: list[tuple[int, int]]
    offset: int
    length: int
    crc32: int
    present: bool
    forced_missing: bool
    status: str
    reason: str | None = None
    prefetch: bool = False
    payload_codec: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "block": [self.key[0], self.key[1]],
            "rect": self.rect.to_dict(),
            "intersection": self.intersection.to_dict(),
            "base_tiles": [list(tile) for tile in self.base_tiles],
            "byte_range": {"offset": self.offset, "length": self.length, "crc32": self.crc32},
            "present": self.present,
            "forced_missing": self.forced_missing,
            "status": self.status,
            "reason": self.reason,
            "prefetch": self.prefetch,
            "payload_codec": self.payload_codec,
        }


@dataclass
class RegionPlan:
    request: Rect
    blocks: list[PlannedBlock]
    prefetch_blocks: list[PlannedBlock]
    required_base_tiles: list[tuple[int, int]]
    params: dict[str, Any]

    @property
    def recoverable_blocks(self) -> list[PlannedBlock]:
        return [block for block in self.blocks if block.status == "ready"]

    @property
    def unavailable_blocks(self) -> list[PlannedBlock]:
        return [block for block in self.blocks if block.status != "ready"]

    @property
    def recoverable_rects(self) -> list[Rect]:
        return [block.intersection for block in self.recoverable_blocks]

    @property
    def waiting_rects(self) -> list[Rect]:
        return [block.intersection for block in self.unavailable_blocks]

    @property
    def fully_recoverable(self) -> bool:
        return bool(self.blocks) and not self.unavailable_blocks

    @property
    def overall_status(self) -> str:
        if self.fully_recoverable:
            return "exact"
        if self.recoverable_blocks:
            return "partial"
        return "waiting"

    def to_dict(self) -> dict[str, Any]:
        return {
            "request": self.request.to_dict(),
            "status": self.overall_status,
            "fully_recoverable": self.fully_recoverable,
            "blocks": [block.to_dict() for block in self.blocks],
            "prefetch_blocks": [block.to_dict() for block in self.prefetch_blocks],
            "required_base_tiles": [list(tile) for tile in self.required_base_tiles],
            "recoverable_rects": [rect.to_dict() for rect in self.recoverable_rects],
            "waiting_rects": [rect.to_dict() for rect in self.waiting_rects],
            "params": self.params,
        }


@dataclass
class RecoveredPatch:
    key: tuple[int, int]
    intersection: Rect
    raster: Raster
    digest: str


@dataclass
class RegionRead:
    request: Rect
    plan: RegionPlan
    patches: list[RecoveredPatch]
    overlay: Raster
    exact_region: Raster
    ledger: ReadLedger
    index_cost: dict[str, Any]
    warnings: list[str] = field(default_factory=list)
    prefetched: list[dict[str, Any]] = field(default_factory=list)
    store_kind: str = "delta-stream"

    @property
    def status(self) -> str:
        return self.plan.overall_status

    def coverage(self) -> dict[str, int]:
        total = self.request.width * self.request.height
        exact = sum(patch.intersection.width * patch.intersection.height for patch in self.patches)
        return {
            "pixels_total": total,
            "pixels_exact": exact,
            "pixels_waiting": total - exact,
            "blocks_required": len(self.plan.blocks),
            "blocks_exact": len(self.patches),
            "blocks_waiting": len(self.plan.unavailable_blocks),
        }

    def to_dict(self, *, include_hex: bool = True, include_overlay: bool = True) -> dict[str, Any]:
        coverage = self.coverage()
        result: dict[str, Any] = {
            "ok": True,
            "status": self.status,
            "request": self.request.to_dict(),
            "fully_recoverable": self.plan.fully_recoverable,
            "coverage": coverage,
            "plan": self.plan.to_dict(),
            "blocks": [block.to_dict() for block in self.plan.blocks],
            "recoverable_rects": [rect.to_dict() for rect in self.plan.recoverable_rects],
            "waiting_rects": [rect.to_dict() for rect in self.plan.waiting_rects],
            "required_base_tiles": [list(tile) for tile in self.plan.required_base_tiles],
            "patches": [
                {
                    "block": [patch.key[0], patch.key[1]],
                    "rect": patch.intersection.to_dict(),
                    "digest": patch.digest,
                    **(
                        {"canonical_hex": patch.raster.canonical_bytes().hex().upper()}
                        if include_hex
                        else {}
                    ),
                }
                for patch in self.patches
            ],
            "region_digest": self.exact_region.pixel_digest(),
            **(
                {"exact_canonical_hex": self.exact_region.canonical_bytes().hex().upper()}
                if include_hex
                else {}
            ),
            "ledger": self.ledger.to_dict(
                file_size=self.index_cost.get("correction_file_bytes")
            ),
            "index_cost": self.index_cost,
            "prefetched": self.prefetched,
            "warnings": self.warnings,
            "store_kind": self.store_kind,
            "overlay": {
                "width": self.overlay.width,
                "height": self.overlay.height,
                "channels": 4,
                "bit_depth": 8,
                "encoding": "rgba8-canvas-overlay",
                "source_bit_depth": self.exact_region.bit_depth,
                "coordinate_space": "image-pixel coordinates matching canvas.width/height",
            },
        }
        if include_overlay:
            result["overlay_png_base64"] = base64.b64encode(
                write_png_bytes(self.overlay)
            ).decode("ascii")
        return result


class ChunkStore:
    kind = "chunk-store"

    index: SpatialIndex

    def has_chunk(self, key: tuple[int, int]) -> bool:
        raise NotImplementedError

    def load_payload(
        self,
        key: tuple[int, int],
        ledger: ReadLedger,
        *,
        purpose: str | None = None,
    ) -> BlockPayload:
        raise NotImplementedError

    def close(self) -> None:
        pass


class DeltaChunkStore(ChunkStore):
    """Random-access store over the monolithic ``correction.delta`` stream."""

    kind = "delta-stream"

    def __init__(self, correction_path: str | Path):
        self.path = Path(correction_path)
        if not self.path.is_file():
            raise DualArchiveError(f"correction stream not found: {self.path}")
        self.index_ledger = ReadLedger()
        self.index, self.index_read_bytes = load_index_from_delta(
            self.path, self.index_ledger
        )
        self._handle = None
        from .spatial import MeteredRandomFile

        self._handle = MeteredRandomFile(self.path)
        self.file_size = self._handle.size

    @property
    def index_cost(self) -> dict[str, Any]:
        return {
            "index_source": self.index.source,
            "index_bytes": len(self.index.serialize()),
            "index_load_bytes": self.index_read_bytes,
            "index_ledger": self.index_ledger.to_dict(),
            "correction_file_bytes": self.file_size,
            "chunk_layout": "monolithic DARCDEL1 with offset table",
        }

    def has_chunk(self, key: tuple[int, int]) -> bool:
        return key in self.index.entries

    def load_payload(
        self,
        key: tuple[int, int],
        ledger: ReadLedger,
        *,
        purpose: str | None = None,
    ) -> BlockPayload:
        entry = self.index.entry_for(key)
        payload = self._handle.pread_all(
            entry.offset,
            entry.length,
            ledger=ledger,
            purpose=purpose or "chunk-payload",
            key=key,
        )
        return decode_block_payload(payload, key, expected_crc=entry.crc32)

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None


class ChunkDirectoryStore(ChunkStore):
    """Store where every bounded chunk is its own file ``chunks/bx_by.darc``."""

    kind = "chunk-directory"

    def __init__(self, chunk_dir: str | Path, index_path: str | Path):
        self.chunk_dir = Path(chunk_dir)
        self.index_path = Path(index_path)
        self.index_ledger = ReadLedger()
        from .spatial import MeteredRandomFile

        if not self.index_path.is_file():
            raise DualArchiveError(f"spatial index not found: {self.index_path}")
        with MeteredRandomFile(self.index_path) as handle:
            index_bytes = handle.pread_all(
                0,
                handle.size,
                ledger=self.index_ledger,
                purpose="index-file",
            )
        self.index = SpatialIndex.from_bytes(index_bytes, source=f"sidecar:{self.index_path.name}")

    def chunk_path(self, key: tuple[int, int]) -> Path:
        bx, by = key
        return self.chunk_dir / f"{bx}_{by}.darc"

    @property
    def index_cost(self) -> dict[str, Any]:
        chunk_bytes = sum(
            path.stat().st_size for path in self.chunk_dir.glob("*.darc") if path.is_file()
        ) if self.chunk_dir.is_dir() else 0
        return {
            "index_source": self.index.source,
            "index_bytes": self.index_path.stat().st_size if self.index_path.is_file() else len(self.index.serialize()),
            "index_load_bytes": self.index_ledger.total_bytes,
            "index_ledger": self.index_ledger.to_dict(),
            "correction_file_bytes": chunk_bytes,
            "chunk_layout": f"directory {self.chunk_dir.name}/ with one .darc file per block",
        }

    def has_chunk(self, key: tuple[int, int]) -> bool:
        return self.chunk_path(key).is_file()

    def load_payload(
        self,
        key: tuple[int, int],
        ledger: ReadLedger,
        *,
        purpose: str | None = None,
    ) -> BlockPayload:
        path = self.chunk_path(key)
        if not path.is_file():
            raise CorrectionChunkMissing(
                f"correction chunk {key} is absent from chunk store: {path}",
                key=key,
                path=path,
            )
        from .spatial import MeteredRandomFile

        with MeteredRandomFile(path) as handle:
            payload = handle.pread_all(
                0,
                handle.size,
                ledger=ledger,
                purpose=purpose or "chunk-file",
                key=key,
            )
        entry = self.index.entries.get(key)
        return decode_block_payload(
            payload, key, expected_crc=entry.crc32 if entry is not None else None
        )


def compose_intersection(
    payload: BlockPayload,
    intersection: Rect,
    base_source: Any,
    contract: dict,
    base_grid: Grid,
    image_width: int,
    image_height: int,
    source_bit_depth: int,
    channels: int,
    channel_order: str,
) -> Raster:
    """Reconstruct exactly the pixels of one block that fall in a selection.

    Coordinates are always global image pixel coordinates; the delta index is
    derived from the payload block rect (which is the same geometry the spatial
    index and the canvas grid use).
    """
    block_rect = payload.rect
    if not block_rect.contains(intersection.x, intersection.y) or not (
        intersection.x1 <= block_rect.x1 and intersection.y1 <= block_rect.y1
    ):
        raise RegionRequestError(
            f"intersection {intersection.to_dict()} outside payload block {block_rect.to_dict()}"
        )
    base_region = base_grid.expanded_region(block_rect, image_width, image_height)
    region_raster = base_source.read_region(base_region)

    values = array("B" if source_bit_depth == 8 else "H")
    maximum = (1 << source_bit_depth) - 1
    for local_y in range(intersection.height):
        for local_x in range(intersection.width):
            global_x = intersection.x + local_x
            global_y = intersection.y + local_y
            pixel_in_block = (global_y - block_rect.y) * block_rect.width + (
                global_x - block_rect.x
            )
            channel_start = pixel_in_block * channels
            region_x = global_x - base_region.x
            region_y = global_y - base_region.y
            for channel in range(channels):
                delta = payload.deltas[channel_start + channel]
                decoded_base = region_raster.sample(region_x, region_y, channel)
                reconstructed = expand_base_sample(decoded_base, contract) + int(delta)
                if not 0 <= reconstructed <= maximum:
                    raise ReconstructionRangeError(
                        f"reconstructed sample ({global_x},{global_y},c={channel})="
                        f"{reconstructed} outside [0,{maximum}]; base={decoded_base} delta={delta}"
                    )
                values.append(reconstructed)
    return Raster(
        width=intersection.width,
        height=intersection.height,
        channels=channels,
        bit_depth=source_bit_depth,
        samples=values,
        channel_order=channel_order,
    )


def build_rgba8_overlay(selection: Rect, patches: list[RecoveredPatch]) -> Raster:
    """Compose an 8-bit RGBA canvas overlay; uncovered pixels stay transparent."""
    overlay = make_raster(selection.width, selection.height, 4, 8)
    for patch in patches:
        rect = patch.intersection
        dest_x = rect.x - selection.x
        dest_y = rect.y - selection.y
        source_channels = patch.raster.channels
        source_depth = patch.raster.bit_depth
        for y in range(rect.height):
            for x in range(rect.width):
                samples = [
                    patch.raster.sample(x, y, c)
                    for c in range(source_channels)
                ]
                if source_depth == 16:
                    samples8 = [value >> 8 for value in samples]
                else:
                    samples8 = samples
                if source_channels == 1:  # Y
                    rgba = (samples8[0], samples8[0], samples8[0], 255)
                elif source_channels == 2:  # YA
                    rgba = (samples8[0], samples8[0], samples8[0], samples8[1])
                elif source_channels == 3:  # RGB
                    rgba = (samples8[0], samples8[1], samples8[2], 255)
                else:  # RGBA
                    rgba = (samples8[0], samples8[1], samples8[2], samples8[3])
                overlay.set_pixel(dest_x + x, dest_y + y, rgba)
    return overlay


class RegionRequestStore:
    """Persists named region requests and their independent exact-patch context."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.project_path = self.root / PROJECT_FILE
        self.context_dir = self.root / CONTEXT_DIR

    def _empty_project(self) -> dict[str, Any]:
        return {
            "format": "dual-archive-region-project",
            "format_version": 1,
            "updated_at": utc_now(),
            "requests": [],
        }

    def load_project(self) -> dict[str, Any]:
        if not self.project_path.is_file():
            return self._empty_project()
        try:
            project = json.loads(self.project_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise RegionRequestError(f"region project file is corrupt: {exc}") from exc
        if not isinstance(project, dict) or not isinstance(project.get("requests"), list):
            raise RegionRequestError("region project file has an unexpected shape")
        return project

    def write_project(self, project: dict[str, Any]) -> None:
        project["format"] = "dual-archive-region-project"
        project["format_version"] = 1
        project["updated_at"] = utc_now()
        self.project_path.write_text(
            json.dumps(project, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def list_requests(self) -> list[dict[str, Any]]:
        return self.load_project()["requests"]

    def get(self, request_id: str) -> dict[str, Any]:
        for record in self.list_requests():
            if record.get("id") == request_id:
                return record
        raise RegionRequestError(f"saved region request {request_id!r} does not exist")

    def context_path(self, request_id: str) -> Path:
        return self.context_dir / f"{request_id}.json"

    def save(
        self,
        *,
        name: str,
        rect: Rect,
        params: dict[str, Any],
        result: RegionRead,
    ) -> dict[str, Any]:
        request_id = f"req_{uuid.uuid4().hex[:12]}"
        self.context_dir.mkdir(parents=True, exist_ok=True)
        context = {
            "format": "dual-archive-region-context-v1",
            "request_id": request_id,
            "created_at": utc_now(),
            "rect": rect.to_dict(),
            "params": params,
            "coverage": result.coverage(),
            "region_digest": result.exact_region.pixel_digest(),
            "patches": [
                {
                    "block": [patch.key[0], patch.key[1]],
                    "rect": patch.intersection.to_dict(),
                    "channels": patch.raster.channels,
                    "bit_depth": patch.raster.bit_depth,
                    "digest": patch.digest,
                    "canonical_hex": patch.raster.canonical_bytes().hex().upper(),
                }
                for patch in result.patches
            ],
        }
        context_file = self.context_path(request_id)
        context_file.write_text(
            json.dumps(context, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        project = self.load_project()
        record = {
            "id": request_id,
            "name": name or f"区域 {rect.x},{rect.y} {rect.width}×{rect.height}",
            "created_at": utc_now(),
            "rect": rect.to_dict(),
            "params": params,
            "context_path": str(context_file.relative_to(self.root)),
            "summary": {
                "status": result.status,
                "fully_recoverable": result.plan.fully_recoverable,
                "coverage": result.coverage(),
                "ledger_total_bytes_read": result.ledger.total_bytes,
                "index_bytes": result.index_cost.get("index_bytes"),
                "region_digest": result.exact_region.pixel_digest(),
            },
            "last_verification": None,
        }
        project["requests"].append(record)
        self.write_project(project)
        return record

    def update_verification(self, request_id: str, verification: dict[str, Any]) -> dict[str, Any]:
        project = self.load_project()
        for record in project["requests"]:
            if record.get("id") == request_id:
                record["last_verification"] = verification
                record["last_opened_at"] = utc_now()
                self.write_project(project)
                return record
        raise RegionRequestError(f"saved region request {request_id!r} does not exist")

    def delete(self, request_id: str) -> None:
        project = self.load_project()
        remaining = [record for record in project["requests"] if record.get("id") != request_id]
        if len(remaining) == len(project["requests"]):
            raise RegionRequestError(f"saved region request {request_id!r} does not exist")
        project["requests"] = remaining
        self.write_project(project)
        context_file = self.context_path(request_id)
        if context_file.is_file():
            context_file.unlink()


class ResidualArchive:
    """Kernel driving spatial planning, metered reads, restore and saved requests."""

    def __init__(
        self,
        root: str | Path,
        *,
        session: ArchiveSession | None = None,
        store: ChunkStore | None = None,
    ):
        self.root = Path(root)
        manifest_path = self.root / "manifest.json"
        if not manifest_path.is_file():
            raise DualArchiveError(f"manifest.json not found in {self.root}")
        self.manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        source_meta = self.manifest["source"]
        self.width = int(source_meta["width"])
        self.height = int(source_meta["height"])
        self.channel_order = source_meta["channel_order"]

        if session is not None:
            self.session = session
            self.preview = session.preview
            self.contract = session.contract
            self.base_grid = session.base_grid
            self.block_size = session.block_size
        else:
            self.session = None
            preview_path = self.root / self.manifest["layers"]["preview"]["path"]
            self.preview = read_png_file(preview_path)
            correction_meta = self.manifest["layers"]["correction"]
            self.contract = correction_meta["mapping"]
            grid_dict = correction_meta["base_grid"]
            self.base_grid = Grid(
                tile_width=int(grid_dict["tile_width"]),
                tile_height=int(grid_dict["tile_height"]),
                origin_x=int(grid_dict.get("origin_x", 0)),
                origin_y=int(grid_dict.get("origin_y", 0)),
            )
            self.block_size = int(correction_meta["block_size"])

        self.correction_path = self.root / self.manifest["layers"]["correction"]["path"]
        residual_dir = self.root / RESIDUAL_DIR
        self.index_path = residual_dir / INDEX_FILENAME
        self.chunk_dir = residual_dir / CHUNK_DIRNAME
        self.requests = RegionRequestStore(self.root)

        if store is not None:
            self.store = store
        elif self.chunk_dir.is_dir() and self.index_path.is_file():
            self.store = ChunkDirectoryStore(self.chunk_dir, self.index_path)
        else:
            self.store = DeltaChunkStore(self.correction_path)
        self.index = self.store.index

    def index_summary(self) -> dict[str, Any]:
        return {
            "root": str(self.root),
            "store_kind": self.store.kind,
            "index": self.index.to_dict(),
            "cost": self.store.index_cost,
            "saved_request_count": len(self.requests.list_requests()),
        }

    def materialize_index(self) -> Path:
        path = self.index.write_file(self.index_path)
        return path

    def plan_rect(
        self,
        rect: Rect | dict | tuple | list,
        *,
        missing_blocks: Iterable[tuple[int, int]] | None = None,
        missing_base_tiles: Iterable[tuple[int, int]] | None = None,
        prefetch_neighbors: bool = False,
        prefetch_radius: int = 1,
    ) -> RegionPlan:
        selection = validate_rect(coerce_rect(rect), self.width, self.height)
        forced_missing = normalize_key_list(missing_blocks)
        missing_tiles = normalize_key_list(missing_base_tiles)
        dependency = self.index.dependency_for_rect(selection, self.base_grid)

        planned: list[PlannedBlock] = []
        for dep in dependency.blocks:
            key = dep.key
            present = self.store.has_chunk(key)
            forced = key in forced_missing
            base_blocked = any(tile in missing_tiles for tile in dep.base_tiles)
            if forced or not present:
                status = "missing_chunk"
                reason = (
                    f"correction chunk {list(key)} deliberately unavailable"
                    if forced
                    else f"correction chunk {list(key)} has no payload in the store"
                )
            elif base_blocked:
                status = "missing_base"
                reason = f"required base tiles {[t for t in dep.base_tiles if t in missing_tiles]} unavailable"
            else:
                status = "ready"
                reason = None
            planned.append(
                PlannedBlock(
                    key=key,
                    rect=dep.rect,
                    intersection=dep.intersection,
                    base_tiles=dep.base_tiles,
                    offset=dep.entry.offset,
                    length=dep.entry.length,
                    crc32=dep.entry.crc32,
                    present=present,
                    forced_missing=forced,
                    status=status,
                    reason=reason,
                )
            )

        prefetch_planned: list[PlannedBlock] = []
        if prefetch_neighbors and planned:
            radius = max(1, int(prefetch_radius))
            needed = {block.key for block in planned}
            candidate_coords: set[tuple[int, int]] = set()
            for key in needed:
                bx, by = key
                for dy in range(-radius, radius + 1):
                    for dx in range(-radius, radius + 1):
                        candidate = (bx + dx, by + dy)
                        if candidate[0] < 0 or candidate[1] < 0:
                            continue
                        if candidate in needed or candidate not in self.index.entries:
                            continue
                        candidate_coords.add(candidate)
            for key in sorted(candidate_coords, key=lambda item: (item[1], item[0])):
                dep_rect = self.index.rect_for(key)
                entry = self.index.entry_for(key)
                present = self.store.has_chunk(key)
                forced = key in forced_missing
                status = "missing_chunk" if (forced or not present) else "ready"
                prefetch_planned.append(
                    PlannedBlock(
                        key=key,
                        rect=dep_rect,
                        intersection=dep_rect,
                        base_tiles=self.base_grid.overlapping_tiles(dep_rect),
                        offset=entry.offset,
                        length=entry.length,
                        crc32=entry.crc32,
                        present=present,
                        forced_missing=forced,
                        status=status,
                        reason=None if status == "ready" else "prefetch chunk unavailable",
                        prefetch=True,
                    )
                )

        required_tiles: list[tuple[int, int]] = []
        for block in planned:
            for tile in block.base_tiles:
                if tile not in required_tiles:
                    required_tiles.append(tile)

        params = normalize_params(
            {
                "missing_blocks": sorted(forced_missing),
                "missing_base_tiles": sorted(missing_tiles),
                "prefetch_neighbors": prefetch_neighbors,
                "prefetch_radius": radius if prefetch_neighbors else 1,
            }
        )
        return RegionPlan(
            request=selection,
            blocks=planned,
            prefetch_blocks=prefetch_planned,
            required_base_tiles=required_tiles,
            params=params,
        )

    def read_region(
        self,
        rect: Rect | dict | tuple | list,
        *,
        missing_blocks: Iterable[tuple[int, int]] | None = None,
        missing_base_tiles: Iterable[tuple[int, int]] | None = None,
        prefetch_neighbors: bool = False,
        prefetch_radius: int = 1,
        ledger: ReadLedger | None = None,
    ) -> RegionRead:
        plan = self.plan_rect(
            rect,
            missing_blocks=missing_blocks,
            missing_base_tiles=missing_base_tiles,
            prefetch_neighbors=prefetch_neighbors,
            prefetch_radius=prefetch_radius,
        )
        call_ledger = ledger if ledger is not None else ReadLedger()
        missing_tiles = normalize_key_list(missing_base_tiles)
        if missing_tiles:
            base_source: Any = SelectiveMissingBaseSource(
                self.preview, self.base_grid, missing_tiles=set(missing_tiles)
            )
        else:
            base_source = DecodedPreviewBase(self.preview)

        patches: list[RecoveredPatch] = []
        warnings: list[str] = []
        prefetched: list[dict[str, Any]] = []

        for planned in plan.blocks:
            if planned.status != "ready":
                continue
            try:
                payload = self.store.load_payload(planned.key, call_ledger)
            except CorrectionChunkMissing as exc:
                planned.status = "missing_chunk"
                planned.reason = str(exc)
                continue
            except CorrectionFormatError as exc:
                planned.status = "error"
                planned.reason = f"chunk validation failed: {exc}"
                warnings.append(planned.reason)
                continue
            planned.payload_codec = payload.codec
            try:
                patch_raster = compose_intersection(
                    payload=payload,
                    intersection=planned.intersection,
                    base_source=base_source,
                    contract=self.contract,
                    base_grid=self.base_grid,
                    image_width=self.width,
                    image_height=self.height,
                    source_bit_depth=self.index.source_bit_depth,
                    channels=self.index.channels,
                    channel_order=self.channel_order,
                )
            except BaseBlockUnavailable as exc:
                planned.status = "missing_base"
                planned.reason = str(exc)
                continue
            except ReconstructionRangeError as exc:
                planned.status = "error"
                planned.reason = str(exc)
                warnings.append(str(exc))
                continue
            patches.append(
                RecoveredPatch(
                    key=planned.key,
                    intersection=planned.intersection,
                    raster=patch_raster,
                    digest=patch_raster.pixel_digest(),
                )
            )

        for planned in plan.prefetch_blocks:
            if planned.status != "ready":
                continue
            try:
                payload = self.store.load_payload(
                    planned.key, call_ledger, purpose="prefetch-chunk-payload"
                )
                planned.payload_codec = payload.codec
                prefetched.append(
                    {
                        "block": [planned.key[0], planned.key[1]],
                        "byte_range": {
                            "offset": planned.offset,
                            "length": planned.length,
                        },
                        "codec": payload.codec,
                        "deltas": payload.sample_count,
                    }
                )
            except (CorrectionChunkMissing, CorrectionFormatError) as exc:
                planned.status = "missing_chunk"
                planned.reason = str(exc)

        overlay = build_rgba8_overlay(plan.request, patches)
        exact_region = make_raster(
            plan.request.width,
            plan.request.height,
            self.index.channels,
            self.index.source_bit_depth,
        )
        for patch in patches:
            dest_x = patch.intersection.x - plan.request.x
            dest_y = patch.intersection.y - plan.request.y
            exact_region.paste(patch.raster, dest_x, dest_y)

        index_cost = dict(self.store.index_cost)
        index_cost["index_serialized_bytes"] = len(self.index.serialize())
        return RegionRead(
            request=plan.request,
            plan=plan,
            patches=patches,
            overlay=overlay,
            exact_region=exact_region,
            ledger=call_ledger,
            index_cost=index_cost,
            warnings=warnings,
            prefetched=prefetched,
            store_kind=self.store.kind,
        )

    def save_request(
        self,
        name: str,
        rect: Rect | dict | tuple | list,
        params: dict | None = None,
    ) -> dict[str, Any]:
        normalized = normalize_params(params)
        result = self.read_region(
            rect,
            missing_blocks=normalized["missing_blocks"],
            missing_base_tiles=normalized["missing_base_tiles"],
            prefetch_neighbors=normalized["prefetch_neighbors"],
            prefetch_radius=normalized["prefetch_radius"],
        )
        record = self.requests.save(
            name=str(name or ""),
            rect=result.request,
            params=normalized,
            result=result,
        )
        return {"request": record, "result": result}

    def open_request(self, request_id: str) -> dict[str, Any]:
        record = self.requests.get(request_id)
        rect = coerce_rect(record["rect"])
        params = normalize_params(record.get("params"))
        result = self.read_region(
            rect,
            missing_blocks=params["missing_blocks"],
            missing_base_tiles=params["missing_base_tiles"],
            prefetch_neighbors=params["prefetch_neighbors"],
            prefetch_radius=params["prefetch_radius"],
        )
        context_file = self.root / record["context_path"]
        context = json.loads(context_file.read_text(encoding="utf-8"))
        current = {patch.key: patch for patch in result.patches}
        mismatches: list[dict[str, Any]] = []
        for saved_patch in context.get("patches", []):
            key = (int(saved_patch["block"][0]), int(saved_patch["block"][1]))
            patch = current.get(key)
            if patch is None:
                mismatches.append({"block": list(key), "problem": "patch not recovered on reopen"})
                continue
            if patch.digest != saved_patch["digest"]:
                mismatches.append(
                    {"block": list(key), "problem": "patch digest changed",
                     "saved": saved_patch["digest"], "current": patch.digest}
                )
            if patch.raster.canonical_bytes().hex().upper() != saved_patch["canonical_hex"]:
                mismatches.append({"block": list(key), "problem": "canonical samples differ"})
        saved_keys = {tuple(p["block"]) for p in context.get("patches", [])}
        current_keys = set(current)
        for key in current_keys - saved_keys:
            mismatches.append({"block": list(key), "problem": "extra patch on reopen"})
        saved_coverage = context.get("coverage") or {}
        current_coverage = result.coverage()
        coverage_matches = (
            saved_coverage.get("blocks_waiting") == current_coverage["blocks_waiting"]
            and saved_coverage.get("pixels_exact") == current_coverage["pixels_exact"]
            and saved_coverage.get("pixels_total") == current_coverage["pixels_total"]
        )
        verified = not mismatches and coverage_matches
        verification = {
            "verified": verified,
            "checked_at": utc_now(),
            "mismatches": mismatches,
            "status": result.status,
            "coverage": current_coverage,
            "saved_coverage": saved_coverage,
            "context_format": context.get("format"),
        }
        updated = self.requests.update_verification(request_id, verification)
        return {
            "request": updated,
            "result": result,
            "context_verified": verified,
            "mismatches": mismatches,
        }

    def list_requests(self) -> list[dict[str, Any]]:
        return self.requests.list_requests()

    def delete_request(self, request_id: str) -> None:
        self.requests.delete(request_id)

    def export_chunk_directory(self, dest: str | Path | None = None) -> dict[str, Any]:
        """Split the monolithic stream into one bounded file per correction chunk."""
        if dest is None:
            dest_dir = self.root / RESIDUAL_DIR / CHUNK_DIRNAME
            index_path = self.index_path
        else:
            dest_dir = Path(dest)
            index_path = dest_dir.parent / INDEX_FILENAME
        dest_dir.mkdir(parents=True, exist_ok=True)
        export_ledger = ReadLedger()
        chunk_bytes = 0
        chunk_count = 0
        keys = sorted(self.index.entries, key=lambda key: (key[1], key[0]))
        for key in keys:
            raw = self._read_raw_payload(key, export_ledger)
            entry = self.index.entries.get(key)
            decode_block_payload(raw, key, expected_crc=entry.crc32 if entry else None)
            target = dest_dir / f"{key[0]}_{key[1]}.darc"
            target.write_bytes(raw)
            chunk_bytes += target.stat().st_size
            chunk_count += 1
        written_index = self.index.write_file(index_path)
        return {
            "chunk_directory": str(dest_dir),
            "index_path": str(written_index),
            "chunk_count": chunk_count,
            "chunk_bytes": chunk_bytes,
            "index_bytes": written_index.stat().st_size,
            "export_bytes_read": export_ledger.total_bytes,
        }

    def _read_raw_payload(
        self, key: tuple[int, int], ledger: ReadLedger | None = None
    ) -> bytes:
        """Return the exact on-store payload bytes (including payload header)."""
        if isinstance(self.store, DeltaChunkStore):
            entry = self.index.entry_for(key)
            read_ledger = ledger if ledger is not None else ReadLedger()
            return self.store._handle.pread_all(
                entry.offset,
                entry.length,
                ledger=read_ledger,
                purpose="export-chunk",
                key=key,
            )
        if isinstance(self.store, ChunkDirectoryStore):
            return self.store.chunk_path(key).read_bytes()
        raise DualArchiveError("chunk export is only supported for file-backed stores")

    def close(self) -> None:
        self.store.close()


def export_chunk_directory(root: str | Path, dest: str | Path | None = None) -> dict[str, Any]:
    archive = ResidualArchive(root)
    try:
        return archive.export_chunk_directory(dest)
    finally:
        archive.close()
