# -*- coding: UTF-8 -*-
#
# Copyright 2011-2019 by Dirk Gorissen, Stephen Rauch and Contributors
# All rights reserved.
# This file is part of the Pycel Library, Licensed under GPLv3 (the 'License')
# You may not use this work except in compliance with the License.
# You may obtain a copy of the Licence at:
#   https://www.gnu.org/licenses/gpl-3.0.en.html

"""Diagnostics for workbooks calculated with iterative (circular) references.

The diagnostics are read only: they run the same iterative calculation as
:meth:`pycel.excelcompiler.ExcelCompiler.evaluate` and report what happened,
without rewriting any workbook formula.
"""

from collections import namedtuple
from numbers import Number

import networkx as nx

from pycel.excelutil import iterative_eval_tracker

MAX_ITERATIONS = 'max_iterations'
TOLERANCE_REACHED = 'tolerance'

LoopReport = namedtuple(
    'LoopReport',
    'name members upstream local_stable converged first_settled_iteration')


class CircularDiagnosis(namedtuple(
        'CircularDiagnosis',
        'iterations tolerance iterations_run stop_reason loops values '
        'sources unconverged_sources')):
    """Result of an iterative calculation with per-loop provenance.

    :ivar iterations: configured maximum iteration count
    :ivar tolerance: configured convergence tolerance
    :ivar iterations_run: number of iterations actually performed
    :ivar stop_reason: ``tolerance`` when every active cell settled, or
        ``max_iterations`` when the iteration cap was reached
    :ivar loops: tuple of :class:`LoopReport` ordered by member address
    :ivar values: mapping of the requested output addresses to their values
        as left by the iterative calculation
    :ivar sources: mapping of each output address to the loops feeding it
    :ivar unconverged_sources: mapping of each output address to the loops
        feeding it that had not converged when iteration stopped
    """

    def loop(self, name):
        """Return the :class:`LoopReport` with the given loop name."""
        return next(report for report in self.loops if report.name == name)

    @property
    def unconverged_loops(self):
        """Names of the loops that had not converged when iteration stopped."""
        return tuple(loop.name for loop in self.loops if not loop.converged)


def discover_loops(dep_graph):
    """Return the cyclic strongly connected components of a dependency graph.

    Each loop is returned as a tuple of cells, sorted by address.  The loops
    themselves are sorted on the address of their first member so that the
    reported membership does not depend on graph iteration order.
    """
    loops = []
    for component in nx.strongly_connected_components(dep_graph):
        cells = tuple(sorted(component, key=lambda cell: cell.address.address))
        if len(cells) > 1 or dep_graph.has_edge(cells[0], cells[0]):
            loops.append(cells)
    loops.sort(key=lambda cells: cells[0].address.address)
    return loops


def _within_tolerance(old_value, new_value, tolerance):
    if isinstance(old_value, Number) and isinstance(new_value, Number):
        return abs(new_value - old_value) <= tolerance
    return old_value == new_value


def _external_precedents(compiler, members):
    """Precedent cells of a loop that are not loop members themselves."""
    member_set = set(members)
    seen = set()
    frontier = list(members)
    while frontier:
        cell = frontier.pop()
        for address in cell.needed_addresses:
            precedent = compiler.cell_map.get(address.address)
            if precedent is not None and precedent not in seen:
                seen.add(precedent)
                if precedent not in member_set:
                    frontier.append(precedent)
    return seen - member_set


def _local_stability_probe(compiler, members, iterations, tolerance):
    """Check whether a loop settles on its own within the iteration cap.

    Inputs coming from outside the loop are frozen at their current values,
    so a loop that is locally stable but driven by an unsettled upstream loop
    is reported as locally stable even though it never settles in the live
    calculation.  All cell and tracker state is restored afterwards.
    """
    snapshot = {
        cell: (cell._value, cell._prev_value, cell.wip) for cell in members}
    tracker_state = dict(iterative_eval_tracker.ns.__dict__)
    external = _external_precedents(compiler, members)

    probe_tracker = iterative_eval_tracker(iterations, tolerance)
    settled = False
    try:
        for _ in range(iterations):
            probe_tracker.inc_iteration_number()
            for cell in external:
                probe_tracker.calced(cell)

            previous = {cell: cell._value for cell in members}
            new_values = {cell: compiler.eval(cell) for cell in members}
            for cell in members:
                cell._value = new_values[cell]
                cell.wip = False

            if all(_within_tolerance(previous[cell], new_values[cell],
                                     tolerance) for cell in members):
                settled = True
                break
    finally:
        for cell, (value, prev_value, wip) in snapshot.items():
            cell._value = value
            cell._prev_value = prev_value
            cell.wip = wip
        for key, value in tracker_state.items():
            setattr(iterative_eval_tracker.ns, key, value)

    return settled


def _upstream_loops(dep_graph, loops):
    """Map each loop to the loops that feed values into it."""
    upstream = {}
    for name, members in loops:
        sources = set()
        for other_name, other_members in loops:
            if other_name != name and any(
                    nx.has_path(dep_graph, source, target)
                    for source in other_members for target in members):
                sources.add(other_name)
        upstream[name] = tuple(sorted(sources))
    return upstream


def _loop_sources(dep_graph, cell, named_loops):
    """Names of the loops that a cell depends on (including itself)."""
    if cell in dep_graph:
        ancestors = nx.ancestors(dep_graph, cell)
        ancestors.add(cell)
    else:
        ancestors = {cell}
    return tuple(sorted(
        name for name, members in named_loops
        if any(member in ancestors for member in members)))


def run_circular_diagnosis(compiler, output_addrs, iterations, tolerance):
    """Run an iterative calculation and collect loop level diagnostics.

    The calculation follows the same code path as
    :meth:`ExcelCompiler.evaluate` (the graph is built lazily during the
    first iteration), so the reported values match an ordinary iterative
    evaluation exactly.  Loop discovery runs once the graph is complete.

    :param compiler: an :class:`ExcelCompiler` configured with ``cycles``
    :param output_addrs: an address, or tuple/list of addresses, to calculate
    :param iterations: maximum iteration count
    :param tolerance: maximum per iteration change considered settled
    :return: a :class:`CircularDiagnosis`
    """
    if isinstance(output_addrs, str):
        outputs = (output_addrs,)
    else:
        outputs = tuple(output_addrs)

    tracker = iterative_eval_tracker(iterations, tolerance)
    last_changed = {}
    iterations_run = 0
    while True:
        tracker.inc_iteration_number()
        iterations_run += 1
        compiler._evaluate_non_iterative(outputs)

        for cell in tracker.ns.todo:
            last_changed[cell] = iterations_run

        if tracker.done:
            break

    stop_reason = (TOLERANCE_REACHED if not tracker.ns.todo
                   else MAX_ITERATIONS)

    loop_cells = discover_loops(compiler.dep_graph)
    named_loops = tuple(
        (f'loop-{index}', members)
        for index, members in enumerate(loop_cells, start=1))

    def first_settled(members):
        # a cell settles one iteration after its last change; cells still
        # changing in the final iteration never settle
        changed = (last_changed[cell] for cell in members
                   if cell in last_changed)
        latest = max(changed, default=0)
        return latest + 1 if latest < iterations_run else None

    local_stable = {
        name: _local_stability_probe(
            compiler, members, iterations, tolerance)
        for name, members in named_loops}
    upstream = _upstream_loops(compiler.dep_graph, named_loops)

    converged = {}
    for name, _ in sorted(named_loops, key=lambda item: len(upstream[item[0]])):
        converged[name] = (
            local_stable[name]
            and all(converged[source] for source in upstream[name]))

    loops = tuple(
        LoopReport(
            name=name,
            members=tuple(cell.address.address for cell in members),
            upstream=upstream[name],
            local_stable=local_stable[name],
            converged=converged[name],
            first_settled_iteration=first_settled(members))
        for name, members in named_loops)

    values = {}
    sources = {}
    unconverged_sources = {}
    for address in outputs:
        cell = compiler.cell_map[address]
        values[address] = cell.value
        cell_sources = _loop_sources(compiler.dep_graph, cell, named_loops)
        sources[address] = cell_sources
        unconverged_sources[address] = tuple(
            name for name in cell_sources if not converged[name])

    return CircularDiagnosis(
        iterations=iterations,
        tolerance=tolerance,
        iterations_run=iterations_run,
        stop_reason=stop_reason,
        loops=loops,
        values=values,
        sources=sources,
        unconverged_sources=unconverged_sources)
