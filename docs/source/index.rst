.. Pycel documentation master file, created by
   sphinx-quickstart on Sat Dec 22 11:57:41 2018.
   You can adapt this file completely to your liking, but it should at least
   contain the root `toctree` directive.

Welcome to PyCel's documentation!
=================================

.. toctree::
   :maxdepth: 4
   :caption: Contents:


ExcelCompiler
=====================

.. autoclass:: excelcompiler.ExcelCompiler
   :members:


Circular Reference Diagnosis
=============================

When a workbook is loaded with iterative calculation enabled,
:meth:`excelcompiler.ExcelCompiler.circular_diagnosis` runs the same
iterative calculation as ``evaluate`` and additionally reports the loops
in the dependency graph, whether each loop is locally stable and fully
converged, when it settled, and which loops feed each requested summary.

.. autoclass:: circular.CircularDiagnosis
   :members:

.. autoclass:: circular.LoopReport
   :members:


AddressRange
=====================

.. autoclass:: excelutil.AddressRange
   :members:


AddressCell
=====================

.. autoclass:: excelutil.AddressCell
   :members:
