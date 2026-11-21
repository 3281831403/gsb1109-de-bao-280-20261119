"""Pure Python implementation of s2-geometry library."""
# flake8: noqa  (don't lint this file)

from __future__ import absolute_import
from .sphere import *
from .diagnostics import (
    CoveringDiagnosis,
    CoveringGrowth,
    ParameterAttempt,
    WitnessMinimum,
    BoundaryWitness,
    diagnose_covering,
    witness_minimum,
    boundary_witnesses,
    closed_cell_membership,
    contained_cells,
    outer_intersecting_cells,
)

__version__ = '0.2.5'
