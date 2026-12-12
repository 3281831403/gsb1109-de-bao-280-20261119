"""Real raster rendering for item-by-item visual review.

The renderer consumes :class:`publishkit.independent_reader.ReadTile` output
(our own wire/command implementation) and rasterises polygons with Pillow's
scanline filler into PNG images.  It also provides pixel metrics for the seam
band so a two-pixel uncovered ("purple seam") defect can be measured rather
than guessed.

The diagnostic palette uses purple as the uncovered/base colour: any gap left
by inconsistent seam quantisation shows up as purple pixels along the shared
boundary.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from publishkit.independent_reader import ReadFeature, ReadTile, Ring

# Diagnostic palette.
COLOR_BG = (128, 0, 128)  # purple: uncovered base / seam symptom colour
COLOR_LAND = (232, 212, 168)  # tan: coast exterior
COLOR_ISLAND = (76, 175, 80)  # green: independent islands / faces
COLOR_WATER = (79, 195, 247)  # light blue: hole rings (lakes/bays)
COLOR_DEGEN_LINE = (255, 0, 128)  # magenta-red: zero-area ring drawn as a line
COLOR_GRID = (40, 40, 40)
COLOR_SEAM = (255, 255, 255)

LAND_KINDS = {"coast"}
ISLAND_KINDS = {"island", "zero_island", "face", "face-refined"}


@dataclass
class PolygonGroup:
    exterior: Ring
    holes: list[Ring]


def group_rings(feature: ReadFeature) -> tuple[list[PolygonGroup], list[Ring]]:
    """Independent winding grouping of a polygon feature's raw rings.

    Mirrors the MVT ring hierarchy rule with the sign of the raw integer ring
    area (the first non-zero ring sets the winding; same sign starts a new
    polygon, opposite sign is a hole).  Zero-area rings are returned
    separately so callers can render them as lines.
    """
    groups: list[PolygonGroup] = []
    degenerate: list[Ring] = []
    winding = 0
    current: PolygonGroup | None = None
    for ring in feature.rings:
        if ring.zero_area:
            degenerate.append(ring)
            continue
        sign = 1 if ring.area2 > 0 else -1
        if winding == 0:
            winding = sign
        if sign == winding:
            current = PolygonGroup(exterior=ring, holes=[])
            groups.append(current)
        elif current is not None:
            current.holes.append(ring)
        else:
            # Opposite-sign ring before any exterior: treat as exterior to be
            # robust to unusual authoring; the publisher never produces this.
            current = PolygonGroup(exterior=ring, holes=[])
            groups.append(current)
    return groups, degenerate


def _scale_point(point, extent: int, size: int, ox: int = 0, oy: int = 0) -> tuple[int, int]:
    x, y = point
    return int(round(x * size / extent)) + ox, int(round(y * size / extent)) + oy


def _feature_fill(kind: str) -> tuple[int, int, int]:
    if kind in LAND_KINDS:
        return COLOR_LAND
    if kind in ISLAND_KINDS:
        return COLOR_ISLAND
    return COLOR_LAND


def draw_read_tile(
    image: Image.Image,
    draw: ImageDraw.ImageDraw,
    tile: ReadTile,
    *,
    size: int,
    origin: tuple[int, int] = (0, 0),
    draw_labels: bool = False,
    font=None,
) -> None:
    """Draw one independent-read tile onto an existing RGB image."""
    layer = tile.layer("survey")
    if layer is None:
        return
    extent = layer.extent
    ox, oy = origin
    for feature in layer.features:
        if feature.type_name != "Polygon":
            # Point/line features are not part of the seam sample; draw lines
            # as polylines so they remain reviewable.
            if feature.points:
                pts = [_scale_point(p, extent, size, ox, oy) for p in feature.points]
                if len(pts) >= 2:
                    draw.line(pts, fill=COLOR_DEGEN_LINE, width=1)
            continue
        groups, degenerate = group_rings(feature)
        fill = _feature_fill(str(feature.properties.get("kind", "")))
        for group in groups:
            ext_pts = [_scale_point(p, extent, size, ox, oy) for p in group.exterior.points]
            if len(ext_pts) >= 3:
                draw.polygon(ext_pts, fill=fill)
            for hole in group.holes:
                hole_pts = [_scale_point(p, extent, size, ox, oy) for p in hole.points]
                if len(hole_pts) >= 3:
                    draw.polygon(hole_pts, fill=COLOR_WATER)
        for ring in degenerate:
            pts = [_scale_point(p, extent, size, ox, oy) for p in ring.points]
            if len(pts) == 1:
                draw.point(pts, fill=COLOR_DEGEN_LINE)
            elif len(pts) >= 2:
                draw.line(
                    pts + [pts[0]] if ring.area2 == 0 and pts[0] != pts[-1] else pts, fill=COLOR_DEGEN_LINE, width=2
                )
        if draw_labels and feature.source_id:
            # Label at the first exterior vertex centroid-ish.
            all_pts = feature.rings[0].points if feature.rings else []
            if all_pts:
                cx = sum(p[0] for p in all_pts) // len(all_pts)
                cy = sum(p[1] for p in all_pts) // len(all_pts)
                lx, ly = _scale_point((cx, cy), extent, size, ox, oy)
                draw.text((lx + 2, ly + 2), feature.source_id, fill=(0, 0, 0), font=font)


def render_tile(tile: ReadTile, size: int = 256, *, background=COLOR_BG) -> Image.Image:
    image = Image.new("RGB", (size, size), background)
    draw = ImageDraw.Draw(image)
    draw_read_tile(image, draw, tile, size=size)
    return image


def render_mosaic(
    tiles: dict[tuple[int, int], ReadTile],
    *,
    n: int,
    size_per_tile: int = 256,
    background=COLOR_BG,
    draw_labels: bool = False,
) -> Image.Image:
    """Stitch a full ``n x n`` slippy tile grid (y=0 top)."""
    canvas = Image.new("RGB", (n * size_per_tile, n * size_per_tile), background)
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default() if draw_labels else None
    for (x, y), tile in tiles.items():
        draw_read_tile(
            canvas,
            draw,
            tile,
            size=size_per_tile,
            origin=(x * size_per_tile, y * size_per_tile),
            draw_labels=draw_labels,
            font=font,
        )
    # Grid lines.
    for i in range(n + 1):
        draw.line([(i * size_per_tile, 0), (i * size_per_tile, n * size_per_tile)], fill=COLOR_GRID, width=1)
        draw.line([(0, i * size_per_tile), (n * size_per_tile, i * size_per_tile)], fill=COLOR_GRID, width=1)
    return canvas


def render_seam_pair(
    left: ReadTile,
    right: ReadTile,
    *,
    size: int = 256,
    seam_x_px: int | None = None,
    background=COLOR_BG,
    mark_seam: bool = False,
    right_origin_x: int | None = None,
) -> tuple[Image.Image, int]:
    """Render the two adjacent seam tiles side by side in one plane.

    Returns the canvas and the x pixel column of the shared seam.  When
    ``right_origin_x`` is given (in canvas pixels) the right tile is drawn at
    that offset instead of ``size``; the verification uses this to inject a
    known two-pixel uncoordinated-grid gap and prove the seam metric detects
    it.
    """
    canvas = Image.new("RGB", (2 * size, size), background)
    draw = ImageDraw.Draw(canvas)
    draw_read_tile(canvas, draw, left, size=size, origin=(0, 0))
    right_ox = size if right_origin_x is None else right_origin_x
    draw_read_tile(canvas, draw, right, size=size, origin=(right_ox, 0))
    seam_x = size if seam_x_px is None else seam_x_px
    if mark_seam:
        draw.line([(seam_x, 0), (seam_x, size)], fill=COLOR_SEAM, width=1)
    return canvas, seam_x


def count_color_in_band(
    image: Image.Image,
    color: tuple[int, int, int],
    *,
    x0: int,
    x1: int,
    y0: int,
    y1: int,
    tolerance: int = 12,
) -> int:
    """Count pixels close to ``color`` inside the inclusive-ish rectangle."""
    rgb = image.convert("RGB")
    width, height = rgb.size
    x0, x1 = max(0, x0), min(width - 1, x1)
    y0, y1 = max(0, y0), min(height - 1, y1)
    count = 0
    px = rgb.load()
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            r, g, b = px[x, y]
            if abs(r - color[0]) <= tolerance and abs(g - color[1]) <= tolerance and abs(b - color[2]) <= tolerance:
                count += 1
    return count


def seam_purple_metrics(image: Image.Image, seam_x: int, y0: int, y1: int, band_half: int = 2) -> dict:
    """Measure the purple uncovered seam around ``seam_x`` over a Y range."""
    x0 = seam_x - band_half
    x1 = seam_x + band_half
    total_band_pixels = (x1 - x0 + 1) * (y1 - y0 + 1)
    purple = count_color_in_band(image, COLOR_BG, x0=x0, x1=x1, y0=y0, y1=y1)
    # Per-column purple counts to estimate seam width.
    per_column = {x: count_color_in_band(image, COLOR_BG, x0=x, x1=x, y0=y0, y1=y1) for x in range(x0, x1 + 1)}
    max_col = max(per_column.values(), default=0)
    return {
        "seam_x_px": seam_x,
        "band": [x0, x1, y0, y1],
        "band_half": band_half,
        "purple_pixels": purple,
        "band_pixels": total_band_pixels,
        "purple_fraction": round(purple / total_band_pixels, 6) if total_band_pixels else 0.0,
        "max_column_purple": max_col,
        "per_column_purple": {str(k): v for k, v in per_column.items()},
    }


def save_image(image: Image.Image, path: str | Path) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    image.save(p)
    return p


def render_source_grid(dataset, scheme, *, size_per_tile: int = 256, draw_labels: bool = True) -> Image.Image:
    """Render the original source dataset on the scheme's tile grid.

    This is the "original usable grid" reference image: source rings are mapped
    through the same scheme transform and drawn with the diagnostic palette;
    tile and seam lines are overlaid.
    """
    n = scheme.n
    size = n * size_per_tile
    image = Image.new("RGB", (size, size), COLOR_BG)
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default() if draw_labels else None

    def px(gx: float, gy_up: float) -> tuple[int, int]:
        x = int(round(gx / scheme.extent * size_per_tile))
        y = int(round((n * scheme.extent - gy_up) / scheme.extent * size_per_tile))
        return x, y

    for feature in dataset.features:
        fill = _feature_fill(feature.kind)
        for ring in feature.rings:
            pts = [px(*scheme.to_global(x, y)) for x, y in ring.closed()]
            if ring.role == "hole":
                if len(pts) >= 3:
                    draw.polygon(pts, fill=COLOR_WATER)
            else:
                if len(pts) >= 3:
                    draw.polygon(pts, fill=fill)
        if draw_labels:
            ext = feature.exterior
            if ext is not None:
                cx = sum(p[0] for p in ext.points) / len(ext.points)
                cy = sum(p[1] for p in ext.points) / len(ext.points)
                lx, ly = px(*scheme.to_global(cx, cy))
                draw.text((lx + 2, ly + 2), feature.source_id, fill=(0, 0, 0), font=font)

    for i in range(n + 1):
        pos = i * size_per_tile
        draw.line([(pos, 0), (pos, size)], fill=COLOR_GRID, width=1)
        draw.line([(0, pos), (size, pos)], fill=COLOR_GRID, width=1)
    # Highlight the projection seam between columns n//2-1 and n//2.
    seam = (n // 2) * size_per_tile
    draw.line([(seam, 0), (seam, size)], fill=COLOR_SEAM, width=2)
    return image
