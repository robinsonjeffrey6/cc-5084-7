from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .archive import ArchiveSession, archive_size_summary, build_archive, verify_archive
from .fixtures import make_demo_raster
from .png import read_png_file, write_png_file
from .residual import ResidualArchive, export_chunk_directory


def _print_json(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def _print_report(report: dict) -> int:
    if report.get("ok"):
        print("VERIFY OK: preview binding, block CRCs, residual reconstruction, and source digest match.")
    else:
        print("VERIFY FAILED:", file=sys.stderr)
        for error in report.get("errors", []):
            print(f"  - {error}", file=sys.stderr)
    stats = report.get("statistics") or {}
    if stats:
        print("Layer sizes:")
        print(f"  preview layer      {stats.get('preview_layer_bytes', 0):>10,d} bytes")
        print(f"  correction layer   {stats.get('correction_layer_bytes', 0):>10,d} bytes")
        print(
            f"  two-layer total    {stats.get('two_layer_total_bytes', 0):>10,d} bytes"
        )
        print(f"  tone proxy          {stats.get('proxy_bytes', 0):>10,d} bytes")
        print(f"  manifest            {stats.get('manifest_bytes', 0):>10,d} bytes")
        print(f"  archive directory   {stats.get('archive_directory_total_bytes', 0):>10,d} bytes")
        print(f"  canonical raw source {stats.get('source_canonical_raw_bytes', 0):>9,d} bytes")
    return 0 if report.get("ok") else 1


def cmd_demo(args: argparse.Namespace) -> int:
    out = Path(args.out)
    source_out = Path(args.source_out) if args.source_out else out.parent / "demo_source.png"
    restored_out = out.parent / "demo_restored.png"
    source_out.parent.mkdir(parents=True, exist_ok=True)

    source, probes = make_demo_raster(width=args.width, height=args.height)
    write_png_file(source_out, source)
    result = build_archive(
        source,
        out,
        block_size=args.block_size,
        base_tile_width=args.base_tile_width,
        base_tile_height=args.base_tile_height,
        probe_points=probes,
    )
    session = ArchiveSession(out)
    restored = session.reconstruct()
    write_png_file(restored_out, restored)
    report = verify_archive(out)

    print(f"Generated synthetic source fixture (outside archive): {source_out}")
    print(f"Archive directory: {out}")
    print(f"Bit-exact reconstructed PNG: {restored_out}")
    if args.json:
        _print_json(
            {
                "archive": str(out),
                "source_fixture": str(source_out),
                "restored_png": str(restored_out),
                "manifest": result.manifest,
                "verification": report,
            }
        )
    else:
        _print_report(report)
        for point in result.manifest.get("probe_points", []):
            print(
                f"Probe {point['label']} ({point['x']},{point['y']}): "
                f"source={point['source']} preview={point['preview_decoded']} "
                f"proxy={point.get('proxy_decoded')} proxy-source-delta={point.get('proxy_minus_source')}"
            )
    return 0 if report["ok"] else 1


def cmd_build(args: argparse.Namespace) -> int:
    source = read_png_file(args.source)
    result = build_archive(
        source,
        args.out,
        block_size=args.block_size,
        base_tile_width=args.base_tile_width,
        base_tile_height=args.base_tile_height,
    )
    report = verify_archive(args.out)
    print(f"Built archive: {args.out}")
    if args.json:
        _print_json({"manifest": result.manifest, "verification": report})
    else:
        _print_report(report)
    return 0 if report["ok"] else 1


def cmd_verify(args: argparse.Namespace) -> int:
    report = verify_archive(args.archive)
    if args.json:
        _print_json(report)
    else:
        _print_report(report)
    return 0 if report["ok"] else 1


def cmd_reconstruct(args: argparse.Namespace) -> int:
    session = ArchiveSession(args.archive)
    raster = session.reconstruct()
    write_png_file(args.out, raster)
    if args.raw:
        Path(args.raw).write_bytes(raster.canonical_bytes())
    print(f"Reconstructed exact integer raster: {args.out}")
    print(f"digest={raster.pixel_digest()}")
    print(f"samples={raster.sample_count} bytes={raster.canonical_bytes().__len__()}")
    if args.raw:
        print(f"Canonical big-endian raw samples: {args.raw}")
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    session = ArchiveSession(args.archive)
    manifest = session.manifest
    if args.json:
        _print_json(manifest)
        return 0
    source = manifest["source"]
    print(f"Dual-image archive: {session.root}")
    print(f"Image: {source['width']}x{source['height']} {source['channel_order']} "
          f"u{source['bit_depth']} range={source['supported_sample_range']}")
    print(f"Source digest: {source['source_digest']}")
    for name, layer in manifest["layers"].items():
        if layer:
            print(f"Layer {name}: {layer['path']} {layer.get('bytes', 0)} bytes")
            print(f"  digest={layer.get('digest_file') or layer.get('digest_png')}")
    print("Probe points:")
    for point in manifest.get("probe_points", []):
        print(f"  {point}")
    print("Statistics:")
    statistics = dict(manifest.get("statistics", {}))
    statistics.update(archive_size_summary(session.root))
    for key, value in statistics.items():
        print(f"  {key}: {value}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .viewer import serve

    serve(args.archive, host=args.host, port=args.port)
    return 0


def cmd_index(args: argparse.Namespace) -> int:
    kernel = ResidualArchive(args.archive)
    try:
        summary = kernel.index_summary()
        if args.write:
            path = kernel.materialize_index()
            summary["materialized_index"] = str(path)
        if args.json:
            _print_json(summary)
            return 0
        index = summary["index"]
        cost = summary["cost"]
        print(f"Spatial index for {args.archive}")
        print(
            f"  grid {index['columns']}x{index['rows']} · blocks={index['block_count']} · "
            f"serialized={index['index_bytes']} B (header 42 B + 24 B/record)"
        )
        print(
            f"  index build read={cost['index_load_bytes']} B "
            f"(correction header + block table only; no payload)"
        )
        print(f"  store backend: {summary['store_kind']} · {cost['chunk_layout']}")
        if args.write:
            print(f"  sidecar written: {summary['materialized_index']}")
        else:
            print("  pass --write to persist residual/spatial_index.idx")
        print(f"  saved region requests: {summary['saved_request_count']}")
        return 0
    finally:
        kernel.close()


def _parse_rect_spec(value: str) -> tuple[int, int, int, int]:
    parts = [part.strip() for part in value.split(",") if part.strip()]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("--rect must be x,y,width,height")
    try:
        x, y, width, height = (int(part) for part in parts)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("--rect coordinates must be integers") from exc
    return x, y, width, height


def cmd_region_read(args: argparse.Namespace) -> int:
    rect = _parse_rect_spec(args.rect)
    kernel = ResidualArchive(args.archive)
    try:
        result = kernel.read_region(
            rect,
            missing_blocks=args.missing or None,
            missing_base_tiles=args.missing_base or None,
            prefetch_neighbors=args.prefetch,
            prefetch_radius=args.prefetch_radius,
        )
        if args.out:
            write_png_file(Path(args.out), result.overlay)
        if args.json:
            _print_json(result.to_dict(include_hex=args.hex))
            return 0
        coverage = result.coverage()
        print(
            f"region {rect[0]},{rect[1]} {rect[2]}x{rect[3]} -> status={result.status} "
            f"exact={coverage['pixels_exact']}/{coverage['pixels_total']} "
            f"blocks={coverage['blocks_exact']}/{coverage['blocks_required']}"
        )
        ledger = result.ledger
        print(
            f"disk reads: {len(ledger.ranges)} ranges · {ledger.total_bytes} bytes · "
            f"blocks {ledger.block_keys_read}"
        )
        for block in result.plan.blocks:
            rng = f"offset={block.offset} length={block.length}"
            print(f"  block {list(block.key)} [{block.status}] intersection={block.intersection.to_dict()} {rng}"
                  + (f" reason={block.reason}" if block.reason else ""))
        if result.prefetched:
            print(f"prefetched neighbor chunks: {[item['block'] for item in result.prefetched]}")
        if args.out:
            print(f"RGBA8 overlay (transparent = still waiting): {args.out}")
        return 0
    finally:
        kernel.close()


def cmd_chunk_export(args: argparse.Namespace) -> int:
    summary = export_chunk_directory(args.archive, args.out)
    if args.json:
        _print_json(summary)
        return 0
    print(f"Exported {summary['chunk_count']} bounded chunks ({summary['chunk_bytes']} B)")
    print(f"  chunk directory: {summary['chunk_directory']}")
    print(f"  spatial index:   {summary['index_path']} ({summary['index_bytes']} B)")
    print(f"  bytes read from monolithic stream during export: {summary['export_bytes_read']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m dual_archive.cli",
        description="Build, verify, reconstruct, inspect, and serve dual-layer image archives.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="generate deterministic test image and complete demo archive")
    demo.add_argument("--out", default="dist/demo_archive", help="archive directory")
    demo.add_argument("--source-out", default=None, help="path for generated source PNG outside archive")
    demo.add_argument("--width", type=int, default=96)
    demo.add_argument("--height", type=int, default=64)
    demo.add_argument("--block-size", type=int, default=16)
    demo.add_argument("--base-tile-width", type=int, default=24)
    demo.add_argument("--base-tile-height", type=int, default=24)
    demo.add_argument("--json", action="store_true")
    demo.set_defaults(func=cmd_demo)

    build = sub.add_parser("build", help="build an archive from an 8/16-bit PNG")
    build.add_argument("--source", required=True)
    build.add_argument("--out", required=True)
    build.add_argument("--block-size", type=int, default=16)
    build.add_argument("--base-tile-width", type=int, default=24)
    build.add_argument("--base-tile-height", type=int, default=24)
    build.add_argument("--json", action="store_true")
    build.set_defaults(func=cmd_build)

    verify = sub.add_parser("verify", help="verify binding, blocks, and bit-exact reconstruction")
    verify.add_argument("archive")
    verify.add_argument("--json", action="store_true")
    verify.set_defaults(func=cmd_verify)

    reconstruct = sub.add_parser("reconstruct", help="recover the exact integer image as PNG")
    reconstruct.add_argument("archive")
    reconstruct.add_argument("--out", required=True)
    reconstruct.add_argument("--raw", default=None, help="also write canonical big-endian raw samples")
    reconstruct.set_defaults(func=cmd_reconstruct)

    inspect = sub.add_parser("inspect", help="print manifest and layer statistics")
    inspect.add_argument("archive")
    inspect.add_argument("--json", action="store_true")
    inspect.set_defaults(func=cmd_inspect)

    serve = sub.add_parser("serve", help="start the local viewer and JSON sample API")
    serve.add_argument("archive")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.set_defaults(func=cmd_serve)

    index = sub.add_parser("index", help="inspect/meter the bounded spatial index of the correction stream")
    index.add_argument("archive")
    index.add_argument("--write", action="store_true", help="persist residual/spatial_index.idx sidecar")
    index.add_argument("--json", action="store_true")
    index.set_defaults(func=cmd_index)

    region_read = sub.add_parser(
        "region-read",
        help="read residuals for one rectangle and compose the exact local patch",
    )
    region_read.add_argument("archive")
    region_read.add_argument("--rect", required=True, help="region as x,y,width,height in image pixels")
    region_read.add_argument(
        "--missing", action="append", default=None,
        help="force a correction block missing (bx,by); repeatable, e.g. --missing 3,2",
    )
    region_read.add_argument(
        "--missing-base", action="append", default=None,
        help="force a base tile missing (bx,by); repeatable",
    )
    region_read.add_argument("--prefetch", action="store_true", help="also read neighbor chunks")
    region_read.add_argument("--prefetch-radius", type=int, default=1)
    region_read.add_argument("--out", default=None, help="write the RGBA8 overlay PNG (waiting pixels stay transparent)")
    region_read.add_argument("--hex", action="store_true", help="include canonical exact sample hex in JSON")
    region_read.add_argument("--json", action="store_true")
    region_read.set_defaults(func=cmd_region_read)

    chunk_export = sub.add_parser(
        "chunk-export",
        help="split correction.delta into one .darc file per chunk plus the sidecar spatial index",
    )
    chunk_export.add_argument("archive")
    chunk_export.add_argument("--out", default=None, help="chunk directory (default: <archive>/residual/chunks)")
    chunk_export.add_argument("--json", action="store_true")
    chunk_export.set_defaults(func=cmd_chunk_export)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
