from __future__ import print_function, unicode_literals, division

import unittest

import s2sphere
from s2sphere import (
    CellId,
    CellUnion,
    PartitionPlan,
    PartitionPlanner,
    plan_partition,
)


LEVELS = (8, 10, 13)


def _coverage(plan):
    return CellUnion(list(plan.keys))


def _ids(cells):
    return [cell.id() for cell in cells]


class TestPartitionPlan(unittest.TestCase):

    def setUp(self):
        self.a10 = CellId.begin(10)
        self.b8 = CellId.begin(8).advance(2)
        self.c8 = CellId.begin(8).advance(1000)
        self.a_keys = list(self.a10.children(13))
        self.b_keys = list(self.b8.children(10))
        self.c_keys = list(self.c8.children(10))

    def witness_existing(self, shared=True):
        existing = {}
        for index, key in enumerate(self.a_keys):
            existing[key] = [index % 7]
        for index, key in enumerate(self.b_keys):
            existing[key] = [10 + index % 4]
        for index, key in enumerate(self.c_keys):
            if shared:
                existing[key] = [12 + index % 4]
            else:
                existing[key] = [20 + index % 4]
        return existing

    def test_witness_prefers_shared_row_merge(self):
        plan = plan_partition(
            [self.a10, self.b8, self.c8], self.witness_existing(),
            max_cells=66)

        self.assertEqual(plan.status, s2sphere.STATUS_OK)
        self.assertEqual(len(plan.keys), 66)
        self.assertEqual(plan.moved_rows, tuple(range(10, 16)))
        levels = _count_by_level(plan.keys)
        self.assertEqual(levels[13], 64)
        self.assertEqual(levels[8], 2)
        self.assertEqual(levels[10], 0)

    def test_control_without_shared_rows_changes_choice(self):
        plan = plan_partition(
            [self.a10, self.b8, self.c8],
            self.witness_existing(shared=False), max_cells=66)

        self.assertEqual(plan.status, s2sphere.STATUS_OK)
        self.assertLessEqual(len(plan.keys), 66)
        self.assertEqual(plan.moved_rows, tuple(range(7)))
        levels = _count_by_level(plan.keys)
        self.assertEqual(levels[13], 0)

    def test_parent_child_duplicate_and_order_invariance(self):
        existing = dict((key, [index % 3])
                        for index, key in enumerate(self.a_keys))
        raw = [self.a10, self.b8] + list(reversed(self.b_keys))
        raw += [self.a_keys[0], self.a_keys[0].parent(11)]
        raw += list(self.a_keys)
        raw += [self.b8.child(0), self.b8.child(0).child(0)]

        canonical = plan_partition([self.a10, self.b8], existing)
        mixed = plan_partition(list(reversed(raw)), existing)

        self.assertEqual(mixed.status, s2sphere.STATUS_OK)
        self.assertEqual(_ids(mixed.keys), _ids(canonical.keys))
        self.assertEqual(mixed.moved_rows, canonical.moved_rows)

    def test_output_is_exact_and_non_overlapping(self):
        raw = [self.a10, self.b8, self.c8]
        plan = plan_partition(raw, {}, max_cells=1000)

        self.assertEqual(plan.status, s2sphere.STATUS_OK)
        for key in plan.keys:
            self.assertIn(key.level(), LEVELS)
        self.assertEqual(CellUnion(raw), CellUnion(plan.keys))
        ranges = sorted((key.range_min().id(), key.range_max().id())
                        for key in plan.keys)
        for left, right in zip(ranges, ranges[1:]):
            self.assertLess(left[1], right[0])

    def test_kept_key_never_moves_its_rows(self):
        existing = dict(
            (key, [index]) for index, key in enumerate(self.b_keys))
        plan = plan_partition([self.b8], existing, max_cells=16)

        self.assertEqual(plan.moved_rows, ())
        self.assertEqual(set(_ids(plan.kept_keys)), set(_ids(self.b_keys)))
        self.assertEqual(plan.retired_keys, ())

    def test_moved_row_attributed_to_all_new_keys(self):
        existing = dict((key, [0]) for key in self.b_keys)
        plan = plan_partition([self.b8], existing, max_cells=1)

        self.assertEqual(plan.moved_rows, (0,))
        self.assertEqual(len(plan.retired_keys), 16)
        self.assertEqual(_ids(plan.keys), [self.b8.id()])
        for key in plan.retired_keys:
            self.assertEqual(_ids(plan.attributed_keys[key]), [self.b8.id()])
        self.assertEqual(_ids(plan.row_targets[0]), [self.b8.id()])

    def test_gap_is_located_under_deep_ancestor(self):
        ancestor = CellId.begin(13)
        children = list(ancestor.children(14))
        coverage = children[:-1]
        coverage += list(children[-1].children(14))[:-1]
        coverage += list(children[-1].child(3).children(15))[:3]

        plan = plan_partition(coverage, {}, max_cells=10 ** 6)

        self.assertEqual(plan.status, s2sphere.STATUS_GAP)
        self.assertEqual(plan.keys, ())
        self.assertEqual(plan.minimum_keys, None)
        self.assertEqual(len(plan.gaps), 1)
        detail = list(plan.gaps.values())[0]
        self.assertEqual(detail['ancestor'], ancestor)
        self.assertTrue(detail['deep_cells'])
        for deep in detail['deep_cells']:
            self.assertTrue(ancestor.contains(deep))
        missing = plan.missing
        self.assertTrue(missing)
        for cell_id in missing:
            self.assertTrue(ancestor.contains(cell_id))
            self.assertFalse(CellUnion(coverage).contains(cell_id))

    def test_budget_below_minimum_reports_minimum(self):
        root = CellId.begin(9)
        plan = plan_partition([root], {}, max_cells=3)

        self.assertEqual(plan.status, s2sphere.STATUS_BUDGET)
        self.assertEqual(plan.keys, ())
        self.assertEqual(plan.minimum_keys, 4)

        exact = plan_partition([root], {}, max_cells=4)
        self.assertEqual(exact.status, s2sphere.STATUS_OK)
        self.assertEqual(len(exact.keys), 4)
        self.assertTrue(all(cell.level() == 10 for cell in exact.keys))

    def test_budget_reports_minimum_for_deep_allowed_gap(self):
        root = CellId.begin(11)
        plan = plan_partition([root], {}, max_cells=15)

        self.assertEqual(plan.status, s2sphere.STATUS_BUDGET)
        self.assertEqual(plan.minimum_keys, 16)

    def test_gap_wins_over_budget(self):
        ancestor = CellId.begin(13)
        deep = ancestor.child(0).child(0).child(0)
        plan = plan_partition([deep], {}, max_cells=0)

        self.assertEqual(plan.status, s2sphere.STATUS_GAP)

    def test_complete_allowed_cell_is_kept_whole(self):
        plan = plan_partition([self.b8], {}, max_cells=16)

        self.assertEqual(plan.status, s2sphere.STATUS_OK)
        self.assertEqual(_ids(plan.keys), [self.b8.id()])

    def test_coarse_complete_cell_not_materialized_to_deepest(self):
        root = CellId.begin(6)
        plan = plan_partition([root], {}, max_cells=16)

        self.assertEqual(plan.status, s2sphere.STATUS_OK)
        self.assertEqual(len(plan.keys), 16)
        self.assertTrue(all(cell.level() == 8 for cell in plan.keys))

    def test_very_coarse_cross_face_cells_materialize_only_output(self):
        faces = [CellId.from_face_pos_level(face, 0, 0)
                 for face in range(2)]
        plan = plan_partition(faces, {}, max_cells=10 ** 6)

        self.assertEqual(plan.status, s2sphere.STATUS_OK)
        cells = CellUnion(plan.keys)
        for face in faces:
            self.assertTrue(cells.contains(face))
        self.assertEqual(len(plan.keys), 2 * 4 ** 8)
        self.assertTrue(all(cell.level() == 8 for cell in plan.keys))

    def test_reusable_planner_and_aliases(self):
        planner = PartitionPlanner(max_cells=16)
        plan = planner.plan([CellId.begin(9)], {})
        self.assertEqual(len(plan.keys), 4)
        self.assertEqual(s2sphere.plan_scan_partition([self.b8], {}).status,
                         s2sphere.STATUS_OK)
        self.assertIsInstance(plan, PartitionPlan)
        self.assertTrue(plan.feasible)

    def test_levels_are_configurable(self):
        root = CellId.begin(9)
        plan = plan_partition([root], {}, allowed_levels=(9,), max_cells=1)
        self.assertEqual(_ids(plan.keys), [root.id()])

        level_10 = plan_partition([root], {}, allowed_levels=(10,),
                                  max_cells=4)
        self.assertEqual(len(level_10.keys), 4)
        self.assertTrue(all(cell.level() == 10 for cell in level_10.keys))

    def test_input_accepts_plain_integers(self):
        root = CellId.begin(9)
        plan = plan_partition([root.id()], {}, max_cells=4)
        self.assertEqual(len(plan.keys), 4)
        self.assertEqual(plan.keys[0].level(), 10)
        self.assertIsInstance(plan.keys[0], CellId)


def _count_by_level(keys):
    counts = dict((level, 0) for level in LEVELS)
    for key in keys:
        counts[key.level()] = counts.get(key.level(), 0) + 1
    return counts


if __name__ == '__main__':
    unittest.main()
