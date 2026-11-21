"""Exact scan-partition planning over a sparse set of allowed cell levels.

The scan partition table accepts only a fixed, sparse set of levels (8, 10 and
13 by default).  :func:`plan_partition` turns a mixed covering -- parents,
descendants, duplicates and unordered input -- into an exact, non-overlapping
set of keys at those levels.

The plan never changes which part of the sphere is scanned: output keys always
cover exactly the normalized input covering.  Cells that cannot be represented
at an allowed level are reported as gaps instead of being rounded, padded with
neighbours or dropped.

Existing keys are reused where possible.  Retiring a key re-encodes every fact
row indexed under it, and a row that is indexed by several retired keys is
still only re-encoded once.  Candidate plans are therefore compared by the
global set of affected rows first, then by the number of output keys, and
finally by CellId order.
"""

from __future__ import print_function, unicode_literals, division

import bisect
import collections

from .sphere import CellId, CellUnion


DEFAULT_LEVELS = (8, 10, 13)

# Upper bound on the Pareto frontier kept while combining subtrees.  Rows are
# shared between arbitrary keys, so the exact frontier can grow exponentially
# in contrived inputs; the bound keeps large manifests tractable while always
# retaining the candidates that are best on the stated objective.
MAX_FRONTIER = 512

STATUS_OK = 'ok'
STATUS_GAP = 'gap'
STATUS_BUDGET = 'budget'


def _as_levels(levels):
    levels = tuple(sorted(set(int(level) for level in levels)))
    if not levels:
        raise ValueError('at least one allowed level is required')
    for level in levels:
        if level < 0 or level > CellId.MAX_LEVEL:
            raise ValueError('allowed level out of range: {!r}'.format(level))
    return levels


def _as_cell_id(value):
    if isinstance(value, CellId):
        return value
    return CellId(int(value))


def _first_level_at_or_above(level, levels):
    for candidate in levels:
        if candidate >= level:
            return candidate
    return None


def _first_level_above(level, levels):
    for candidate in levels:
        if candidate > level:
            return candidate
    return None


def _minimum_keys(cell_id, levels):
    """Smallest possible number of allowed keys for one normalized cell.

    Returns ``None`` when the cell lies below the deepest allowed level.
    """
    level = cell_id.level()
    if level in levels:
        return 1
    target = _first_level_at_or_above(level, levels)
    if target is None:
        return None
    return 1 << (2 * (target - level))


def _minimum_partition(cell_id, levels):
    """Coarsest allowed-level keys that exactly cover ``cell_id``."""
    level = cell_id.level()
    if level in levels:
        return [cell_id]
    target = _first_level_at_or_above(level, levels)
    if target is None:
        return []
    return list(cell_id.children(target))


class _Rows(object):
    """Bitset over dense internal row indices.

    ``plan_partition`` maps the caller's possibly large row ids to small
    indices so unions, subset tests and cardinalities stay cheap even when the
    caller uses sparse or string identifiers.
    """

    __slots__ = ('bits',)

    def __init__(self, bits=0):
        self.bits = bits

    def __or__(self, other):
        return _Rows(self.bits | other.bits)

    def __len__(self):
        return bin(self.bits).count('1')

    def is_subset(self, other):
        return (other.bits & self.bits) == self.bits

    def disjoint(self, other):
        return not (self.bits & other.bits)

    def indices(self):
        bits = self.bits
        while bits:
            lowest = bits & -bits
            yield lowest.bit_length() - 1
            bits ^= lowest


def _sorted(values):
    values = list(values)
    try:
        return sorted(values)
    except TypeError:
        return sorted(values, key=repr)


class PartitionPlan(object):
    """Result of :func:`plan_partition`.

    ``status`` is ``'ok'``, ``'gap'`` or ``'budget'``.

    For an ``'ok'`` plan:

    * ``keys`` -- sorted :class:`s2sphere.CellId` output cells, exact and
      non-overlapping.
    * ``moved_rows`` -- sorted affected fact row ids, each listed once.
    * ``kept_keys`` / ``retired_keys`` -- partition of the caller's existing
      keys.  Kept keys are also present in ``keys``.
    * ``attributed_keys`` -- every retired key mapped to the output keys that
      supersede it.
    * ``row_targets`` -- every moved row mapped to the output keys that now
      index it, including a kept key it still belongs to.

    For a ``'gap'`` plan ``gaps`` maps each unrepresentable deep cell to its
    containing allowed-level ancestor and the cells still missing under that
    ancestor.  For a ``'budget'`` plan ``minimum_keys`` is the fewest keys an
    exact covering can use; nothing is padded to reach the limit.

    ``missing`` is a convenience view over ``gaps``: it flattens the missing
    descendant cells of every gap, so a caller can localize a hole without
    reaching into the per-ancestor details.
    """

    def __init__(self, status, keys, moved_rows, kept_keys, retired_keys,
                 attributed_keys, row_targets, gaps, minimum_keys, max_cells):
        self.status = status
        self.keys = tuple(keys)
        self.moved_rows = tuple(moved_rows)
        self.kept_keys = tuple(kept_keys)
        self.retired_keys = tuple(retired_keys)
        self.attributed_keys = attributed_keys
        self.row_targets = row_targets
        self.gaps = gaps
        self.minimum_keys = minimum_keys
        self.max_cells = max_cells

    # Convenient aliases used by callers that model the result as a manifest.
    @property
    def cell_ids(self):
        return self.keys

    @property
    def feasible(self):
        return self.status == STATUS_OK

    @property
    def missing(self):
        if self.status != STATUS_GAP:
            return ()
        result = []
        for detail in self.gaps.values():
            result.extend(detail['missing'])
        return tuple(_sorted(result))

    def __repr__(self):
        return ('PartitionPlan(status={!r}, keys={}, moved_rows={}, '
                'minimum_keys={!r})').format(
                    self.status, len(self.keys), len(self.moved_rows),
                    self.minimum_keys)


class _Option(object):
    """One exact partition of a subtree, with the rows it retires."""

    __slots__ = ('keys', 'rows', 'universe', 'sort_key')

    def __init__(self, keys, rows, universe=None):
        self.keys = tuple(keys)
        self.rows = rows
        self.universe = universe if universe is not None else _Rows()
        self.sort_key = tuple(sorted(cell_id.id() for cell_id in self.keys))

    @property
    def key_count(self):
        return len(self.keys)

    def combined_with(self, other):
        return _Option(self.keys + other.keys, self.rows | other.rows,
                       self.universe | other.universe)


def _best_by_key_count(options):
    """Keep the least-row (then CellId) option for every key count.

    Only valid when the option universes are disjoint, because then total
    moved rows are additive and one option cannot mask another via a shared
    row.
    """
    best = {}
    for option in options:
        current = best.get(option.key_count)
        if current is None or (len(option.rows), option.sort_key) < (
                len(current.rows), current.sort_key):
            best[option.key_count] = option
    return [best[count] for count in sorted(best)]


def _prune(options):
    """Reduce options to a Pareto frontier.

    Options with the same retired-row set and key count are interchangeable
    except for their CellId order, so only the lexicographically smallest is
    kept.  An option is then dropped when another retires a subset of its rows
    with no more keys; incomparable row sets are all retained, since they may
    interact differently with rows shared by another subtree.
    """
    deduped = {}
    for option in options:
        signature = (option.rows.bits, option.key_count)
        current = deduped.get(signature)
        if current is None or option.sort_key < current.sort_key:
            deduped[signature] = option

    ordered = sorted(
        deduped.values(),
        key=lambda option: (
            len(option.rows), option.key_count, option.sort_key))
    kept = []
    for option in ordered:
        dominated = False
        for other in kept:
            if not option.rows.is_subset(other.rows):
                continue
            if other.key_count <= option.key_count:
                dominated = True
                break
        if not dominated:
            kept.append(option)

    if len(kept) > MAX_FRONTIER:
        kept = kept[:MAX_FRONTIER]
    return kept


def _combine(left, right):
    """Combine two option groups.

    Most sibling subtrees carry disjoint row sets, and for those the total
    moved rows are additive and only the cheapest option per key count can
    matter.  Groups that share rows keep the full Pareto frontier.
    """
    if not left:
        return right
    if not right:
        return left

    left_universe = left[0].universe
    right_universe = right[0].universe
    disjoint = left_universe.disjoint(right_universe)

    if disjoint:
        left = _best_by_key_count(left)
        right = _best_by_key_count(right)

    combined = []
    for left_option in left:
        for right_option in right:
            combined.append(left_option.combined_with(right_option))

    return _prune(combined)


class _RegionPlanner(object):
    """Enumerates exact partitions of one maximal normalized cell.

    A subtree with no existing key has exactly one useful partition: the
    coarsest allowed-level keys that tile it.  Only subtrees carrying existing
    keys branch between keeping a cell whole and splitting it, so work is
    bounded by the number of existing keys rather than by leaf cells.  When a
    cell is split, only the children that actually carry existing keys are
    recursed into; the rest are emitted as their canonical coarsest tiles.
    """

    def __init__(self, cell_id, levels, eligible):
        self.cell_id = cell_id
        self.levels = levels
        self.deepest = levels[-1]
        self.key_ids = sorted(key.id() for key in eligible)
        self.rows_by_id = dict(
            (key.id(), rows) for key, rows in eligible.items())

    def _ids_in(self, cell):
        if not self.key_ids:
            return []
        lo = bisect.bisect_left(self.key_ids, cell.range_min().id())
        hi = bisect.bisect_right(self.key_ids, cell.range_max().id())
        return self.key_ids[lo:hi]

    def options(self):
        return self._node_options(self.cell_id)[0]

    def _node_options(self, cell):
        level = cell.level()
        ids = self._ids_in(cell)
        universe = _Rows()
        for key_id in ids:
            universe = universe | self.rows_by_id[key_id]

        if not ids:
            return ([_Option(_minimum_partition(cell, self.levels),
                             universe)], universe)

        allowed = level in self.levels
        options = []
        exact_rows = self.rows_by_id.get(cell.id())
        if allowed:
            descendants = _Rows()
            for key_id in ids:
                if key_id == cell.id():
                    continue
                descendants = descendants | self.rows_by_id[key_id]
            options.append(_Option([cell], descendants, universe))

        if level < self.deepest:
            child_level = _first_level_above(level, self.levels)
            if child_level is not None:
                split = self._split(cell, child_level)
                options.extend(split)

        options = _prune(options)
        for option in options:
            option.universe = universe
        return (options, universe)

    def _split(self, cell, child_level):
        """Partition ``cell`` into all descendants at ``child_level``.

        Every child must be materialized here: an exact covering cannot leave
        a hole, even when the child carries no existing key.
        """
        exact_rows = self.rows_by_id.get(cell.id())
        options = [_Option([], exact_rows if exact_rows is not None
                           else _Rows(), _Rows())]
        universe = exact_rows if exact_rows is not None else _Rows()

        for child in cell.children(child_level):
            if not self._ids_in(child):
                child_options = [_Option([child], _Rows(), _Rows())]
                child_universe = _Rows()
            else:
                child_options, child_universe = self._node_options(child)
                if not child_options:
                    return []
            universe = universe | child_universe
            options = _combine(options, child_options)

        for option in options:
            option.universe = universe
        return options


def _containing_cell(cell_id, starts, normalized):
    index = bisect.bisect_right(starts, cell_id.range_min().id()) - 1
    if index < 0:
        index = 0
    for candidate_index in (index, index + 1):
        if 0 <= candidate_index < len(normalized):
            candidate = normalized[candidate_index]
            if candidate.contains(cell_id):
                return candidate
    return None


def _existing_items(existing_keys):
    if hasattr(existing_keys, 'items'):
        return existing_keys.items()
    return existing_keys


def plan_partition(covering, existing_keys, allowed_levels=DEFAULT_LEVELS,
                   max_cells=None):
    """Build an exact allowed-level partition with minimal row movement.

    :param covering:
        Mixed :class:`s2sphere.CellId` values (or integer ids) describing the
        area to scan.  Duplicates, parents, descendants, cross-face cells and
        unordered input are accepted.
    :param existing_keys:
        Mapping (or iterable of pairs) from each key currently in use to the
        iterable of affected fact row ids recorded under it.  A row may appear
        under several keys; row ids only need to be hashable, and are returned
        in their natural order when sortable.
    :param allowed_levels:
        Sparse levels accepted by the partition table.  The deepest level is
        the only one at which an arbitrary covering is guaranteed to be
        expressible; anything deeper is reported as a gap.
    :param max_cells:
        Maximum number of output keys, or ``None`` for no limit.  When even
        the coarsest exact covering exceeds it, the plan reports
        ``minimum_keys`` instead of padding the covering.
    :returns:
        :class:`PartitionPlan`.

    Existing keys participate in the choice only when they are themselves at
    an allowed level and lie inside the target covering.  Every other existing
    key is retired unconditionally.  A candidate plan is scored by the global
    union of rows under retired keys, then by output key count, then by the
    sorted CellId sequence of its output.
    """
    levels = _as_levels(allowed_levels)
    if max_cells is not None:
        max_cells = int(max_cells)
        if max_cells < 0:
            raise ValueError('max_cells must be non-negative')

    coverage = CellUnion([_as_cell_id(value) for value in covering])
    normalized = coverage.cell_ids()
    deepest = levels[-1]

    gaps = collections.OrderedDict()
    minimum_keys = 0
    for cell_id in normalized:
        count = _minimum_keys(cell_id, levels)
        if count is None:
            ancestor = cell_id.parent(deepest)
            detail = gaps.get(ancestor)
            if detail is None:
                detail = {
                    'ancestor': ancestor,
                    'missing': CellUnion.get_difference(
                        CellUnion([ancestor]), coverage).cell_ids(),
                    'deep_cells': [],
                }
                gaps[ancestor] = detail
            detail['deep_cells'].append(cell_id)
        else:
            minimum_keys += count

    if gaps:
        return PartitionPlan(
            STATUS_GAP, (), (), (), (), collections.OrderedDict(), {}, gaps,
            None, max_cells)

    if max_cells is not None and minimum_keys > max_cells:
        return PartitionPlan(
            STATUS_BUDGET, (), (), (), (), collections.OrderedDict(), {},
            collections.OrderedDict(), minimum_keys, max_cells)

    row_index = {}
    row_values = []
    existing = collections.OrderedDict()
    for key, row_ids in _existing_items(existing_keys):
        cell_id = _as_cell_id(key)
        bits = 0
        for row_id in row_ids:
            index = row_index.get(row_id)
            if index is None:
                index = len(row_values)
                row_index[row_id] = index
                row_values.append(row_id)
            bits |= 1 << index
        existing[cell_id] = existing.get(cell_id, _Rows()) | _Rows(bits)

    starts = [cell_id.range_min().id() for cell_id in normalized]
    eligible_by_region = collections.OrderedDict()
    constant = _Rows()
    for key in sorted(existing, key=lambda cell_id: cell_id.id()):
        rows = existing[key]
        region = _containing_cell(key, starts, normalized)
        keepable = (region is not None
                    and key.level() in levels
                    and region.contains(key))
        if not keepable:
            constant = constant | rows
            continue
        eligible_by_region.setdefault(region.id(), collections.OrderedDict())[
            key] = rows

    options = [_Option([], _Rows(), _Rows())]
    for region in normalized:
        planner = _RegionPlanner(
            region, levels, eligible_by_region.get(region.id(), {}))
        region_options = planner.options()
        options = _combine(options, region_options)

    if not options:
        options = [_Option([], _Rows(), _Rows())]

    if max_cells is not None:
        options = [
            option for option in options if option.key_count <= max_cells]
        if not options:
            return PartitionPlan(
                STATUS_BUDGET, (), (), (), (), collections.OrderedDict(), {},
                collections.OrderedDict(), minimum_keys, max_cells)

    best = min(options, key=lambda option: (
        len(option.rows | constant), option.key_count, option.sort_key))
    moved = best.rows | constant

    keys = sorted(best.keys, key=lambda cell_id: cell_id.id())
    output_ids = set(key.id() for key in keys)
    ordered_existing = sorted(existing, key=lambda cell_id: cell_id.id())
    kept = [key for key in ordered_existing if key.id() in output_ids]
    retired = [key for key in ordered_existing if key.id() not in output_ids]

    attributed = collections.OrderedDict()
    for key in retired:
        targets = sorted(
            (out for out in keys if out.intersects(key)),
            key=lambda cell_id: cell_id.id())
        if not targets and keys:
            index = bisect.bisect_left(
                [cell.id() for cell in keys], key.id())
            index = min(index, len(keys) - 1)
            targets = [keys[index]]
        attributed[key] = targets

    row_keys = collections.defaultdict(list)
    for key in ordered_existing:
        for index in existing[key].indices():
            row_keys[row_values[index]].append(key)

    moved_rows = _sorted(
        row_values[index] for index in moved.indices())

    row_targets = collections.OrderedDict()
    for row_id in moved_rows:
        targets = set()
        for key in row_keys.get(row_id, ()):
            if key.id() in output_ids:
                targets.add(key)
            else:
                targets.update(attributed[key])
        row_targets[row_id] = sorted(
            targets, key=lambda cell_id: cell_id.id())

    return PartitionPlan(
        STATUS_OK, keys, moved_rows, kept, retired, attributed, row_targets,
        collections.OrderedDict(), minimum_keys, max_cells)


class PartitionPlanner(object):
    """Reusable planner with fixed allowed levels and key budget."""

    def __init__(self, allowed_levels=DEFAULT_LEVELS, max_cells=None):
        self.allowed_levels = _as_levels(allowed_levels)
        self.max_cells = max_cells

    def plan(self, covering, existing_keys):
        return plan_partition(
            covering, existing_keys, self.allowed_levels, self.max_cells)


# Descriptive aliases for callers that frame the result as a manifest.
normalize_partition = plan_partition
plan_scan_partition = plan_partition
