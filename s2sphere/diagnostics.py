"""Diagnostics for :class:`s2sphere.RegionCoverer` result lists.

``RegionCoverer.get_covering`` is a heuristic: it can return more cells than
``max_cells`` because ``min_level`` forces a finer resolution, because
``level_mod`` aligns every cell to a congruent level, or because the search
stopped at a worse answer than one that was reachable.  The existing list API
is unchanged; this module adds a *separate* response for the same query so a
caller can tell those cases apart.

Output growth
-------------

For one query the diagnostic reports four stage sizes:

``search``
    Terminal cells emitted by the priority queue, before de-duplication.

``normalized``
    The search cells after :class:`s2sphere.CellUnion` normalization (drop
    covered cells, merge complete sibling sets).

``after_min_level``
    Normalized cells expanded to ``min_level``, weighted by the number of
    level-``min_level`` descendants.

``output``
    What ``get_covering`` returns: the normalized cells expanded by
    ``CellUnion.denormalize(min_level, level_mod)``.  ``output`` equals
    ``after_min_level`` plus ``level_alignment_growth``.

The deltas separate

* ``normalization_reduction`` -- the search emitted more terminal cells than
  its normalized form (a reduction, never a reason for a longer output),
* ``min_level_growth`` -- forced expansion to ``min_level``,
* ``level_alignment_growth`` -- forced step to a level congruent to
  ``min_level`` modulo ``level_mod``.

Necessity evidence
------------------

A proof that more than ``max_cells`` cells are required may only use

* pairwise disjoint cells at ``min_level`` that are fully contained in the
  region, each with a known interior point, and
* explicit witness points whose exact minimum closed-cell cover at
  ``min_level`` is computed.

The following are explicitly *not* necessity counts:

* the number of search or candidate cells,
* the sum of the closed memberships of a point on a face boundary (such a
  point belongs to every closed cell that contains it),
* cells that merely ``may_intersect`` the region (conservative outer
  intersecting cells).

A witness minimum is a lower bound for the region, never an upper bound.  A
cover of the witnesses (the ``cells`` of :class:`WitnessMinimum`) is an upper
bound for the *witness set* only; when the witnesses can be held by fewer
cells than the region needs, that cover must not be reported as a covering of
the region.

All probes are bounded.  A large-level diagnosis that cannot settle the
question stays ``undetermined``; no diagnosis enumerates every leaf or every
``min_level`` cell.
"""

from __future__ import print_function, unicode_literals, division

import collections
import heapq
import itertools

from future.builtins import int, range

from . import sphere


__all__ = [
    'CoveringDiagnosis',
    'CoveringGrowth',
    'ParameterAttempt',
    'WitnessMinimum',
    'BoundaryWitness',
    'diagnose_covering',
    'witness_minimum',
    'boundary_witnesses',
    'closed_cell_membership',
    'contained_cells',
    'interior_centred_cells',
    'outer_intersecting_cells',
]


#: Bound on the local flood-fill probe used to look for fully contained
#: ``min_level`` cells.  A diagnosis never walks every cell of a level.
DEFAULT_PROBE_LIMIT = 4096

#: Work budget for the exact set cover over witness memberships.
DEFAULT_COVER_LIMIT = 200000


class _WorkLimit(Exception):
    """Raised internally when an exact set cover exceeds its budget."""


class CoveringGrowth(object):
    """Stage-by-stage sizes of one covering query.

    ``output_matches`` records whether the accounted pipeline reproduces the
    final list length; when it does not, the stage deltas are only
    approximate.
    """

    def __init__(self, search, normalized, after_min_level, output,
                 normalization_reduction=0, min_level_growth=0,
                 level_alignment_growth=0):
        self.search = search
        self.normalized = normalized
        self.after_min_level = after_min_level
        self.output = output
        self.normalization_reduction = normalization_reduction
        self.min_level_growth = min_level_growth
        self.level_alignment_growth = level_alignment_growth

    @property
    def output_matches(self):
        return self.after_min_level + self.level_alignment_growth == \
            self.output

    def __repr__(self):
        return (
            'CoveringGrowth(search={0.search}, normalized={0.normalized}, '
            'after_min_level={0.after_min_level}, output={0.output}, '
            'normalization_reduction={0.normalization_reduction}, '
            'min_level_growth={0.min_level_growth}, '
            'level_alignment_growth={0.level_alignment_growth})'
            .format(self)
        )


class ParameterAttempt(object):
    """One recomputation with exactly one configuration field changed.

    ``parameter`` is ``'min_level'`` or ``'max_cells'``.  ``level_mod`` is
    held fixed in every attempt.  ``cells`` is retained only when the attempt
    met its target so a caller can inspect a concrete cover; an infeasible
    attempt records just its output size.
    """

    def __init__(self, parameter, from_value, to_value, output_size,
                 max_cells, level_mod, cells=None):
        self.parameter = parameter
        self.from_value = from_value
        self.to_value = to_value
        self.output_size = output_size
        self.max_cells = max_cells
        self.level_mod = level_mod
        self.cells = tuple(cells) if cells is not None else None

    @property
    def feasible(self):
        return self.output_size <= self.max_cells

    def __repr__(self):
        return (
            'ParameterAttempt({0.parameter}: {0.from_value}->{0.to_value}, '
            'output={0.output_size}, max_cells={0.max_cells}, '
            'feasible={1})'.format(self, self.feasible)
        )


class WitnessMinimum(object):
    """Exact minimum closed-cell cover of a set of witness points.

    ``memberships`` holds, per point, every cell at ``level`` whose *closed*
    extent contains that point.  ``min_cells`` is the size of an exact set
    cover over those memberships; ``cells`` is one such cover and is an upper
    bound for the witnesses only.  ``excluded`` maps each smaller size ``k``
    to the largest number of witness points any ``k`` cells can cover, which
    lets the lower bound be re-checked without solving again.

    A witness on a face boundary has several memberships.  Those entries must
    not be summed into a cell count; only the exact cover size matters.
    """

    def __init__(self, level, min_cells, cells, memberships, excluded,
                 cover_limited=False, exclusion_available=False):
        self.level = level
        self.min_cells = min_cells
        self.cells = tuple(cells) if cells else ()
        self.memberships = tuple(tuple(m) for m in memberships)
        self.excluded = dict(excluded)
        self.cover_limited = cover_limited
        self.exclusion_available = exclusion_available

    @property
    def determined(self):
        return self.min_cells is not None and not self.cover_limited

    @property
    def common_cells(self):
        """Cells containing *every* witness point (often empty)."""
        if not self.memberships:
            return []
        common = set(cell.id() for cell in self.memberships[0])
        for cells in self.memberships[1:]:
            common &= set(cell.id() for cell in cells)
        return sorted(common)

    def pairwise_common(self, i, j):
        """Cells at this level containing both point ``i`` and point ``j``."""
        left = set(cell.id() for cell in self.memberships[i])
        right = set(cell.id() for cell in self.memberships[j])
        return sorted(left & right)

    def cell_ids(self):
        return [cell.id() for cell in self.cells]

    def __len__(self):
        return self.min_cells if self.min_cells is not None else 0

    def __repr__(self):
        return (
            'WitnessMinimum(level={0.level}, min_cells={0.min_cells}, '
            'determined={0.determined})'.format(self)
        )


class BoundaryWitness(object):
    """Root-level versus deep-level minima for boundary points.

    This is the small-level acceptance control.  ``root_level`` normally
    holds the face roots meeting at a cube corner; ``deep_level`` holds a
    deeper partition that still allows cross-face boundary sharing.  Both use
    the same closed-membership rule, so the levels differ only in resolution.
    """

    def __init__(self, points, descriptions, root_level, deep_level,
                 root_minimum, deep_minimum):
        self.points = tuple(points)
        self.descriptions = tuple(descriptions)
        self.root_level = root_level
        self.deep_level = deep_level
        self.root_minimum = root_minimum
        self.deep_minimum = deep_minimum

    @property
    def no_common_partition(self):
        """True when no single deep cell holds all witnesses."""
        return not self.deep_minimum.common_cells

    def __repr__(self):
        return (
            'BoundaryWitness(root_min={0}, deep_min={1}, deep_level={2})'
            .format(self.root_minimum.min_cells,
                    self.deep_minimum.min_cells, self.deep_level)
        )


class CoveringDiagnosis(object):
    """Diagnostic response for one covering query.

    ``status`` is one of:

    ``satisfied``
        The output fits ``max_cells``.

    ``forced``
        A proven ``lower_bound`` exceeds ``max_cells`` under the original
        configuration.  Parameter attempts are still reported, but they
        describe other conditions, not a compliant answer for this one.

    ``parameter_limited``
        No proof that the original excess is unavoidable, but a feasible
        cover exists under exactly one changed parameter (a larger
        ``max_cells`` or a lower ``min_level``, with ``level_mod`` fixed).
        That cover is evidence about the *new* condition only.

    ``undetermined``
        The output exceeds the target, no proven lower bound exceeds it, and
        no feasible single-parameter change was established within the audit
        budget.  This is not a claim that the excess is forced.
    """

    def __init__(self, region, min_level, max_level, level_mod, max_cells,
                 growth, output_cells, lower_bound, lower_bound_basis,
                 witness, contained, contained_points, conservative,
                 attempts, probe, notes):
        self.region = region
        self.min_level = min_level
        self.max_level = max_level
        self.level_mod = level_mod
        self.max_cells = max_cells
        self.growth = growth
        self.output_cells = tuple(output_cells)
        self.lower_bound = lower_bound
        self.lower_bound_basis = lower_bound_basis
        self.witness = witness
        self.contained = tuple(contained)
        self.contained_points = tuple(contained_points)
        self.conservative = tuple(conservative)
        self.attempts = tuple(attempts)
        self.probe = probe
        self.notes = tuple(notes)

    @property
    def output_size(self):
        return len(self.output_cells)

    @property
    def excess(self):
        return max(0, self.output_size - self.max_cells)

    @property
    def proven_excess(self):
        """True only when a proven lower bound exceeds the target."""
        return self.lower_bound is not None and \
            self.lower_bound > self.max_cells

    @property
    def lower_bound_complete(self):
        """True when the contained/witness evidence was fully enumerated."""
        return bool(self.lower_bound_basis and
                    self.lower_bound_basis.get('evidence_complete'))

    @property
    def alternatives(self):
        """Feasible attempts, i.e. covers under a changed parameter."""
        return tuple(attempt for attempt in self.attempts if attempt.feasible)

    @property
    def status(self):
        if self.output_size <= self.max_cells:
            return 'satisfied'
        if self.proven_excess:
            return 'forced'
        if self.alternatives:
            return 'parameter_limited'
        return 'undetermined'

    def __repr__(self):
        return (
            'CoveringDiagnosis(status={0.status!r}, output={0.output_size}, '
            'max_cells={0.max_cells}, lower_bound={0.lower_bound})'
            .format(self)
        )


def _closed_contains(cell, point, tolerance=1e-12):
    """True if ``point`` is in the closed extent of ``cell``."""
    for k in range(4):
        if point.dot_prod(cell.get_edge_raw(k)) < -tolerance:
            return False
    return True


def _face_ij_candidates(point):
    """Yield ``(face, i, j)`` leaf indices that may hold ``point``."""
    for face in range(6):
        valid, u, v = sphere.face_xyz_to_uv(face, point)
        if not valid:
            continue
        i = sphere.CellId.st_to_ij(sphere.CellId.uv_to_st(u))
        j = sphere.CellId.st_to_ij(sphere.CellId.uv_to_st(v))
        for di in (-1, 0):
            for dj in (-1, 0):
                ii = i + di
                jj = j + dj
                if 0 <= ii < sphere.CellId.MAX_SIZE and \
                        0 <= jj < sphere.CellId.MAX_SIZE:
                    yield face, ii, jj


def closed_cell_membership(point, level):
    """Cells at ``level`` whose closed extent contains ``point``.

    A point in a face interior belongs to one cell.  A point on a face
    boundary belongs to cells on both sides, and a cube-corner point belongs
    to three face-root cells, so the result may contain several cells.  The
    point is normalized first, so any non-zero scalar multiple of a direction
    (an equivalent 3-D representation) yields the same memberships.

    :param point: :class:`s2sphere.Point`
    :param int level: ``0 <= level <= CellId.MAX_LEVEL``
    :returns: list of :class:`s2sphere.CellId` sorted by id
    """
    if not (0 <= level <= sphere.CellId.MAX_LEVEL):
        raise ValueError('level out of range')
    point = point.normalize()
    found = {}
    for face, i, j in _face_ij_candidates(point):
        cell_id = sphere.CellId.from_face_ij(face, i, j).parent(level)
        if cell_id.id() in found:
            continue
        if _closed_contains(sphere.Cell(cell_id), point):
            found[cell_id.id()] = cell_id
    return sorted(found.values(), key=lambda cell_id: cell_id.id())


def _solve_minimum(masks, work_limit):
    """Exact minimum set cover over integer point masks.

    Returns ``(size, chosen_masks)`` or ``(None, [])`` when the work limit is
    hit.  Points that share no candidate cell form independent components, so
    the solver splits them first; each component is tiny for the intended
    uses (a handful of boundary or interior points).
    """
    masks = sorted(set(masks))
    reduced = []
    for index, mask in enumerate(masks):
        dominated = False
        for other_index, other in enumerate(masks):
            if index != other_index and (mask | other) == other and \
                    (mask != other or other_index < index):
                dominated = True
                break
        if not dominated:
            reduced.append(mask)
    masks = reduced
    if not masks:
        return 0, []

    point_count = max(mask.bit_length() for mask in masks)
    parent = list(range(point_count))

    def find(node):
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(a, b):
        root_a, root_b = find(a), find(b)
        if root_a != root_b:
            parent[root_b] = root_a

    for mask in masks:
        first = None
        for point in range(mask.bit_length()):
            if mask & (1 << point):
                if first is None:
                    first = point
                else:
                    union(first, point)

    components = collections.defaultdict(list)
    for mask in masks:
        components[find(mask.bit_length() - 1)].append(mask)

    budget = [work_limit]
    total = 0
    chosen = []
    for component_masks in components.values():
        points = sorted({point for mask in component_masks
                         for point in range(mask.bit_length())
                         if mask & (1 << point)})
        lookup = {point: index for index, point in enumerate(points)}
        rel = sorted({sum(1 << lookup[point] for point in points
                          if mask & (1 << point))
                      for mask in component_masks})

        by_point = collections.defaultdict(list)
        for value in rel:
            for point in range(len(points)):
                if value & (1 << point):
                    by_point[point].append(value)

        best = {}
        choice = {}

        def solve(uncovered):
            if uncovered == 0:
                return 0
            if uncovered in best:
                return best[uncovered]
            budget[0] -= 1
            if budget[0] < 0:
                raise _WorkLimit()
            bit = uncovered & -uncovered
            point = bit.bit_length() - 1
            result = None
            for value in by_point[point]:
                candidate = 1 + solve(uncovered & ~value)
                if result is None or candidate < result:
                    result = candidate
                    choice[uncovered] = value
            best[uncovered] = result
            return result

        try:
            size = solve((1 << len(points)) - 1)
        except _WorkLimit:
            return None, []
        total += size
        uncovered = (1 << len(points)) - 1
        while uncovered and uncovered in choice:
            value = choice[uncovered]
            chosen.append(component_masks[rel.index(value)])
            uncovered &= ~value
    return total, chosen


def _exclusion_evidence(masks, min_size, point_count, maximum_size=6,
                        maximum_entries=16):
    """Largest point count coverable by ``k < min_size`` cells.

    Only attempted for small witness sets; otherwise the exact minimum is
    still reported but without the compact exclusion table.
    """
    if min_size is None or len(masks) > maximum_entries or \
            min_size > maximum_size:
        return {}, False
    excluded = {}
    for size in range(1, min_size):
        best = 0
        for combination in itertools.combinations(masks, size):
            covered = 0
            for mask in combination:
                covered |= mask
            best = max(best, bin(covered).count('1'))
            if best == point_count:
                break
        excluded[size] = best
    return excluded, True


def witness_minimum(points, level, cover_limit=DEFAULT_COVER_LIMIT):
    """Exact minimum number of closed cells at ``level`` covering ``points``.

    The work is proportional to the witnesses' own closed memberships, not to
    the number of cells at ``level``.

    :param points: iterable of :class:`s2sphere.Point`
    :param int level: partition level
    :param int cover_limit: work budget for the exact set cover
    :rtype: :class:`WitnessMinimum`
    """
    points = list(points)
    if not points:
        raise ValueError('need at least one point')
    memberships = [closed_cell_membership(point, level) for point in points]
    if any(not cells for cells in memberships):
        return WitnessMinimum(level, None, [], memberships, {},
                              cover_limited=True)

    masks = collections.defaultdict(int)
    id_to_cell = {}
    for index, cells in enumerate(memberships):
        for cell_id in cells:
            masks[cell_id.id()] |= 1 << index
            id_to_cell[cell_id.id()] = cell_id

    ordered_ids = sorted(masks)
    ordered_masks = [masks[cell_id] for cell_id in ordered_ids]
    min_size, chosen_masks = _solve_minimum(ordered_masks, cover_limit)
    chosen_cells = []
    if min_size is not None:
        remaining = list(chosen_masks)
        for cell_id in ordered_ids:
            if masks[cell_id] in remaining:
                chosen_cells.append(id_to_cell[cell_id])
                remaining.remove(masks[cell_id])
    excluded, exclusion_available = _exclusion_evidence(
        ordered_masks, min_size, len(points))
    return WitnessMinimum(
        level, min_size, chosen_cells, memberships, excluded,
        cover_limited=min_size is None,
        exclusion_available=exclusion_available)


def boundary_witnesses(points, descriptions, root_level, deep_level):
    """Compare root and deeper closed-cell minima for boundary points.

    Both levels use :func:`closed_cell_membership`, so cross-face sharing is
    allowed at either level.  Do not infer "one cell is enough" from the fact
    that no two points are fully separated, and do not infer "three cells are
    needed" from three individually routed cell ids: the exact set-cover size
    is the only correct count.

    :rtype: :class:`BoundaryWitness`
    """
    points = list(points)
    if len(points) != len(descriptions):
        raise ValueError('descriptions must match points')
    root = witness_minimum(points, root_level)
    deep = witness_minimum(points, deep_level)
    return BoundaryWitness(points, descriptions, root_level, deep_level,
                           root, deep)


def _region_anchor(region):
    """Best available interior/axis point for a supported region."""
    for name in ('get_center', 'axis'):
        method = getattr(region, name, None)
        if method is None:
            continue
        value = method()
        if isinstance(value, sphere.Point):
            return value
        if isinstance(value, sphere.LatLng):
            return value.to_point()
    return region.get_cap_bound().axis()


def _cell_points_at(region, level, predicate, probe_limit):
    """Walk ``may_intersect`` neighbours, returning those matching predicate.

    Returns ``(cells, exhausted, visited)``.  The walk stops at
    ``probe_limit``; it never sweeps every cell of the level.
    """
    if level < 0 or level > sphere.CellId.MAX_LEVEL:
        raise ValueError('level out of range')
    start = sphere.CellId.from_point(_region_anchor(region)).parent(level)
    cells = []
    visited = 0
    for cell_id in sphere.RegionCoverer.flood_fill(region, start):
        visited += 1
        if visited > probe_limit:
            return cells, False, visited
        if predicate(cell_id):
            cells.append(cell_id)
    return cells, True, visited


def contained_cells(region, level, probe_limit=DEFAULT_PROBE_LIMIT):
    """Bounded search for cells at ``level`` fully inside ``region``.

    Returns ``(cells, exhausted, visited)``.  When ``exhausted`` is False the
    probe stopped at ``probe_limit``; the returned cells are still pairwise
    disjoint and each needs its own covering cell, so the count remains a
    valid *lower* bound, just not a complete one.
    """
    return _cell_points_at(
        region, level,
        lambda cell_id: region.contains(sphere.Cell(cell_id)),
        probe_limit)


def interior_centred_cells(region, level, probe_limit=DEFAULT_PROBE_LIMIT):
    """Bounded search for cells whose *centre* lies inside ``region``.

    These cells are not necessarily wholly contained, but their centres are
    interior points of the region and are pairwise distinct, so any cover
    needs at least as many cells as there are centres.  This is weaker
    evidence than :func:`contained_cells` but available on regions with no
    fully contained ``min_level`` cell.

    Returns ``(cells, exhausted, visited)``.
    """
    return _cell_points_at(
        region, level,
        lambda cell_id: region.contains(sphere.Cell(cell_id).get_center()),
        probe_limit)


def outer_intersecting_cells(region, level, probe_limit=DEFAULT_PROBE_LIMIT):
    """Cells that only *may* intersect ``region``, i.e. conservative evidence.

    These are exactly the cells that must not be counted as necessary: a cell
    that merely crosses the region boundary can often be replaced by coarser
    or finer cells.  Reported so a caller can see the conservative evidence
    that was deliberately excluded from the lower bound.

    Returns ``(cells, exhausted, visited)``.
    """
    return _cell_points_at(
        region, level,
        lambda cell_id: region.may_intersect(sphere.Cell(cell_id)),
        probe_limit)


def _capture_search(region, min_level, max_level, level_mod, max_cells):
    """Re-run the existing search, returning raw terminal cells.

    Mirrors ``RegionCoverer.__get_covering`` for the exterior covering case
    without touching the production class.
    """
    coverer = sphere.RegionCoverer()
    coverer.min_level = min_level
    coverer.max_level = max_level
    coverer.level_mod = level_mod
    coverer.max_cells = max_cells
    coverer._RegionCoverer__result = []
    coverer._RegionCoverer__pq = []
    coverer._RegionCoverer__region = region
    coverer._RegionCoverer__interior_covering = False
    coverer._RegionCoverer__get_initial_candidates()

    while coverer._RegionCoverer__pq:
        candidate = heapq.heappop(coverer._RegionCoverer__pq)[1]
        result_size = len(coverer._RegionCoverer__pq)
        if candidate.cell.level() < min_level or \
                candidate.num_children == 1 or \
                len(coverer._RegionCoverer__result) + result_size + \
                candidate.num_children <= max_cells:
            for child in candidate.children:
                coverer._RegionCoverer__add_candidate(child)
        else:
            candidate.is_terminal = True
            coverer._RegionCoverer__add_candidate(candidate)

    return list(coverer._RegionCoverer__result)


def _expanded_size(level, min_level, level_mod):
    """Output cells produced by ``denormalize`` for one cell."""
    new_level = max(min_level, level)
    if level_mod > 1:
        new_level += ((sphere.CellId.MAX_LEVEL - (new_level - min_level)) %
                      level_mod)
        new_level = min(sphere.CellId.MAX_LEVEL, new_level)
    return 4 ** (new_level - level)


def _account_growth(region, min_level, max_level, level_mod, max_cells):
    search_cells = _capture_search(
        region, min_level, max_level, level_mod, max_cells)
    normalized = list(sphere.CellUnion(search_cells).cell_ids())

    after_min_level = 0
    after_alignment = 0
    for cell_id in normalized:
        level = cell_id.level()
        after_min_level += 4 ** (max(min_level, level) - level)
        after_alignment += _expanded_size(level, min_level, level_mod)

    growth = CoveringGrowth(
        search=len(search_cells),
        normalized=len(normalized),
        after_min_level=after_min_level,
        output=after_alignment,
        normalization_reduction=len(search_cells) - len(normalized),
        min_level_growth=after_min_level - len(normalized),
        level_alignment_growth=after_alignment - after_min_level,
    )
    return growth


def _covering(region, min_level, max_level, level_mod, max_cells):
    coverer = sphere.RegionCoverer()
    coverer.min_level = min_level
    coverer.max_level = max_level
    coverer.level_mod = level_mod
    coverer.max_cells = max_cells
    return coverer.get_covering(region)


def _point_in_region(region, point):
    try:
        return bool(region.contains(point))
    except (NotImplementedError, AssertionError):
        pass
    try:
        return bool(region.contains(sphere.Cell.from_point(point)))
    except (NotImplementedError, AssertionError):
        return False


def _lower_bound(region, min_level, probe_limit, witness_points,
                 cover_limit):
    """Combine fully contained cells and explicit witnesses.

    Both sources become a point set at ``min_level``:

    * the centre of every fully contained ``min_level`` cell (an interior
      point, so that cell is unavoidable), and
    * caller-supplied witness points.

    The exact closed-cell set cover of that point set is a lower bound.  Any
    covering cell lies inside one ``min_level`` ancestor, so it can hold the
    interior of at most one ``min_level`` cell; covering the points therefore
    needs at least that many cells.

    Cells that merely intersect the region, and cells whose centre happens to
    fall inside it, are deliberately *not* used here: the first are only
    conservative evidence, and the second are reported separately by
    :func:`interior_centred_cells` for callers who want them.  When the exact
    cover cannot finish within ``cover_limit``, the fully contained cells
    alone are still a valid bound provided that probe completed.
    """
    contained, exhausted, visited = contained_cells(
        region, min_level, probe_limit)

    points = []
    for point in witness_points or ():
        if not _point_in_region(region, point):
            raise ValueError('witness point lies outside the region')
        points.append(point)
    contained_points = [sphere.Cell(cell_id).get_center()
                        for cell_id in contained]
    points.extend(contained_points)

    basis = {
        'method': 'disjoint-contained-cells+closed-witness-set-cover',
        'level': min_level,
        'contained_count': len(contained),
        'contained_exhausted': exhausted,
        'probe_limit': probe_limit,
        'probe_visited': visited,
        'witness_points': len(witness_points or ()),
        'interior_points': len(points),
        'evidence_complete': False,
    }

    if not points:
        return None, basis, None, contained, contained_points, visited

    minimum = witness_minimum(points, min_level, cover_limit)
    basis['set_cover_size'] = minimum.min_cells
    basis['set_cover_complete'] = minimum.determined
    if minimum.determined:
        basis['evidence_complete'] = exhausted
        return (minimum.min_cells, basis, minimum, contained,
                contained_points, visited)

    # Exact cover exhausted its budget.  Disjoint contained cells still
    # bound any cover below, but only if the contained probe finished.
    if contained and exhausted:
        basis['method'] = 'disjoint-contained-cells (set cover incomplete)'
        basis['set_cover_complete'] = False
        basis['evidence_complete'] = False
        return len(contained), basis, minimum, contained, contained_points, \
            visited
    basis['set_cover_complete'] = False
    return None, basis, minimum, contained, contained_points, visited


def _attempt_ceiling(max_cells, level_mod):
    """Modest bound on the target-doubling audit.

    Raising ``max_cells`` to the output size always "succeeds", so the audit
    stays near the original target; a distance beyond this is reported as
    undetermined rather than silently called feasible.
    """
    return max(max_cells + 4 ** (level_mod * 2), max_cells * 2)


def _parameter_attempts(region, min_level, max_level, level_mod, max_cells,
                        budget):
    """Recompute with one parameter changed at a time.

    ``level_mod`` is never changed.  A lower ``min_level`` may allow fewer,
    shallower cells; a larger ``max_cells`` may let the search keep a coarser
    answer.  Each attempt is recorded, feasible or not, and the budget is
    split so both families are always represented when possible.
    """
    attempts = []
    if budget <= 0:
        return attempts

    min_level_budget = 0 if min_level == 0 else max(1, budget // 2)
    for looser in range(min_level - 1, -1, -1):
        if len(attempts) >= min_level_budget:
            break
        cells = _covering(region, looser, max_level, level_mod, max_cells)
        attempts.append(ParameterAttempt(
            'min_level', min_level, looser, len(cells), max_cells,
            level_mod, cells if len(cells) <= max_cells else None))
        if len(cells) <= max_cells:
            break

    target_budget = budget - len(attempts)
    target = max_cells + 1
    ceiling = _attempt_ceiling(max_cells, level_mod)
    for _ in range(target_budget):
        if target > ceiling:
            break
        cells = _covering(region, min_level, max_level, level_mod, target)
        attempts.append(ParameterAttempt(
            'max_cells', max_cells, target, len(cells), target, level_mod,
            cells if len(cells) <= target else None))
        if len(cells) <= target:
            break
        target = min(ceiling, max(target + 1, target * 2))
    return attempts


def diagnose_covering(region, min_level=0, max_level=None, level_mod=1,
                      max_cells=8, witness_points=None,
                      probe_limit=DEFAULT_PROBE_LIMIT,
                      cover_limit=DEFAULT_COVER_LIMIT,
                      alternative_attempts=8):
    """Diagnose one covering query without changing the list API.

    :param region: any region accepted by :class:`RegionCoverer`
    :param int min_level: configured minimum level
    :param int max_level: configured maximum level (default ``MAX_LEVEL``)
    :param int level_mod: configured level step (1-3)
    :param int max_cells: configured target count
    :param witness_points: optional iterable of points any covering of the
        region must cover.  Their exact closed-cell minimum at ``min_level``
        contributes to the lower bound only.
    :param int probe_limit: cap on the local contained/outer probe
    :param int cover_limit: work budget for the exact witness set cover
    :param int alternative_attempts: budget for parameter recomputes; ``0``
        skips them, keeping an expensive large-level query cheap.
    :rtype: :class:`CoveringDiagnosis`
    """
    if max_level is None:
        max_level = sphere.CellId.MAX_LEVEL
    if max_level < min_level:
        raise ValueError('max_level must be >= min_level')
    if not (1 <= level_mod <= 3):
        raise ValueError('level_mod must be in 1..3')

    output_cells = _covering(region, min_level, max_level, level_mod,
                             max_cells)
    growth = _account_growth(
        region, min_level, max_level, level_mod, max_cells)

    notes = []
    if not growth.output_matches:
        notes.append(
            'accounted growth does not reproduce the output length; treat '
            'the stage deltas as approximate')
    if growth.search:
        notes.append(
            'search cell count is a candidate count, not a necessity bound')
    if growth.normalization_reduction:
        notes.append(
            'normalization reduced {0} search cells to {1}'.format(
                growth.search, growth.normalized))
    if growth.min_level_growth:
        notes.append(
            'min_level={0} expanded {1} normalized cells to {2}'.format(
                min_level, growth.normalized, growth.after_min_level))
    if growth.level_alignment_growth:
        notes.append(
            'level_mod={0} aligned the list to {1} cells'.format(
                level_mod, growth.after_min_level +
                growth.level_alignment_growth))

    lower_bound = None
    lower_bound_basis = None
    witness = None
    contained = []
    contained_points = []
    conservative = []
    visited = 0
    if len(output_cells) > max_cells:
        lower_bound, lower_bound_basis, witness, contained, \
            contained_points, visited = _lower_bound(
                region, min_level, probe_limit, witness_points, cover_limit)
        if not contained:
            conservative, _, _ = outer_intersecting_cells(
                region, min_level, probe_limit)
        notes.append(
            'closed-boundary memberships are resolved by set cover and are '
            'not summed; outer-intersecting cells are not counted')

    attempts = []
    if len(output_cells) > max_cells:
        attempts = _parameter_attempts(
            region, min_level, max_level, level_mod, max_cells,
            alternative_attempts)

    probe = {
        'limit': probe_limit,
        'visited': visited,
        'exhausted': lower_bound_basis.get('contained_exhausted')
        if lower_bound_basis else None,
        'contained': len(contained),
        'interior_points': lower_bound_basis.get('interior_points')
        if lower_bound_basis else 0,
        'conservative': len(conservative),
    }

    return CoveringDiagnosis(
        region=region,
        min_level=min_level,
        max_level=max_level,
        level_mod=level_mod,
        max_cells=max_cells,
        growth=growth,
        output_cells=output_cells,
        lower_bound=lower_bound,
        lower_bound_basis=lower_bound_basis,
        witness=witness,
        contained=contained,
        contained_points=contained_points,
        conservative=conservative,
        attempts=attempts,
        probe=probe,
        notes=notes,
    )
