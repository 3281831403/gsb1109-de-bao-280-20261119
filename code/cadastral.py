"""Composite palette masks into a cadastral classification.

A palette mask is a PNG image of colour type 3 whose pixel values are
indices into that image's palette.  Every tile has its own
index-to-class table, so the same palette colour can denote different
business classes in different tiles.

Tiles are positioned by an origin and a coverage rectangle and are
resolved by a fixed priority.  At each position the highest-priority
tile with a *known* class wins.  The following rules are important:

* a transparent palette entry (alpha 0) never hides a class below it;
* an index without a class in its tile is *unknown* and also does not
  hide a class below it, but its evidence is retained;
* ``unknown`` and ``transparent`` are distinct states;
* a position with no tile coverage is ``undefined``, which is also
  distinct from ``transparent``.

Only palette indices and mapping tables are used, so a tile can be
updated after its source PNG has been deleted.  An update recomputes
only the cells whose tile evidence uses one of the changed indices;
every other cell keeps its result and source object.

Coordinates are ``(x, y)`` in the composite canvas.  A tile's origin is
normally ``(0, 0)`` but may be offset to model partly overlapping
tiles.
"""

import collections

import png


KNOWN = "known"
UNKNOWN = "unknown"
TRANSPARENT = "transparent"
UNDEFINED = "undefined"

def _colour_alpha(colour):
    return colour[3] if len(colour) == 4 else 255


class PaletteMask:
    """The indices and palette read from one palette PNG.

    `source` may be a filename, a file-like object, PNG bytes, or an
    existing :class:`PaletteMask`.  The image is read immediately and
    the source is not needed again.
    """

    def __init__(self, source):
        if isinstance(source, PaletteMask):
            self.width = source.width
            self.height = source.height
            self.indices = [list(row) for row in source.indices]
            self.palette = list(source.palette)
            return

        if isinstance(source, (bytes, bytearray)):
            reader = png.Reader(bytes=bytes(source))
        elif hasattr(source, "read"):
            reader = png.Reader(file=source)
        else:
            reader = png.Reader(filename=source)
        width, height, rows, info = reader.read()
        if "palette" not in info:
            raise ValueError("palette mask must be a colour type 3 PNG")
        if info.get("bitdepth", 8) > 8:
            raise ValueError("palette mask bitdepth must be at most 8")

        self.width = width
        self.height = height
        self.indices = [list(row) for row in rows]
        self.palette = [
            tuple(colour) if len(colour) == 4 else tuple(colour) + (255,)
            for colour in info["palette"]
        ]
        for row in self.indices:
            if len(row) != width:
                raise ValueError("palette mask row has the wrong width")

    @classmethod
    def from_png(cls, source):
        return cls(source)

    def index(self, x, y):
        return self.indices[y][x]

    def colour(self, index):
        if 0 <= index < len(self.palette):
            return self.palette[index]
        return None

    def is_transparent(self, index):
        colour = self.colour(index)
        return colour is not None and _colour_alpha(colour) == 0


class Tile:
    """A positioned palette mask and its own index-to-class table.

    `mapping` maps palette indices to business classes.  A missing index
    is unknown.  A palette entry with alpha 0 is transparent, even when
    the same index also has a mapping (transparency takes precedence).

    `origin` is the tile's ``(x, y)`` position in the composite canvas.
    """

    def __init__(self, name, mask, mapping=None, origin=(0, 0)):
        if not isinstance(name, str):
            raise TypeError("tile name must be a string")
        if not isinstance(mask, PaletteMask):
            mask = PaletteMask(mask)
        self.name = name
        self.mask = mask
        self.origin = tuple(origin)
        if len(self.origin) != 2:
            raise ValueError("origin must be an (x, y) pair")
        if self.origin[0] < 0 or self.origin[1] < 0:
            raise ValueError("origin must be non-negative")
        self._mapping = {}
        for index, class_ in (mapping or {}).items():
            self.set_class(index, class_)

    @classmethod
    def from_png(cls, name, source, mapping=None, origin=(0, 0)):
        return cls(name, PaletteMask(source), mapping=mapping, origin=origin)

    @property
    def width(self):
        return self.mask.width

    @property
    def height(self):
        return self.mask.height

    @property
    def x(self):
        return self.origin[0]

    @property
    def y(self):
        return self.origin[1]

    @property
    def palette(self):
        return list(self.mask.palette)

    @property
    def indices(self):
        return self.mask.indices

    @property
    def mapping(self):
        return dict(self._mapping)

    def set_class(self, index, class_):
        """Set or (with ``class_ is None``) revoke one index mapping."""
        index = int(index)
        if index < 0:
            raise ValueError("palette index must be non-negative")
        if class_ is None:
            self._mapping.pop(index, None)
        else:
            self._mapping[index] = class_

    def class_at(self, index):
        return self._mapping.get(index)

    def colour(self, index):
        return self.mask.colour(index)

    def is_transparent(self, index):
        return self.mask.is_transparent(index)

    def covers(self, x, y):
        return (self.x <= x < self.x + self.width and
                self.y <= y < self.y + self.height)

    def index_at(self, x, y):
        return self.mask.indices[y - self.y][x - self.x]

    def classify(self, index):
        """Return ``(status, class, colour)`` for one tile index."""
        colour = self.colour(index)
        if self.is_transparent(index):
            return TRANSPARENT, None, colour
        if index in self._mapping:
            return KNOWN, self._mapping[index], colour
        return UNKNOWN, None, colour


class Cell(dict):
    """One resolved position.

    The object behaves like a dictionary (``cell["class_"]``,
    ``cell.get("previous")``) and also exposes the same names as
    attributes (``cell.class_``, ``cell.source``).  States are:

    ``known``
        A class was found.  `source` identifies the tile and index that
        supplied it.  `covered` identifies the highest-priority
        non-known evidence above it, if any.
    ``unknown``
        There is opaque unknown evidence but no known class anywhere.
    ``transparent``
        Every covering tile contributes only a transparent entry.
    ``undefined``
        No tile covers the position.

    `previous` is the cell from before the most recent mapping update
    and `history` holds earlier cells, oldest first.  `covered` is the
    highest-priority non-known evidence above the effective source;
    `occluded` lists every such covering entry, highest priority first.
    """

    _fields = (
        "x", "y", "status", "class_", "source", "covered", "occluded",
        "candidates", "previous", "history",
    )

    def __init__(self, x, y, status, class_=None, source=None,
                 covered=None, occluded=(), candidates=None, previous=None,
                 history=()):
        super().__init__(
            x=x, y=y, status=status, class_=class_, source=source,
            covered=covered, occluded=list(occluded),
            candidates=list(candidates or ()),
            previous=previous, history=tuple(history),
        )

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)

    def __setattr__(self, name, value):
        if name in self._fields:
            self[name] = value
        else:
            object.__setattr__(self, name, value)

    @property
    def label(self):
        return self["class_"]

    def to_dict(self, include_history=False):
        result = dict(self)
        if not include_history:
            result.pop("history", None)
        return result


def _candidate(tile, index, status, class_, colour):
    return dict(
        tile=tile.name, index=index, position=tile.priority,
        status=status, class_=class_, colour=colour,
    )


class Composite:
    """A fixed-priority stack of positioned tiles.

    `tiles` are given in ascending priority (last wins).  An optional
    `priority` sequence of tile names or :class:`Tile` objects overrides
    that order and is given highest priority first.  `arrival` records
    the processing order, ``'left'`` (lowest first) or ``'right'``
    (highest first); it does not affect the resolved result or sources.

    `size` is an optional ``(width, height)`` canvas.  Without it the
    canvas is the union of all tile rectangles.  `width` and `height`
    may be supplied separately instead.
    """

    def __init__(self, tiles, size=None, priority=None, arrival="left",
                 width=None, height=None):
        if arrival not in ("left", "right"):
            raise ValueError("arrival must be 'left' or 'right'")
        tiles = list(tiles)
        if not tiles:
            raise ValueError("at least one tile is required")
        if priority is not None:
            by_name = {}
            for tile in tiles:
                by_name[tile.name] = tile
            ordered = []
            for item in priority:
                if isinstance(item, Tile):
                    item = item.name
                try:
                    ordered.append(by_name[item])
                except KeyError:
                    raise ValueError("unknown tile in priority: %r" % (item,))
            for tile in tiles:
                if tile not in ordered:
                    ordered.append(tile)
            tiles = list(reversed(ordered))
        for position, tile in enumerate(tiles, 1):
            tile.priority = position

        self.tiles = tiles
        self.arrival = arrival
        self._by_name = {tile.name: tile for tile in tiles}
        if len(self._by_name) != len(tiles):
            raise ValueError("tile names must be unique")

        if size is not None:
            if len(size) != 2:
                raise ValueError("size must be a (width, height) pair")
            width, height = size
        if width is None:
            width = max(tile.x + tile.width for tile in tiles)
        if height is None:
            height = max(tile.y + tile.height for tile in tiles)
        if width < 0 or height < 0:
            raise ValueError("composite size must be non-negative")
        self.width = int(width)
        self.height = int(height)

        self.revision = 0
        self.last_recomputed = []
        self._cells = {}
        for y in range(self.height):
            for x in range(self.width):
                self._cells[(x, y)] = self._resolve(x, y)
        self.last_recomputed = sorted(self._cells)

    @classmethod
    def from_masks(cls, masks, arrival="left", **kwargs):
        """Build tiles from an iterable of ``(name, source, mapping)``."""
        tiles = []
        for item in masks:
            if isinstance(item, Tile):
                tiles.append(item)
                continue
            if len(item) == 2:
                tile_name, source = item
                mapping = None
            else:
                tile_name, source, mapping = item
            tiles.append(Tile.from_png(tile_name, source, mapping))
        return cls(tiles, arrival=arrival, **kwargs)

    def tile(self, name):
        if isinstance(name, Tile):
            return name
        try:
            return self._by_name[name]
        except KeyError:
            raise KeyError("no such tile: %r" % (name,))

    def _evidence(self, x, y):
        if self.arrival == "left":
            tiles = self.tiles
        else:
            tiles = list(reversed(self.tiles))
        result = []
        for tile in tiles:
            if not tile.covers(x, y):
                continue
            index = tile.index_at(x, y)
            status, class_, colour = tile.classify(index)
            result.append(_candidate(tile, index, status, class_, colour))
        return result

    def _resolve(self, x, y):
        evidence = self._evidence(x, y)
        known = [item for item in evidence if item["status"] == KNOWN]
        if known:
            source = max(known, key=lambda item: item["position"])
            status = KNOWN
            class_ = source["class_"]
        else:
            source = None
            class_ = None
            if any(item["status"] == UNKNOWN for item in evidence):
                status = UNKNOWN
            elif evidence:
                status = TRANSPARENT
            else:
                status = UNDEFINED

        covered = None
        occluded = []
        if source is not None:
            above = [
                item for item in evidence
                if item["position"] > source["position"]
            ]
        else:
            above = list(evidence)
        non_known = [
            item for item in above if item["status"] != KNOWN
        ]
        if non_known:
            occluded = [dict(item) for item in sorted(
                non_known, key=lambda item: item["position"], reverse=True)]
            covered = occluded[0]

        return Cell(
            x=x, y=y, status=status, class_=class_,
            source=dict(source) if source is not None else None,
            covered=covered, occluded=occluded,
            candidates=sorted(evidence, key=lambda item: item["position"]),
        )

    def cell(self, x, y):
        """Return the current :class:`Cell` at ``(x, y)``.

        The returned object is the stored cell, so an unaffected cell
        retains identity across mapping updates.
        """
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise IndexError("position outside composite")
        return self._cells[(x, y)]

    inspect = cell

    def previous(self, x, y):
        return self.cell(x, y)["previous"]

    def history(self, x, y):
        return self.cell(x, y)["history"]

    def class_at(self, x, y):
        return self.cell(x, y)["class_"]

    def status_at(self, x, y):
        return self.cell(x, y)["status"]

    def classes(self):
        """Return a row-major list of effective class values."""
        return [
            [self._cells[(x, y)]["class_"] for x in range(self.width)]
            for y in range(self.height)
        ]

    classification = classes
    result = classes

    def statuses(self):
        """Return a row-major list of status strings."""
        return [
            [self._cells[(x, y)]["status"] for x in range(self.width)]
            for y in range(self.height)
        ]

    status = statuses

    def sources(self):
        """Return a row-major list of source dictionaries (or ``None``)."""
        return [
            [self._cells[(x, y)]["source"] for x in range(self.width)]
            for y in range(self.height)
        ]

    def covered(self):
        """Return the topmost covering evidence for each position."""
        return [
            [self._cells[(x, y)]["covered"] for x in range(self.width)]
            for y in range(self.height)
        ]

    def colours(self):
        """Return the effective source's original palette colour."""
        return [
            [
                (cell["source"] or {}).get("colour")
                for cell in (
                    self._cells[(x, y)] for x in range(self.width)
                )
            ]
            for y in range(self.height)
        ]

    colors = colours

    def counts(self):
        """Count positions by status."""
        counts = collections.Counter(
            cell["status"] for cell in self._cells.values()
        )
        for status in (KNOWN, UNKNOWN, TRANSPARENT, UNDEFINED):
            counts.setdefault(status, 0)
        return counts

    def positions_for(self, tile, indices=None):
        """Positions where `tile` references one of `indices`.

        The default is every index used by the tile.  Transparent
        entries are included because their alpha still contributes
        evidence, but fully outside-canvas positions are not.
        """
        tile = self.tile(tile)
        if indices is None:
            indices = set()
            for row in tile.indices:
                indices.update(row)
        else:
            indices = set(int(index) for index in indices)
        positions = []
        for y in range(self.height):
            for x in range(self.width):
                if tile.covers(x, y) and tile.index_at(x, y) in indices:
                    positions.append((x, y))
        return positions

    def affected(self, tile, indices=None):
        """Alias for :meth:`positions_for`."""
        return self.positions_for(tile, indices)

    def update_mapping(self, tile, changes):
        """Commit new index mappings for one tile.

        `changes` maps indices to classes; ``None`` revokes a mapping.
        Only cells whose evidence in `tile` uses a changed index are
        recomputed.  Every other cell keeps its result and source
        object.  Returns the list of recomputed ``(x, y)`` positions.
        """
        tile = self.tile(tile)
        changes = {int(index): class_ for index, class_ in changes.items()}
        effective = {
            index: class_ for index, class_ in changes.items()
            if tile.class_at(index) != class_
        }
        if not effective:
            self.last_recomputed = []
            return []

        for index, class_ in effective.items():
            tile.set_class(index, class_)

        positions = self.positions_for(tile, effective)
        previous = {position: self._cells[position] for position in positions}

        recomputed = []
        for x, y in positions:
            old = previous[(x, y)]
            new = self._resolve(x, y)
            new["previous"] = old
            new["history"] = old["history"] + (old,)
            self._cells[(x, y)] = new
            recomputed.append((x, y))

        self.revision += 1
        self.last_recomputed = recomputed
        return list(recomputed)

    def set_mapping(self, tile, mapping, replace=False):
        """Commit a whole mapping for one tile.

        With ``replace=True`` mappings not present in `mapping` are
        revoked.  Only the changed indices are recomputed.
        """
        tile = self.tile(tile)
        if replace:
            changes = {
                index: None for index in tile.mapping
                if index not in mapping
            }
            changes.update(mapping)
        else:
            changes = dict(mapping)
        return self.update_mapping(tile, changes)

    def revoke(self, tile, index):
        """Revoke one tile index mapping and recompute its cells."""
        return self.update_mapping(tile, {index: None})

    def rows(self):
        """Yield the class rows, then the status rows."""
        yield self.classes()
        yield self.statuses()

    def write_png(self, outfile, palette=None):
        """Write the effective classification as a palette PNG.

        Class values must be hashable.  A `palette` may map class values
        to RGB/RGBA tuples; otherwise colours are assigned in order of
        first appearance.  Undefined and class-less cells use a
        transparent entry.
        """
        classes = [
            class_ for row in self.classes() for class_ in row
            if class_ is not None
        ]
        if palette is None:
            palette = _default_palette(classes)
        else:
            palette = dict(palette)
            missing = [class_ for class_ in classes
                       if class_ not in palette]
            palette.update(_default_palette(missing))
        index_of = {}
        rgba = []
        for class_, colour in palette.items():
            index_of[class_] = len(rgba)
            rgba.append(_rgba(colour))
        transparent_index = len(rgba)
        rgba.append((0, 0, 0, 0))
        values = [
            [index_of[class_] if class_ is not None else transparent_index
             for class_ in row]
            for row in self.classes()
        ]
        writer = png.Writer(
            self.width, self.height, palette=rgba, bitdepth=8)
        writer.write(outfile, values)

    def write_colour_png(self, outfile):
        """Write a palette PNG of the effective source's original colour.

        Positions without a source use a transparent entry.  Original
        colours are kept even when several classes share a colour.
        """
        colours = []
        entries = {}
        for row in self.colours():
            for colour in row:
                if colour is None:
                    continue
                colour = _rgba(colour)
                if colour not in entries:
                    entries[colour] = len(colours)
                    colours.append(colour)
        transparent_index = len(colours)
        colours.append((0, 0, 0, 0))
        values = [
            [entries[_rgba(colour)] if colour is not None
             else transparent_index
             for colour in row]
            for row in self.colours()
        ]
        writer = png.Writer(
            self.width, self.height, palette=colours, bitdepth=8)
        writer.write(outfile, values)


def _rgba(colour):
    colour = tuple(colour)
    if len(colour) == 3:
        return colour + (255,)
    if len(colour) != 4:
        raise ValueError("palette colour must have 3 or 4 values")
    return colour


def _default_palette(classes):
    ordered = []
    for class_ in classes:
        if class_ not in ordered:
            ordered.append(class_)
    palette = {}
    for number, class_ in enumerate(ordered):
        r = (number * 73 + 17) % 256
        g = (number * 151 + 43) % 256
        b = (number * 199 + 89) % 256
        palette[class_] = (r, g, b)
    return palette


def composite(tiles, **kwargs):
    """Convenience wrapper for :class:`Composite`."""
    return Composite(tiles, **kwargs)


compose = composite


def compose_masks(left, right, left_mapping=None, right_mapping=None,
                  priority=None, arrival="left", **kwargs):
    """Composite two palette PNGs into a cadastral classification."""
    tiles = [
        Tile.from_png("left", left, left_mapping),
        Tile.from_png("right", right, right_mapping),
    ]
    return Composite(
        tiles,
        priority=priority if priority is not None else ["right", "left"],
        arrival=arrival,
        **kwargs
    )


def _load_json(path):
    import json

    if path is None:
        return None
    with open(path, "r", encoding="utf-8") as stream:
        return json.load(stream)


def _dump(composite_obj):
    classes = composite_obj.classes()
    statuses = composite_obj.statuses()
    sources = composite_obj.sources()
    covered = composite_obj.covered()
    return dict(
        width=composite_obj.width,
        height=composite_obj.height,
        arrival=composite_obj.arrival,
        palette=[
            dict(tile=tile.name, origin=list(tile.origin),
                 palette=[list(colour) for colour in tile.palette],
                 mapping={str(index): class_
                          for index, class_ in tile.mapping.items()})
            for tile in composite_obj.tiles
        ],
        classes=classes,
        statuses=statuses,
        sources=sources,
        covered=covered,
        counts=dict(composite_obj.counts()),
    )


def main(argv=None):
    """Command line entry for two palette PNGs.

    The optional JSON files have the shape ``{"index": "class"}``.
    ``--update`` accepts ``{"tile": "right", "changes": {"3": "woodland",
    "0": null}}`` and applies the mapping update before reporting.
    """
    import argparse
    import json
    import sys

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("left", help="lower-priority palette PNG")
    parser.add_argument("right", help="higher-priority palette PNG")
    parser.add_argument("--left-mapping", help="JSON index/class table")
    parser.add_argument("--right-mapping", help="JSON index/class table")
    parser.add_argument("--priority", default="right,left")
    parser.add_argument("--arrival", choices=("left", "right"), default="left")
    parser.add_argument("--update", help="JSON mapping update")
    parser.add_argument("--colour", action="store_true",
                        help="write a PNG of the original colours")
    parser.add_argument("--output", help="output PNG (default: stdout)")
    args = parser.parse_args(argv)

    priority = [name for name in args.priority.split(",") if name]
    c = compose_masks(
        args.left, args.right,
        _load_json(args.left_mapping), _load_json(args.right_mapping),
        priority=priority, arrival=args.arrival)

    if args.update:
        with open(args.update, "r", encoding="utf-8") as stream:
            update = json.load(stream)
        c.update_mapping(update["tile"], update.get("changes", {}))

    if args.output or args.colour:
        import png

        out = (png.cli_open(args.output) if args.output
               else png.binary_stdout())
        if args.colour:
            c.write_colour_png(out)
        else:
            c.write_png(out)
        return

    json.dump(_dump(c), sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
