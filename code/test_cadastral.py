import io
import os
import tempfile
import unittest

import png

from cadastral import (
    Composite,
    PaletteMask,
    Tile,
    UNDEFINED,
    UNKNOWN,
    TRANSPARENT,
    compose_masks,
)


def png_bytes(rows, palette):
    out = io.BytesIO()
    width, height = len(rows[0]), len(rows)
    png.Writer(width, height, palette=palette, bitdepth=8).write(out, rows)
    return out.getvalue()


def palette():
    """Five entries with two deliberately duplicated RGB colours.

    Index 0 and 1 share a red; index 1 is its transparent twin.
    Index 2 and 3 share a green; index 2 is mapped on the right tile
    while index 3 is not, so the same colour has two different meanings.
    """
    return [
        (200, 40, 40, 255),    # 0 red, opaque
        (200, 40, 40, 0),      # 1 red, transparent
        (40, 200, 40, 255),    # 2 green, opaque
        (40, 200, 40, 255),    # 3 green, opaque, same colour as 2
        (40, 40, 200, 255),    # 4 blue, opaque
    ]


LEFT_ROWS = [
    [0, 1, 2, 4, 0],
    [1, 0, 2, 1, 4],
    [2, 4, 0, 1, 2],
]

RIGHT_ROWS = [
    [3, 3, 0, 1, 3],
    [1, 3, 0, 2, 0],
    [2, 0, 1, 3, 4],
]

LEFT_MAPPING = {0: "residential", 2: "farm"}
RIGHT_MAPPING = {0: "water", 2: "orchard"}


def make_tiles(left_png, right_png):
    left = Tile.from_png(
        "left", left_png, LEFT_MAPPING, origin=(0, 0))
    right = Tile.from_png(
        "right", right_png, RIGHT_MAPPING, origin=(0, 0))
    return left, right


def make_composite(left_png, right_png, arrival="left"):
    left, right = make_tiles(left_png, right_png)
    return Composite(
        [left, right], priority=["right", "left"], arrival=arrival)


class CadastralTest(unittest.TestCase):
    def setUp(self):
        self.palette = palette()
        self.left_png = png_bytes(LEFT_ROWS, self.palette)
        self.right_png = png_bytes(RIGHT_ROWS, self.palette)

    def test_priority_transparency_and_unknown(self):
        c = make_composite(self.left_png, self.right_png)

        # Right unknown (green 3) over left known (residential 0):
        # use the lower class and retain the upper unknown evidence.
        cell = c.cell(0, 0)
        self.assertEqual(cell["class_"], "residential")
        self.assertEqual(cell["source"]["tile"], "left")
        self.assertEqual(cell["source"]["index"], 0)
        self.assertEqual(cell["covered"]["tile"], "right")
        self.assertEqual(cell["covered"]["index"], 3)
        self.assertEqual(cell["covered"]["status"], UNKNOWN)
        self.assertEqual(cell["covered"]["colour"], (40, 200, 40, 255))

        # Left transparent (red 1) below right unknown (green 3):
        # nothing is known, but the unknown is distinct from transparent.
        cell = c.cell(1, 0)
        self.assertEqual(cell["status"], UNKNOWN)
        self.assertIsNone(cell["class_"])
        self.assertEqual(
            [item["status"] for item in cell["candidates"]],
            [TRANSPARENT, UNKNOWN],
        )

        # Same green on right index 2, already mapped to another class.
        cell = c.cell(2, 0)
        self.assertEqual(cell["class_"], "water")
        self.assertEqual(cell["source"]["tile"], "right")
        self.assertEqual(cell["source"]["index"], 0)
        self.assertEqual(cell["source"]["colour"], (200, 40, 40, 255))

        # A transparent upper entry does not hide a known lower class.
        cell = c.cell(2, 2)
        self.assertEqual(cell["class_"], "residential")
        self.assertEqual(cell["source"]["tile"], "left")
        self.assertEqual(cell["covered"]["tile"], "right")
        self.assertEqual(cell["covered"]["status"], TRANSPARENT)

        # Pure transparency: both tiles contribute transparent entries.
        self.assertEqual(c.status_at(0, 1), TRANSPARENT)
        self.assertIsNone(c.class_at(0, 1))

        # Left unknown alone below a transparent upper entry stays unknown.
        self.assertEqual(c.status_at(3, 0), UNKNOWN)

    def test_same_colour_different_tile_meaning(self):
        left, right = make_tiles(self.left_png, self.right_png)
        self.assertEqual(left.classify(2), ("known", "farm", (40, 200, 40, 255)))
        self.assertEqual(
            right.classify(2), ("known", "orchard", (40, 200, 40, 255)))
        self.assertEqual(
            right.classify(3), ("unknown", None, (40, 200, 40, 255)))
        self.assertEqual(left.classify(0)[1], "residential")
        self.assertEqual(left.classify(1)[0], TRANSPARENT)
        self.assertEqual(left.colour(0)[:3], left.colour(1)[:3])
        # Right index 2 already means orchard even though it has exactly
        # the colour that still means farm on the left tile.
        self.assertEqual(left.colour(2), right.colour(2))
        self.assertNotEqual(left.class_at(2), right.class_at(2))

    def test_transparent_is_not_undefined(self):
        left = Tile.from_png("left", self.left_png, LEFT_MAPPING)
        c = Composite([left], size=(5, 4))
        self.assertEqual(c.status_at(0, 0), "known")
        self.assertEqual(c.status_at(0, 3), UNDEFINED)
        self.assertNotEqual(c.status_at(0, 3), TRANSPARENT)
        self.assertEqual(c.counts()[UNDEFINED], 5)
        self.assertIsNone(c.cell(0, 3)["source"])
        self.assertEqual(c.cell(0, 3)["candidates"], [])

        clear = png_bytes([[1]], self.palette)
        transparent = Tile.from_png("clear", clear, {1: "ignored"})
        self.assertEqual(transparent.classify(1)[0], TRANSPARENT)
        self.assertEqual(
            Composite([transparent]).status_at(0, 0), TRANSPARENT)

    def test_arrival_orders_agree(self):
        left_first = make_composite(
            self.left_png, self.right_png, arrival="left")
        right_first = make_composite(
            self.left_png, self.right_png, arrival="right")
        self.assertEqual(left_first.classes(), right_first.classes())
        self.assertEqual(left_first.statuses(), right_first.statuses())
        self.assertEqual(left_first.sources(), right_first.sources())
        self.assertEqual(left_first.covered(), right_first.covered())
        for y in range(left_first.height):
            for x in range(left_first.width):
                a = left_first.cell(x, y).to_dict()
                b = right_first.cell(x, y).to_dict()
                self.assertEqual(a, b)

    def test_update_after_source_png_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            left_path = os.path.join(tmp, "left.png")
            right_path = os.path.join(tmp, "right.png")
            with open(left_path, "wb") as f:
                f.write(self.left_png)
            with open(right_path, "wb") as f:
                f.write(self.right_png)
            left, right = make_tiles(left_path, right_path)
            # Masks are read eagerly; the tiles no longer need the PNG.
            os.unlink(left_path)
            os.unlink(right_path)
            self.assertFalse(os.path.exists(left_path))
            c = Composite(
                [left, right], priority=["right", "left"], arrival="left")

        before = {
            (x, y): c.cell(x, y).to_dict()
            for x in range(5) for y in range(3)
        }
        unaffected = {
            (2, 0): c.cell(2, 0),
            (2, 1): c.cell(2, 1),
            (4, 2): c.cell(4, 2),
        }

        # Commit only the right tile: another index that is the same
        # colour as 2 becomes known, while the existing mapping of 0 is
        # revoked in a second, separate commit.
        recomputed = c.update_mapping(right, {3: "woodland"})
        self.assertEqual(c.revision, 1)
        self.assertEqual(
            set(recomputed),
            {(0, 0), (1, 0), (4, 0), (1, 1), (3, 2)},
        )
        self.assertEqual(set(recomputed), set(c.last_recomputed))
        self.assertEqual(c.class_at(0, 0), "woodland")
        self.assertEqual(c.cell(0, 0)["source"]["tile"], "right")
        self.assertEqual(c.cell(0, 0)["source"]["index"], 3)
        self.assertEqual(c.cell(0, 0)["previous"]["class_"], "residential")
        self.assertEqual(c.cell(0, 0)["previous"]["source"]["tile"], "left")
        self.assertEqual(c.cell(0, 0)["previous"]["source"]["index"], 0)

        # Unaffected cells keep the same result and the same object.
        for position, cell in unaffected.items():
            self.assertIs(c.cell(*position), cell)
            self.assertEqual(c.cell(*position).to_dict(), before[position])

        recomputed = c.update_mapping(right, {0: None})
        self.assertEqual(c.revision, 2)
        self.assertEqual(
            set(recomputed), {(2, 0), (2, 1), (4, 1), (1, 2)})
        # At one position we can now read current, previous and the
        # covering candidate, each with its original tile and index.
        cell = c.cell(2, 0)
        self.assertEqual(cell["class_"], "farm")
        self.assertEqual(cell["source"]["tile"], "left")
        self.assertEqual(cell["source"]["index"], 2)
        self.assertEqual(cell["previous"]["class_"], "water")
        self.assertEqual(cell["previous"]["source"]["tile"], "right")
        self.assertEqual(cell["previous"]["source"]["index"], 0)
        self.assertEqual(cell["covered"]["tile"], "right")
        self.assertEqual(cell["covered"]["index"], 0)
        self.assertEqual(cell["covered"]["status"], UNKNOWN)
        self.assertEqual(cell["occluded"][0]["index"], 0)
        self.assertEqual(len(cell["history"]), 1)
        self.assertEqual(cell["history"][0]["class_"], "water")

        # The lower known class supplies the original palette colour.
        self.assertEqual(cell["source"]["colour"], (40, 200, 40, 255))
        self.assertEqual(c.colours()[0][2], (40, 200, 40, 255))

        # Where the revoked upper class had no lower known class, the
        # result is unknown rather than a stale class or transparency.
        self.assertEqual(c.status_at(4, 1), UNKNOWN)
        self.assertEqual(c.cell(4, 1)["previous"]["class_"], "water")

    def test_update_only_recomputes_referenced_indices(self):
        left, right = make_tiles(self.left_png, self.right_png)
        c = Composite([left, right], priority=["right", "left"])
        cells = {
            (x, y): c.cell(x, y)
            for x in range(5) for y in range(3)
        }
        recomputed = c.update_mapping(right, {3: "woodland"})
        self.assertEqual(
            set(recomputed),
            {(0, 0), (1, 0), (4, 0), (1, 1), (3, 2)},
        )
        for position, cell in cells.items():
            if position not in recomputed:
                self.assertIs(c.cell(*position), cell)
        self.assertEqual(c.class_at(0, 0), "woodland")

        before = {
            (x, y): c.cell(x, y).to_dict()
            for x in range(5) for y in range(3)
        }
        self.assertEqual(c.revoke(right, 9), [])
        self.assertEqual(
            before, {
                (x, y): c.cell(x, y).to_dict()
                for x in range(5) for y in range(3)
            })
        self.assertEqual(c.revision, 1)

    def test_two_orders_update_identically(self):
        left_a, right_a = make_tiles(self.left_png, self.right_png)
        left_b, right_b = make_tiles(self.left_png, self.right_png)
        a = Composite(
            [left_a, right_a], priority=["right", "left"], arrival="left")
        b = Composite(
            [left_b, right_b], priority=["right", "left"], arrival="right")
        self.assertEqual(a.update_mapping(right_a, {3: "woodland"}),
                         b.update_mapping(right_b, {3: "woodland"}))
        self.assertEqual(a.update_mapping(right_a, {0: None}),
                         b.update_mapping(right_b, {0: None}))
        self.assertEqual(a.classes(), b.classes())
        self.assertEqual(a.statuses(), b.statuses())
        self.assertEqual(a.sources(), b.sources())
        self.assertEqual(a.covered(), b.covered())
        for y in range(a.height):
            for x in range(a.width):
                self.assertEqual(
                    a.cell(x, y).to_dict(), b.cell(x, y).to_dict())

    def test_offset_coverage(self):
        left = Tile.from_png("left", self.left_png, LEFT_MAPPING)
        right = Tile.from_png(
            "right", self.right_png, RIGHT_MAPPING, origin=(2, 1))
        c = Composite([left, right], priority=["right", "left"])
        self.assertEqual((c.width, c.height), (7, 4))
        self.assertEqual(c.cell(0, 0)["source"]["tile"], "left")
        self.assertEqual(c.cell(0, 2)["source"]["tile"], "left")
        # Only the right tile covers the far corner, and its index 4 is
        # unknown there.
        self.assertEqual(c.cell(6, 3)["status"], UNKNOWN)
        self.assertEqual(c.cell(6, 3)["source"], None)
        # Composite canvas beyond every tile is undefined.
        larger = Composite(
            [left, right], priority=["right", "left"], size=(8, 5))
        self.assertEqual(larger.status_at(7, 4), UNDEFINED)

    def test_compose_masks_helper(self):
        c = compose_masks(
            self.left_png, self.right_png,
            LEFT_MAPPING, RIGHT_MAPPING, arrival="right")
        self.assertEqual(c.class_at(2, 0), "water")
        self.assertEqual(c.cell(2, 0)["source"]["tile"], "right")

    def test_write_png_roundtrip(self):
        c = make_composite(self.left_png, self.right_png)
        out = io.BytesIO()
        c.write_png(out)
        reader = png.Reader(bytes=out.getvalue())
        width, height, rows, info = reader.read()
        self.assertEqual((width, height), (5, 3))
        self.assertIn("palette", info)
        alphas = [colour[3] for colour in info["palette"]]
        self.assertIn(0, alphas)
        self.assertIn(255, alphas)

        out = io.BytesIO()
        c.write_colour_png(out)
        reader = png.Reader(bytes=out.getvalue())
        width, height, rows, info = reader.read()
        self.assertEqual((width, height), (5, 3))
        self.assertIn(0, [colour[3] for colour in info["palette"]])

    def test_manual_definition_then_revoked(self):
        left, right = make_tiles(self.left_png, self.right_png)
        c = Composite([left, right], priority=["right", "left"])
        untouched = c.cell(0, 0)

        c.update_mapping(right, {4: "road"})
        cell = c.cell(4, 2)
        self.assertEqual(cell["class_"], "road")
        self.assertEqual(cell["source"]["tile"], "right")
        self.assertEqual(cell["source"]["index"], 4)
        self.assertEqual(cell["previous"]["class_"], "farm")
        self.assertEqual(cell["previous"]["covered"]["index"], 4)

        c.revoke(right, 4)
        cell = c.cell(4, 2)
        self.assertEqual(cell["class_"], "farm")
        self.assertEqual(cell["source"]["tile"], "left")
        self.assertEqual(cell["source"]["index"], 2)
        self.assertEqual(cell["previous"]["class_"], "road")
        self.assertEqual(cell["previous"]["source"]["tile"], "right")
        self.assertEqual(cell["covered"]["index"], 4)
        self.assertEqual(cell["covered"]["status"], UNKNOWN)
        self.assertEqual(len(cell["history"]), 2)
        self.assertIs(c.cell(0, 0), untouched)

    def test_set_mapping_replace_and_partial_palette(self):
        left, right = make_tiles(self.left_png, self.right_png)
        c = Composite([left, right], priority=["right", "left"])
        rebuilt = c.set_mapping(right, {4: "road"}, replace=True)
        self.assertEqual(right.mapping, {4: "road"})
        self.assertIn((4, 2), rebuilt)
        self.assertEqual(c.class_at(2, 0), "farm")
        self.assertEqual(c.cell(2, 0)["covered"]["index"], 0)
        self.assertEqual(c.cell(2, 0)["covered"]["status"], UNKNOWN)

        out = io.BytesIO()
        c.write_png(out, palette={"farm": (1, 2, 3)})
        reader = png.Reader(bytes=out.getvalue())
        width, height, rows, info = reader.read()
        self.assertEqual((width, height), (5, 3))
        self.assertGreaterEqual(len(info["palette"]), 3)

    def test_negative_and_bad_input(self):
        grey = io.BytesIO()
        png.Writer(1, 1, greyscale=True).write(grey, [[0]])
        with self.assertRaises(ValueError):
            PaletteMask(grey.getvalue())
        with self.assertRaises(ValueError):
            Composite([], size=(1, 1))
        left = Tile.from_png("left", self.left_png, LEFT_MAPPING)
        right = Tile.from_png("right", self.right_png, RIGHT_MAPPING)
        with self.assertRaises(ValueError):
            Composite([left, right], arrival="middle")
        with self.assertRaises(KeyError):
            Composite([left, right]).tile("nope")
        with self.assertRaises(IndexError):
            Composite([left, right]).cell(-1, 0)


if __name__ == "__main__":
    unittest.main()
