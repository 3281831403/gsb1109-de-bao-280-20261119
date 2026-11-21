"""Tests for the covering diagnostics.

The cases mirror the acceptance narrative:

* two cross-face requests whose original configuration returns more cells
  than the target because of ``min_level`` and ``level_mod``;
* a request that can be covered by fewer low-level cells while the original
  configuration still needs more disjoint ``min_level`` cells than the target;
* a boundary-witness control where three points on the three edges at a cube
  corner need two face roots but three deeper cells;
* interior witnesses that change a verdict once the evidence is sufficient.
"""

import math
import unittest

import s2sphere
from s2sphere import diagnostics


def _rect(lat0, lng0, lat1, lng1):
    return s2sphere.LatLngRect.from_point_pair(
        s2sphere.LatLng.from_degrees(lat0, lng0),
        s2sphere.LatLng.from_degrees(lat1, lng1))


def _covering(region, min_level, max_level, level_mod, max_cells):
    coverer = s2sphere.RegionCoverer()
    coverer.min_level = min_level
    coverer.max_level = max_level
    coverer.level_mod = level_mod
    coverer.max_cells = max_cells
    return coverer.get_covering(region)


# Cross-face rectangle straddling the face 0 / face 1 boundary at lng 45.
CROSS_FACE = _rect(-0.8, 44.2, 0.8, 45.8)

# Small cross-face rectangle that normalizes to a non-congruent level, so
# level_mod alignment grows the output after min_level expansion.
ALIGNMENT_RECT = _rect(0.1, 44.7, 0.2, 44.8)

# Cube corner (1,1,1)/sqrt(3) and three points interior to the three edges
# meeting there.
CORNER_LATLNG = s2sphere.LatLng.from_degrees(
    math.degrees(math.asin(1 / math.sqrt(3))), 45)


def _cube_edge_points(t=0.8):
    return [
        s2sphere.Point(1, 1, t).normalize(),
        s2sphere.Point(1, t, 1).normalize(),
        s2sphere.Point(t, 1, 1).normalize(),
    ]


class CoveringGrowthTest(unittest.TestCase):
    def test_growth_accounting_matches_output(self):
        for region, min_level, max_level, level_mod, max_cells in [
            (CROSS_FACE, 8, 30, 2, 8),
            (ALIGNMENT_RECT, 0, 30, 2, 11),
        ]:
            diagnosis = diagnostics.diagnose_covering(
                region, min_level=min_level, max_level=max_level,
                level_mod=level_mod, max_cells=max_cells,
                alternative_attempts=0)
            growth = diagnosis.growth
            self.assertTrue(growth.output_matches)
            self.assertEqual(
                growth.output, len(_covering(
                    region, min_level, max_level, level_mod, max_cells)))

    def test_normalization_reduces_search_cells(self):
        diagnosis = diagnostics.diagnose_covering(
            CROSS_FACE, min_level=8, level_mod=2, max_cells=8,
            alternative_attempts=0)
        growth = diagnosis.growth
        self.assertGreater(growth.normalization_reduction, 0)
        self.assertEqual(
            growth.search - growth.normalized,
            growth.normalization_reduction)

    def test_min_level_growth_is_separate_from_alignment(self):
        diagnosis = diagnostics.diagnose_covering(
            CROSS_FACE, min_level=8, level_mod=2, max_cells=8,
            alternative_attempts=0)
        growth = diagnosis.growth
        self.assertGreater(growth.min_level_growth, 0)
        self.assertEqual(growth.level_alignment_growth, 0)

    def test_alignment_growth_reported(self):
        # Here normalization merges to levels 9/10/12 with min_level 0 and
        # level_mod 2, so denormalize lifts them again.
        diagnosis = diagnostics.diagnose_covering(
            ALIGNMENT_RECT, min_level=0, level_mod=2, max_cells=11,
            alternative_attempts=0)
        growth = diagnosis.growth
        self.assertEqual(diagnosis.status, 'satisfied')
        self.assertGreater(growth.level_alignment_growth, 0)
        self.assertEqual(
            growth.after_min_level + growth.level_alignment_growth,
            growth.output)

    def test_level_mod_respected_in_every_stage(self):
        diagnosis = diagnostics.diagnose_covering(
            ALIGNMENT_RECT, min_level=1, level_mod=3, max_cells=20,
            alternative_attempts=0)
        for cell_id in diagnosis.output_cells:
            self.assertGreaterEqual(cell_id.level(), 1)
            self.assertEqual((cell_id.level() - 1) % 3, 0)


class OriginalRequestTest(unittest.TestCase):
    """Both original requests return more than the target."""

    def test_first_request_exceeds_target(self):
        cells = _covering(CROSS_FACE, 8, 30, 2, 8)
        self.assertGreater(len(cells), 8)

    def test_second_request_exceeds_target(self):
        corner_region = _corner_region(0.1)
        cells = _covering(corner_region, 6, 30, 2, 2)
        self.assertGreater(len(cells), 2)

    def test_status_satisfied_when_within_target(self):
        diagnosis = diagnostics.diagnose_covering(
            ALIGNMENT_RECT, min_level=0, level_mod=2, max_cells=11,
            alternative_attempts=0)
        self.assertEqual(diagnosis.status, 'satisfied')
        self.assertEqual(diagnosis.excess, 0)


class ForcedExcessTest(unittest.TestCase):
    """Disjoint contained min_level cells prove the excess."""

    def setUp(self):
        self.diagnosis = diagnostics.diagnose_covering(
            CROSS_FACE, min_level=8, level_mod=2, max_cells=8,
            alternative_attempts=0)

    def test_lower_bound_exceeds_target(self):
        self.assertEqual(self.diagnosis.status, 'forced')
        self.assertIsNotNone(self.diagnosis.lower_bound)
        self.assertGreater(self.diagnosis.lower_bound, 8)

    def test_evidence_is_interior_points_of_disjoint_cells(self):
        contained = self.diagnosis.contained
        self.assertGreater(len(contained), 8)
        self.assertTrue(self.diagnosis.lower_bound_complete)
        # Cells are pairwise disjoint and their centres are interior.
        for cell_id in contained:
            cell = s2sphere.Cell(cell_id)
            self.assertTrue(CROSS_FACE.contains(cell.get_center()))
        for i, left in enumerate(contained):
            for right in contained[i + 1:]:
                self.assertFalse(left.intersects(right))
        self.assertEqual(self.diagnosis.lower_bound_basis['level'], 8)
        self.assertTrue(
            self.diagnosis.lower_bound_basis['contained_exhausted'])

    def test_lower_bound_matches_exact_witness_cover(self):
        contained = self.diagnosis.contained
        centres = [s2sphere.Cell(cell_id).get_center()
                   for cell_id in contained]
        minimum = diagnostics.witness_minimum(centres, 8)
        self.assertTrue(minimum.determined)
        self.assertEqual(minimum.min_cells, len(contained))
        self.assertEqual(self.diagnosis.lower_bound, minimum.min_cells)

    def test_search_count_not_used_as_bound(self):
        # The search emitted more terminal cells than the normalized list and
        # far more than the necessary bound; neither may be the bound.
        growth = self.diagnosis.growth
        self.assertEqual(
            self.diagnosis.lower_bound, len(self.diagnosis.contained))
        self.assertNotEqual(self.diagnosis.lower_bound, growth.search)
        self.assertGreater(growth.search, self.diagnosis.lower_bound)
        self.assertTrue(growth.normalization_reduction)

    def test_alternatives_cannot_override_forced_status(self):
        diagnosis = diagnostics.diagnose_covering(
            CROSS_FACE, min_level=8, level_mod=2, max_cells=8,
            alternative_attempts=8)
        self.assertTrue(diagnosis.alternatives)
        self.assertEqual(diagnosis.status, 'forced')
        for attempt in diagnosis.alternatives:
            self.assertIn(attempt.parameter, ('min_level', 'max_cells'))


class FewerLowLevelCellsTest(unittest.TestCase):
    """A lower min_level yields a shorter, feasible list."""

    def test_lower_min_level_is_feasible(self):
        diagnosis = diagnostics.diagnose_covering(
            CROSS_FACE, min_level=8, level_mod=2, max_cells=8)
        lowered = [attempt for attempt in diagnosis.attempts
                   if attempt.parameter == 'min_level']
        self.assertTrue(lowered)
        feasible = [attempt for attempt in lowered if attempt.feasible]
        self.assertTrue(feasible)
        self.assertEqual(feasible[0].to_value, 6)
        self.assertLessEqual(feasible[0].output_size, 8)
        self.assertEqual(feasible[0].level_mod, 2)

    def test_feasible_cover_holds_for_region(self):
        diagnosis = diagnostics.diagnose_covering(
            CROSS_FACE, min_level=8, level_mod=2, max_cells=8)
        feasible = [attempt for attempt in diagnosis.attempts
                    if attempt.parameter == 'min_level' and attempt.feasible]
        cells = feasible[0].cells
        self.assertIsNotNone(cells)
        union = s2sphere.CellUnion(cells)
        for cell_id in cells:
            self.assertGreaterEqual(cell_id.level(), feasible[0].to_value)
        # Sample interior points and require their leaf cells to be covered.
        for lat in (-0.6, -0.2, 0.2, 0.6):
            for lng in (44.4, 44.8, 45.2, 45.6):
                leaf = s2sphere.CellId.from_lat_lng(
                    s2sphere.LatLng.from_degrees(lat, lng))
                self.assertTrue(CROSS_FACE.contains(
                    s2sphere.LatLng.from_degrees(lat, lng)))
                self.assertTrue(union.contains(leaf))

    def test_raising_target_reaches_feasible_cover(self):
        diagnosis = diagnostics.diagnose_covering(
            CROSS_FACE, min_level=8, level_mod=2, max_cells=8)
        raised = [attempt for attempt in diagnosis.attempts
                  if attempt.parameter == 'max_cells']
        self.assertTrue(raised)
        self.assertTrue(any(attempt.feasible for attempt in raised))
        for attempt in raised:
            self.assertEqual(attempt.level_mod, 2)


class BoundaryWitnessTest(unittest.TestCase):
    """Three edge points at a cube corner: root 2, deep 3."""

    def setUp(self):
        self.points = _cube_edge_points(0.8)
        self.witness = diagnostics.boundary_witnesses(
            self.points,
            ['edge z near corner', 'edge y near corner', 'edge x near corner'],
            root_level=0,
            deep_level=4)

    def test_root_level_needs_two_cells(self):
        self.assertEqual(self.witness.root_minimum.min_cells, 2)
        self.assertTrue(self.witness.root_minimum.determined)

    def test_deep_level_needs_three_cells(self):
        self.assertEqual(self.witness.deep_minimum.min_cells, 3)
        self.assertTrue(self.witness.deep_minimum.determined)

    def test_three_points_have_no_common_deep_cell(self):
        self.assertTrue(self.witness.no_common_partition)
        self.assertEqual(self.witness.deep_minimum.common_cells, [])

    def test_each_pair_shares_a_root_cell(self):
        for i in range(3):
            for j in range(i + 1, 3):
                self.assertTrue(
                    self.witness.root_minimum.pairwise_common(i, j))

    def test_no_pair_shares_a_deep_cell(self):
        # The deep witness is strong: every pair is separated, so the
        # three-cell minimum is real, not an artefact of routing ids.
        for i in range(3):
            for j in range(i + 1, 3):
                self.assertEqual(
                    self.witness.deep_minimum.pairwise_common(i, j), [])

    def test_root_exclusion_evidence(self):
        excluded = self.witness.root_minimum.excluded
        self.assertEqual(excluded[1], 2)
        self.assertEqual(self.witness.root_minimum.min_cells, 2)

    def test_deep_exclusion_evidence(self):
        excluded = self.witness.deep_minimum.excluded
        self.assertEqual(excluded[1], 1)
        self.assertEqual(excluded[2], 2)
        self.assertEqual(self.witness.deep_minimum.min_cells, 3)

    def test_two_cells_never_reach_three_points(self):
        # Re-check the exclusion without rerunning the solver: no pair of
        # deep cells covers all three witness points.
        memberships = self.witness.deep_minimum.memberships
        for left_index, left in enumerate(memberships):
            for right in memberships[left_index + 1:]:
                covered = set(cell.id() for cell in left) | \
                    set(cell.id() for cell in right)
                coverage = [any(cell.id() in covered for cell in cells)
                            for cells in memberships]
                self.assertFalse(all(coverage))

    def test_certified_deep_cells_cover_witnesses(self):
        cells = self.witness.deep_minimum.cells
        self.assertEqual(len(cells), 3)
        for point in self.points:
            self.assertTrue(any(
                _closed_contains(cell, point) for cell in cells))

    def test_certified_deep_cells_are_level_cells(self):
        for cell in self.witness.deep_minimum.cells:
            self.assertEqual(cell.level(), 4)

    def test_root_upper_bound_is_only_for_witness_not_region(self):
        # Two root cells hold the three points, but the region around the
        # corner needs more; the witness cover must not be presented as a
        # covering of the region.
        self.assertEqual(len(self.witness.root_minimum.cells), 2)
        self.assertNotEqual(
            len(self.witness.root_minimum.cells),
            len(_covering(_corner_region(2.0), 0, 30, 1, 2)))


def _closed_contains(cell_id, point):
    cell = s2sphere.Cell(cell_id)
    return all(point.dot_prod(cell.get_edge_raw(k)) >= -1e-12
               for k in range(4))


def _corner_region(size_degrees):
    return s2sphere.LatLngRect.from_center_size(
        CORNER_LATLNG,
        s2sphere.LatLng.from_degrees(size_degrees, size_degrees))


class BoundaryMembershipTest(unittest.TestCase):
    def test_corner_belongs_to_three_face_roots(self):
        corner = s2sphere.Point(1, 1, 1)
        members = diagnostics.closed_cell_membership(corner, 0)
        self.assertEqual(len(members), 3)
        self.assertEqual([cell.face() for cell in members], [0, 1, 2])

    def test_interior_point_belongs_to_one_cell(self):
        point = s2sphere.LatLng.from_degrees(10, 10).to_point()
        for level in (0, 4, 8):
            members = diagnostics.closed_cell_membership(point, level)
            self.assertEqual(len(members), 1)

    def test_equivalent_3d_direction_same_memberships(self):
        base = _cube_edge_points(0.8)
        scaled = [s2sphere.Point(2.0, 2.0, 1.6),
                  s2sphere.Point(3.0, 2.4, 3.0),
                  s2sphere.Point(0.8, 1.0, 1.0)]
        expected = diagnostics.witness_minimum(base, 5)
        actual = diagnostics.witness_minimum(scaled, 5)
        self.assertEqual(expected.min_cells, actual.min_cells)
        self.assertEqual(expected.cell_ids(), actual.cell_ids())

    def test_boundary_point_on_shared_edge_has_two_memberships(self):
        # Midpoint of the edge between the (1,1,-) and (1,-,1) corners lies
        # on the face 0 / face 1 boundary.
        point = s2sphere.Point(1, 1, 0.5)
        members = diagnostics.closed_cell_membership(point, 3)
        self.assertEqual(len(members), 2)
        self.assertEqual(sorted(cell.face() for cell in members), [0, 1])


class WitnessLowerBoundTest(unittest.TestCase):
    def test_memberships_not_summed(self):
        points = _cube_edge_points(0.8)
        minimum = diagnostics.witness_minimum(points, 4)
        membership_total = sum(len(cells) for cells in minimum.memberships)
        self.assertEqual(membership_total, 6)
        self.assertEqual(minimum.min_cells, 3)

    def test_interior_points_in_distinct_cells(self):
        region = _corner_region(0.4)
        cells, exhausted, _ = diagnostics.contained_cells(region, 9, 4096)
        self.assertTrue(exhausted)
        self.assertTrue(cells)
        centres = [s2sphere.Cell(cell_id).get_center() for cell_id in cells]
        minimum = diagnostics.witness_minimum(centres, 9)
        self.assertTrue(minimum.determined)
        self.assertEqual(minimum.min_cells, len(cells))

    def test_candidate_count_not_a_bound(self):
        region = _corner_region(0.4)
        diagnosis = diagnostics.diagnose_covering(
            region, min_level=8, level_mod=2, max_cells=2,
            alternative_attempts=0)
        self.assertGreater(diagnosis.output_size, 2)
        self.assertIsNone(diagnosis.lower_bound)
        self.assertIsNotNone(diagnosis.lower_bound_basis)
        self.assertNotEqual(diagnosis.lower_bound, diagnosis.growth.search)

    def test_interior_witnesses_at_multiple_levels(self):
        # Interior-centred cells at deeper levels are genuinely separate; each
        # level yields its own exact minimum, so the bound tracks the level.
        region = _corner_region(0.4)
        minima = {}
        for level in (8, 9, 10):
            cells, exhausted, _ = diagnostics.interior_centred_cells(
                region, level, 4096)
            self.assertTrue(exhausted)
            centres = [s2sphere.Cell(cell_id).get_center()
                       for cell_id in cells]
            minima[level] = diagnostics.witness_minimum(centres, level)
        self.assertEqual(minima[8].min_cells, 3)
        self.assertEqual(minima[9].min_cells, 7)
        self.assertEqual(minima[10].min_cells, 33)
        for minimum in minima.values():
            self.assertTrue(minimum.determined)

    def test_centred_cells_are_not_used_as_contained_evidence(self):
        # Centre-inside cells are reported by their own helper but must not
        # be promoted to fully contained cells by the diagnosis.
        region = _corner_region(0.4)
        contained, _, _ = diagnostics.contained_cells(region, 8, 4096)
        centred, _, _ = diagnostics.interior_centred_cells(region, 8, 4096)
        self.assertEqual(contained, [])
        self.assertEqual(len(centred), 3)


class InconclusiveLargeLevelTest(unittest.TestCase):
    """When evidence is insufficient the diagnosis must stay undetermined."""

    def test_tiny_corner_caps_remain_undetermined_or_parameter_limited(self):
        region = _corner_region(0.05)
        diagnosis = diagnostics.diagnose_covering(
            region, min_level=6, level_mod=2, max_cells=2,
            alternative_attempts=0)
        self.assertGreater(diagnosis.output_size, 2)
        self.assertFalse(diagnosis.proven_excess)
        self.assertEqual(diagnosis.status, 'undetermined')
        self.assertIsNone(diagnosis.lower_bound)

    def test_conservative_outer_cells_reported_but_not_counted(self):
        region = _corner_region(0.05)
        diagnosis = diagnostics.diagnose_covering(
            region, min_level=6, level_mod=2, max_cells=2,
            alternative_attempts=0)
        self.assertTrue(diagnosis.conservative)
        self.assertEqual(diagnosis.contained, ())
        self.assertIsNone(diagnosis.lower_bound)

    def test_probe_limit_marks_incomplete(self):
        region = CROSS_FACE
        diagnosis = diagnostics.diagnose_covering(
            region, min_level=8, level_mod=2, max_cells=8,
            probe_limit=4, alternative_attempts=0)
        self.assertFalse(diagnosis.lower_bound_complete)
        self.assertFalse(
            diagnosis.lower_bound_basis['contained_exhausted'])
        self.assertEqual(diagnosis.status, 'undetermined')


class InteriorWitnessChangesVerdictTest(unittest.TestCase):
    """Adding genuinely separated interior points flips the verdict."""

    def setUp(self):
        self.region = _corner_region(0.4)

    def _interior_points(self):
        cells, exhausted, _ = diagnostics.contained_cells(
            self.region, 8, 4096)
        self.assertEqual(len(cells), 0)
        anchor = s2sphere.RegionCoverer.flood_fill(
            self.region,
            s2sphere.CellId.from_point(
                self.region.get_center().to_point()).parent(8))
        points = []
        for cell_id in anchor:
            cell = s2sphere.Cell(cell_id)
            if self.region.contains(cell.get_center()):
                points.append(cell.get_center())
        return points

    def test_before_interior_points_is_undetermined(self):
        diagnosis = diagnostics.diagnose_covering(
            self.region, min_level=8, level_mod=2, max_cells=1,
            alternative_attempts=0)
        self.assertEqual(diagnosis.status, 'undetermined')
        self.assertIsNone(diagnosis.lower_bound)

    def test_after_interior_points_is_forced(self):
        points = self._interior_points()
        self.assertEqual(len(points), 3)
        diagnosis = diagnostics.diagnose_covering(
            self.region, min_level=8, level_mod=2, max_cells=1,
            witness_points=points, alternative_attempts=0)
        self.assertEqual(diagnosis.status, 'forced')
        self.assertEqual(diagnosis.lower_bound, 3)
        self.assertTrue(diagnosis.lower_bound_complete)

    def test_interior_points_are_pairwise_separated(self):
        points = self._interior_points()
        minimum = diagnostics.witness_minimum(points, 8)
        self.assertEqual(minimum.min_cells, 3)
        self.assertEqual(len(minimum.memberships), 3)
        for cells in minimum.memberships:
            self.assertEqual(len(cells), 1)
        self.assertEqual(minimum.common_cells, [])


class LevelModFixedTest(unittest.TestCase):
    def test_attempts_never_change_level_mod(self):
        diagnosis = diagnostics.diagnose_covering(
            CROSS_FACE, min_level=8, level_mod=2, max_cells=8)
        for attempt in diagnosis.attempts:
            self.assertEqual(attempt.level_mod, 2)
        self.assertEqual(diagnosis.level_mod, 2)

    def test_only_one_parameter_changes(self):
        diagnosis = diagnostics.diagnose_covering(
            CROSS_FACE, min_level=8, level_mod=2, max_cells=8)
        for attempt in diagnosis.attempts:
            if attempt.parameter == 'min_level':
                self.assertEqual(attempt.from_value, 8)
                self.assertEqual(attempt.max_cells, 8)
            else:
                self.assertEqual(attempt.parameter, 'max_cells')
                self.assertEqual(attempt.from_value, 8)


class ExistingApiTest(unittest.TestCase):
    def test_get_covering_unchanged(self):
        coverer = s2sphere.RegionCoverer()
        p1 = s2sphere.LatLng.from_degrees(33, -122)
        p2 = s2sphere.LatLng.from_degrees(33.1, -122.1)
        cell_ids = coverer.get_covering(
            s2sphere.LatLngRect.from_point_pair(p1, p2))
        ids = sorted([cell.id() for cell in cell_ids])
        target = [9291041754864156672,
                  9291043953887412224,
                  9291044503643226112,
                  9291045878032760832,
                  9291047252422295552,
                  9291047802178109440,
                  9291051650468806656,
                  9291052200224620544]
        self.assertEqual(ids, target)

    def test_diagnosis_reproduces_get_covering(self):
        for level_mod in (1, 2, 3):
            diagnosis = diagnostics.diagnose_covering(
                CROSS_FACE, min_level=8, level_mod=level_mod, max_cells=8,
                alternative_attempts=0)
            expected = _covering(CROSS_FACE, 8, 30, level_mod, 8)
            self.assertEqual([cell.id() for cell in diagnosis.output_cells],
                             [cell.id() for cell in expected])


if __name__ == '__main__':
    unittest.main()
