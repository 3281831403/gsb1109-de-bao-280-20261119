"""Tile publishing pipeline.

The fixed path maps every source ring into one shared global integer grid per
zoom, clips in that grid, classifies rings on their integer area, and only
then encodes.  This gives:

* seam vertices that round to the same global integer in both adjacent tiles
  (no quantisation gap);
* explicit local-vs-whole degeneration decisions with provenance;
* deterministic bytes independent of job interleaving;
* both Y-axis conventions from the same canonical Y-up planning.

The ``legacy`` mode keeps the pre-fix behaviour as a labelled baseline:
source-space clipping to exact tile bounds followed by per-tile
``quantize_bounds`` encoding with degenerate filtering disabled.  It is used
by the verification report to show the failure class the new pipeline removes.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from shapely.geometry import box as shapely_box
from shapely.geometry.polygon import Polygon

from mapbox_vector_tile import encode as mvt_encode
from publishkit.grid import TileRef, TileScheme, snap_grid
from publishkit.independent_reader import read_tile_bytes
from publishkit.model import SourceDataset, SourceFeature

LAYER_NAME = "survey"
MANIFEST_NAME = "manifest.json"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class RingRecord:
    ring_id: str
    role: str
    area2_global: int
    vertices_global: list[list[int]]


@dataclass
class FeatureRecord:
    source_id: str
    kind: str
    written: bool
    numeric_id: int | None
    rings: list[RingRecord] = field(default_factory=list)
    dropped_whole_reason: str | None = None
    dropped_rings: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class TileRecord:
    z: int
    x: int
    y: int
    orientation: str
    mode: str
    path: str
    bytes_len: int
    sha256: str
    extent: int
    feature_count: int
    blank: bool
    blank_reason: str | None
    features: list[FeatureRecord]

    def to_dict(self, *, compact: bool = False) -> dict[str, Any]:
        data = asdict(self)
        if not compact:
            return data
        # Drop the hundreds of pure "no_intersection" candidate records that
        # a per-tile scan produces for large datasets; keep written features
        # and every degeneration event as provenance.
        kept: list[dict[str, Any]] = []
        for feature in self.features:
            fd = asdict(feature)
            meaningful_drop = fd.get("dropped_whole_reason") not in (None, "no_intersection")
            if fd["written"] or fd.get("dropped_rings") or meaningful_drop:
                kept.append(fd)
        data["features"] = kept
        return data


def update_store_manifest(store_dir: str | Path, records: list[TileRecord]) -> None:
    """Merge rebuilt tile records into an existing ``manifest.json``."""
    manifest_path = Path(store_dir) / MANIFEST_NAME
    if not manifest_path.exists():
        return
    manifest = json.loads(manifest_path.read_text())
    by_path = {t["path"]: t for t in manifest.get("tiles", [])}
    for record in records:
        by_path[record.path] = record.to_dict(compact=True)
    manifest["tiles"] = list(by_path.values())
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True))


class TilePublisher:
    """Publish one dataset into a local tile store directory."""

    def __init__(self, dataset: SourceDataset, out_dir: str | Path, layer: str = LAYER_NAME):
        self.dataset = dataset
        self.out_dir = Path(out_dir)
        self.layer = layer
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._numeric_ids = {f.source_id: i for i, f in enumerate(dataset.features)}

    # -- geometry mapping ---------------------------------------------------

    def scheme(self, zoom: int, extent: int, overlap_source: float = 0.5) -> TileScheme:
        return TileScheme(
            minx=self.dataset.bounds[0],
            miny=self.dataset.bounds[1],
            maxx=self.dataset.bounds[2],
            maxy=self.dataset.bounds[3],
            zoom=zoom,
            extent=extent,
            overlap_source=overlap_source,
        )

    def _global_shapely(self, feature: SourceFeature, scheme: TileScheme):
        """Build the source feature as a shapely polygon in global grid coords."""
        rings = []
        for ring in feature.rings:
            mapped = [scheme.to_global(x, y) for x, y in ring.closed()]
            rings.append(mapped)
        exterior = rings[0]
        holes = rings[1:]
        return Polygon(exterior, holes)

    # -- fixed path ---------------------------------------------------------

    def _plan_fixed_feature(
        self, feature: SourceFeature, scheme: TileScheme, ref: TileRef
    ) -> tuple[dict[str, Any] | None, FeatureRecord]:
        """Clip/snap/classify one source feature for one tile.

        Returns an encoder feature dict (in the orientation's input space) or
        ``None`` when the feature must be omitted from this tile, together
        with its provenance record.
        """
        record = FeatureRecord(
            source_id=feature.source_id,
            kind=feature.kind,
            written=False,
            numeric_id=self._numeric_ids.get(feature.source_id),
        )
        global_geom = self._global_shapely(feature, scheme)
        gx0, gy0, gx1, gy1 = scheme.tile_grid_rect(ref)
        clipped = global_geom.intersection(shapely_box(gx0, gy0, gx1, gy1))
        if clipped.is_empty:
            record.dropped_whole_reason = "no_intersection"
            return None, record

        components = list(clipped.geoms) if clipped.geom_type == "MultiPolygon" else [clipped]
        local_polygons: list[Polygon] = []
        saw_polygon_component = False

        for component in components:
            if component.geom_type != "Polygon":
                # A degenerate polygon can clip to a LineString/Point; that is
                # the exterior collapsing, not a valid area component.
                continue
            saw_polygon_component = True
            ext_global = [(snap_grid(gx), snap_grid(gy)) for gx, gy in list(component.exterior.coords)]
            if ext_global and ext_global[0] == ext_global[-1]:
                ext_global.pop()
            ext_area2 = _area2(ext_global)
            if len(ext_global) < 3 or ext_area2 == 0:
                # The exterior collapsed on this tile's grid: the whole item
                # has no area here -> remove the entire feature from the tile.
                record.dropped_whole_reason = (
                    "source_zero_area" if _source_area_is_zero(feature) else "zero_area_exterior_grid"
                )
                return None, record

            ext_local = [scheme.global_to_local_yup(gx, gy, ref) for gx, gy in ext_global]
            kept_holes_local: list[list[tuple[int, int]]] = []

            source_holes = feature.holes
            for hole_index, interior in enumerate(component.interiors):
                hole_global = [(snap_grid(gx), snap_grid(gy)) for gx, gy in list(interior.coords)]
                if hole_global and hole_global[0] == hole_global[-1]:
                    hole_global.pop()
                hole_area2 = _area2(hole_global)
                hole_id = (
                    source_holes[hole_index].ring_id
                    if hole_index < len(source_holes)
                    else f"{feature.source_id}:hole-{hole_index}"
                )
                if len(hole_global) < 3 or hole_area2 == 0:
                    # Local degeneration: drop only this inner ring.
                    record.dropped_rings.append(
                        {
                            "ring_id": hole_id,
                            "role": "hole",
                            "area2_global": hole_area2,
                            "reason": "zero_area_ring_grid",
                        }
                    )
                    continue
                record.rings.append(
                    RingRecord(
                        ring_id=hole_id,
                        role="hole",
                        area2_global=hole_area2,
                        vertices_global=[list(p) for p in hole_global],
                    )
                )
                kept_holes_local.append([scheme.global_to_local_yup(gx, gy, ref) for gx, gy in hole_global])

            record.rings.append(
                RingRecord(
                    ring_id=feature.exterior.ring_id if feature.exterior else f"{feature.source_id}:outer",
                    role="exterior",
                    area2_global=ext_area2,
                    vertices_global=[list(p) for p in ext_global],
                )
            )
            local_polygons.append(Polygon(ext_local, kept_holes_local))

        if not local_polygons:
            if not saw_polygon_component:
                record.dropped_whole_reason = (
                    "source_zero_area" if _source_area_is_zero(feature) else "zero_area_exterior_grid"
                )
            else:
                record.dropped_whole_reason = record.dropped_whole_reason or "no_area_after_grid"
            return None, record

        # The geometry is returned in canonical tile-local Y-up space;
        # ``build_tile_fixed`` reflects it for the ydown encoder path.
        geom = local_polygons[0] if len(local_polygons) == 1 else _multi(local_polygons)
        encoder_feature = {
            "geometry": geom,
            "properties": {"source_id": feature.source_id, "kind": feature.kind},
            "id": record.numeric_id if record.numeric_id is not None and record.numeric_id >= 0 else None,
        }
        record.written = True
        return encoder_feature, record

    def build_tile_fixed(
        self, scheme: TileScheme, ref: TileRef, orientation: str
    ) -> tuple[bytes, TileRecord, list[FeatureRecord]]:
        encoder_features: list[dict[str, Any]] = []
        records: list[FeatureRecord] = []
        for feature in self.dataset.features:
            enc_feature, record = self._plan_fixed_feature(feature, scheme, ref)
            records.append(record)
            if enc_feature is None:
                continue
            if orientation == "ydown":
                enc_feature["geometry"] = _yup_polygons_to_ydown(enc_feature["geometry"], scheme.extent)
            encoder_features.append(enc_feature)

        pbf = mvt_encode(
            {"name": self.layer, "features": encoder_features},
            default_options={
                "extents": scheme.extent,
                "y_coord_down": orientation == "ydown",
                "check_winding_order": True,
                "drop_degenerate_polygons": True,
            },
        )
        return pbf, self._make_record(ref, orientation, "fixed", pbf, records, scheme.extent), records

    # -- legacy baseline ----------------------------------------------------

    def build_tile_legacy(self, scheme: TileScheme, ref: TileRef) -> tuple[bytes, TileRecord]:
        """Naive uncoordinated path: source clip + per-tile quantize, no purge."""
        x0, y0, x1, y1 = scheme.tile_source_bounds(ref)
        clip_rect = shapely_box(x0, y0, x1, y1)
        encoder_features: list[dict[str, Any]] = []
        for feature in self.dataset.features:
            geom = self._global_shapely_source(feature)
            clipped = geom.intersection(clip_rect)
            if clipped.is_empty:
                continue
            encoder_features.append(
                {
                    "geometry": clipped,
                    "properties": {"source_id": feature.source_id, "kind": feature.kind},
                    "id": self._numeric_ids.get(feature.source_id),
                }
            )
        pbf = mvt_encode(
            {"name": self.layer, "features": encoder_features},
            default_options={
                "extents": scheme.extent,
                "quantize_bounds": (x0, y0, x1, y1),
                "y_coord_down": False,
                "check_winding_order": True,
                "drop_degenerate_polygons": False,
            },
        )
        # Legacy provenance is read back from the raw stream (what an
        # independent client actually gets).
        record = self._make_record(ref, "yup", "legacy", pbf, [], scheme.extent)
        return pbf, record

    def _global_shapely_source(self, feature: SourceFeature) -> Polygon:
        rings = [[list(p) for p in ring.closed()] for ring in feature.rings]
        return Polygon(rings[0], rings[1:])

    # -- writing / manifests ------------------------------------------------

    def _tile_relpath(self, ref: TileRef, orientation: str, mode: str) -> str:
        return f"{mode}_{orientation}/{ref.as_path()}"

    def _make_record(
        self,
        ref: TileRef,
        orientation: str,
        mode: str,
        pbf: bytes,
        feature_records: list[FeatureRecord],
        extent: int,
    ) -> TileRecord:
        reader = read_tile_bytes(pbf)
        layer = reader.layer(self.layer)
        feature_count = len(layer.features) if layer else 0
        blank_reason = None
        blank = feature_count == 0
        if blank:
            intersected = [r for r in feature_records if r.dropped_whole_reason != "no_intersection"]
            if feature_records and all(r.dropped_whole_reason == "no_intersection" for r in feature_records):
                blank_reason = "no_source_intersection"
            elif intersected and all(
                r.dropped_whole_reason in ("source_zero_area", "zero_area_exterior_grid", "no_area_after_grid")
                for r in intersected
            ):
                blank_reason = "all_parts_degenerate_on_grid"
            else:
                blank_reason = "empty_layer"
        rel = self._tile_relpath(ref, orientation, mode)
        return TileRecord(
            z=ref.z,
            x=ref.x,
            y=ref.y,
            orientation=orientation,
            mode=mode,
            path=rel,
            bytes_len=len(pbf),
            sha256=sha256_bytes(pbf),
            extent=extent,
            feature_count=feature_count,
            blank=blank,
            blank_reason=blank_reason,
            features=feature_records,
        )

    def write_tile(self, record: TileRecord, pbf: bytes) -> Path:
        path = self.out_dir / record.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(pbf)
        return path

    def publish_matrix(
        self,
        levels: list[tuple[int, int]],
        orientations: list[str],
        *,
        store_name: str = "store",
        order: str = "sequential",
        overlap_source: float = 0.5,
        write_manifest: bool = True,
    ) -> dict[str, Any]:
        """Publish every tile of ``levels`` for each orientation.

        ``order="interleaved"`` round-robins the ``(orientation, level)`` job
        streams so generation order mixes axes and zoom levels.
        """
        store_dir = self.out_dir / store_name
        store_dir.mkdir(parents=True, exist_ok=True)
        publisher = TilePublisher(self.dataset, store_dir, layer=self.layer)

        streams: list[list[tuple[TileScheme, TileRef, str]]] = []
        for orientation in orientations:
            for zoom, extent in levels:
                scheme = publisher.scheme(zoom, extent, overlap_source)
                refs = scheme.all_tiles()
                streams.append([(scheme, ref, orientation) for ref in refs])

        if order == "interleaved":
            jobs: list[tuple[TileScheme, TileRef, str]] = []
            cursors = [0] * len(streams)
            while True:
                progressed = False
                for si, stream in enumerate(streams):
                    if cursors[si] < len(stream):
                        jobs.append(stream[cursors[si]])
                        cursors[si] += 1
                        progressed = True
                if not progressed:
                    break
        elif order == "sequential":
            jobs = [job for stream in streams for job in stream]
        else:
            raise ValueError(f"unknown order {order!r}")

        records: list[TileRecord] = []
        for scheme, ref, orientation in jobs:
            pbf, record, _ = publisher.build_tile_fixed(scheme, ref, orientation)
            record.path = f"{orientation}/{ref.as_path()}"
            record.mode = "fixed"
            record.extent = scheme.extent
            publisher.write_tile(record, pbf)
            records.append(record)

        manifest = {
            "dataset": self.dataset.name,
            "bounds": list(self.dataset.bounds),
            "layer": self.layer,
            "order": order,
            "levels": [{"zoom": z, "extent": e} for z, e in levels],
            "orientations": orientations,
            "overlap_source": overlap_source,
            "tile_count": len(records),
            "tiles": [r.to_dict(compact=True) for r in records],
        }
        if write_manifest:
            (store_dir / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2, sort_keys=True))
        return manifest

    def publish_legacy_level(
        self, zoom: int, extent: int, *, store_name: str = "store_legacy", overlap_source: float = 0.5
    ) -> dict[str, Any]:
        store_dir = self.out_dir / store_name
        store_dir.mkdir(parents=True, exist_ok=True)
        publisher = TilePublisher(self.dataset, store_dir, layer=self.layer)
        scheme = publisher.scheme(zoom, extent, overlap_source)
        records = []
        for ref in scheme.all_tiles():
            pbf, record = publisher.build_tile_legacy(scheme, ref)
            record.path = f"yup/{ref.as_path()}"
            record.extent = extent
            publisher.write_tile(record, pbf)
            records.append(record)
        manifest = {
            "dataset": self.dataset.name,
            "layer": self.layer,
            "mode": "legacy",
            "level": {"zoom": zoom, "extent": extent},
            "tile_count": len(records),
            "tiles": [r.to_dict(compact=True) for r in records],
        }
        (store_dir / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2, sort_keys=True))
        return manifest

    def republish_refs(
        self,
        dataset: SourceDataset,
        scheme: TileScheme,
        refs: list[TileRef],
        *,
        orientation: str = "yup",
        store_name: str = "store",
    ) -> list[TileRecord]:
        """Rebuild only ``refs`` from ``dataset`` inside an existing store."""
        publisher = TilePublisher(dataset, self.out_dir / store_name, layer=self.layer)
        records = []
        for ref in refs:
            pbf, record, _ = publisher.build_tile_fixed(scheme, ref, orientation)
            record.path = f"{orientation}/{ref.as_path()}"
            record.mode = "fixed"
            record.extent = scheme.extent
            publisher.write_tile(record, pbf)
            records.append(record)
        return records


def _area2(points: list[tuple[int, int]]) -> int:
    total = 0
    for i, (x1, y1) in enumerate(points):
        x2, y2 = points[(i + 1) % len(points)]
        total += x1 * y2 - x2 * y1
    return total


def _source_area_is_zero(feature: SourceFeature) -> bool:
    exterior = feature.exterior
    if exterior is None or len(exterior.points) < 3:
        return True
    return abs(_float_area2(exterior.closed())) == 0.0


def _float_area2(points) -> float:
    total = 0.0
    n = len(points)
    for i in range(n):
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % n]
        total += x1 * y2 - x2 * y1
    return total


def _multi(polygons: list[Polygon]):
    from shapely.geometry import MultiPolygon

    return MultiPolygon(polygons)


def _yup_polygons_to_ydown(shape, extent: int):
    """Reflect tile-local Y-up polygon coordinates into Y-down input space."""
    from shapely.ops import transform as shapely_transform

    def fn(x, y, z=None):
        return x, extent - y

    return shapely_transform(fn, shape)
