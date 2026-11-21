"""Pure Python implementation of s2-geometry library."""
# flake8: noqa  (don't lint this file)

from __future__ import absolute_import
from .sphere import *
from .partition import (
    DEFAULT_LEVELS,
    STATUS_BUDGET,
    STATUS_GAP,
    STATUS_OK,
    PartitionPlan,
    PartitionPlanner,
    normalize_partition,
    plan_partition,
    plan_scan_partition,
)

__version__ = '0.2.5'
