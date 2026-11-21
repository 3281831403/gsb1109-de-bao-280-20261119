.. _quickstart:


Examples
========

One of the standard applications is to get a set of S2 cells at various levels
covering a rectangle in :math:`(lat, lng)` coordinates:

.. code-block:: python

    import s2sphere

    r = s2sphere.RegionCoverer()
    p1 = s2sphere.LatLng.from_degrees(33, -122)
    p2 = s2sphere.LatLng.from_degrees(33.1, -122.1)
    cell_ids = r.get_covering(s2sphere.LatLngRect.from_point_pair(p1, p2))
    print(cell_ids)

which prints this list:

.. code-block:: sh

    [9291041754864156672, 9291043953887412224, 9291044503643226112, 9291045878032760832, 9291047252422295552, 9291047802178109440, 9291051650468806656, 9291052200224620544]

Why a covering exceeds ``max_cells``
------------------------------------

``get_covering`` may return more cells than ``max_cells``. To see whether a
``min_level`` or ``level_mod`` limit forced that, ask for a diagnosis of the
same query. The original list call is unchanged:

.. code-block:: python

    import s2sphere

    region = s2sphere.LatLngRect.from_point_pair(
        s2sphere.LatLng.from_degrees(-0.8, 44.2),
        s2sphere.LatLng.from_degrees(0.8, 45.8),
    )
    r = s2sphere.RegionCoverer()
    r.min_level = 8
    r.level_mod = 2
    r.max_cells = 8
    cells = r.get_covering(region)

    diagnosis = s2sphere.diagnose_covering(
        region, min_level=8, level_mod=2, max_cells=8)
    print(diagnosis.status)          # 'forced'
    print(diagnosis.lower_bound)     # proven minimum, e.g. 24
    print(diagnosis.growth)          # search/normalized/min_level/alignment

The stage sizes in ``diagnosis.growth`` separate the output growth caused by
normalization, by ``min_level`` expansion, and by ``level_mod`` alignment.
``diagnosis.lower_bound`` is set only when the evidence proves it: disjoint
fully contained ``min_level`` cells, each with an interior point, plus any
explicit ``witness_points``. Candidate cells, a boundary point's several
closed memberships, and merely outer-intersecting cells are never counted as
necessary. When the bounded probe cannot prove anything, ``status`` stays
``'undetermined'`` rather than guessing.

``diagnosis.attempts`` records recomputations that change exactly one
parameter: a lower ``min_level`` or a larger ``max_cells``, always with the
same ``level_mod``. A feasible attempt is a cover under the *new* condition;
it never rewrites the original verdict.

