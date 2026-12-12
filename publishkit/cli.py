"""Command line entry for the local tile publish + verification workbench.

Examples
--------
``python -m publishkit.cli verify``
    Publish the deterministic sample, run the independent-reader/render
    reconciliation and the incremental scenario, write the JSON report.

``python -m publishkit.cli publish --out artifacts/mvt280``
    Only (re)publish the short sample stores and the incremental scene.

``python -m publishkit.cli render --out artifacts/mvt280``
    Re-render PNG evidence from an existing store.

``python -m publishkit.cli incremental --out artifacts/mvt280``
    Run only the interior-face incremental republish measurement.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from publishkit.fixtures import (
    SHORT_EXTENT_COARSE,
    SHORT_EXTENT_FINE,
    SHORT_OVERLAP_SOURCE,
    SHORT_ZOOM_COARSE,
    SHORT_ZOOM_FINE,
    build_short_sample,
)
from publishkit.grid import TileScheme
from publishkit.incremental import run_incremental_scenario
from publishkit.publisher import TilePublisher
from publishkit.verify import DEFAULT_OUT, SHORT_LEVELS, Verifier, run_verification


def _add_out(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="output root (default: artifacts/mvt280)")


def _cmd_publish(args: argparse.Namespace) -> int:
    out = Path(args.out)
    short_root = out / "short"
    ds = build_short_sample()
    pub = TilePublisher(ds, short_root)
    main_manifest = pub.publish_matrix(
        SHORT_LEVELS,
        ["yup", "ydown"],
        store_name="store",
        order="sequential",
        overlap_source=SHORT_OVERLAP_SOURCE,
    )
    inter_manifest = pub.publish_matrix(
        SHORT_LEVELS,
        ["yup"],
        store_name="store_interleaved",
        order="interleaved",
        overlap_source=SHORT_OVERLAP_SOURCE,
    )
    legacy_manifest = pub.publish_legacy_level(
        SHORT_ZOOM_COARSE,
        SHORT_EXTENT_COARSE,
        store_name="store_legacy",
        overlap_source=SHORT_OVERLAP_SOURCE,
    )
    print(f"published {main_manifest['tile_count']} fixed tiles under short/store")
    print(f"interleaved store: {inter_manifest['tile_count']} tiles")
    print(f"legacy baseline: {legacy_manifest['tile_count']} tiles")
    inc = run_incremental_scenario(out)
    print(
        f"incremental scope: {inc['expected_republish_paths']} "
        f"changed={inc['actual_changed_tile_paths']} "
        f"elapsed={inc['incremental']['elapsed_s']}s"
    )
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    report = run_verification(args.out, run_incremental=not args.no_incremental)
    return 0 if report["all_passed"] else 1


def _cmd_render(args: argparse.Namespace) -> int:
    verifier = Verifier(Path(args.out))
    ds = build_short_sample()
    s1 = TileScheme(*ds.bounds, zoom=SHORT_ZOOM_COARSE, extent=SHORT_EXTENT_COARSE, overlap_source=SHORT_OVERLAP_SOURCE)
    s2 = TileScheme(*ds.bounds, zoom=SHORT_ZOOM_FINE, extent=SHORT_EXTENT_FINE, overlap_source=SHORT_OVERLAP_SOURCE)
    verifier._render_evidence(s1, s2)
    print("renders written to", verifier.renders)
    return 0


def _cmd_incremental(args: argparse.Namespace) -> int:
    report = run_incremental_scenario(Path(args.out))
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["scope_exact"] and report["all_other_tiles_unchanged"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m publishkit.cli",
        description="Local MVT publish entry with independent reading, rendering and clause verification.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_pub = sub.add_parser("publish", help="publish sample tile stores and the incremental scene")
    _add_out(p_pub)
    p_pub.set_defaults(func=_cmd_publish)

    p_ver = sub.add_parser("verify", help="run all clause checks and write verification_report.json")
    _add_out(p_ver)
    p_ver.add_argument("--no-incremental", action="store_true", help="skip the perf incremental scenario")
    p_ver.set_defaults(func=_cmd_verify)

    p_render = sub.add_parser("render", help="re-render PNG evidence from the published store")
    _add_out(p_render)
    p_render.set_defaults(func=_cmd_render)

    p_inc = sub.add_parser("incremental", help="run the incremental republish measurement")
    _add_out(p_inc)
    p_inc.set_defaults(func=_cmd_incremental)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
