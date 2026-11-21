Preflighting an In-Memory Import
================================

.. py:module:: pyslet.odata2.importplan

When a batch of JSON mutations is imported into an
:class:`~pyslet.odata2.memds.InMemoryEntityContainer` it is often
desirable to preview the effect of every entry *before* anything is
written.  :func:`~pyslet.odata2.importplan.preflight_batch` provides that
preview.

The three mutation verbs are the ones the in-memory save path already
implements:

``POST``
    insert.  Missing properties take their CSDL ``DefaultValue``, or
    NULL when they are nullable.

``MERGE``
    update with merge semantics (``update_entity(..., merge=True)``).
    Omitted properties keep the value the entity has at that point in
    the batch.  No default is ever applied.

``PUT``
    update with replace semantics (``update_entity(..., merge=False)``),
    i.e. the existing convention: omitted properties are reset to their
    declared defaults.

A typical batch might create an entity, merge into it and finally
replace it::

	from pyslet.odata2 import importplan

	entries = [
	    {"operation": "POST",
	     "body": {"ID": 1, "Name": "Widget",
	              "ShippingAddress": {"Region": "EU"}}},
	    {"operation": "MERGE",
	     "body": {"ID": 1, "ShippingAddress": {"City": "Berlin",
	                                           "PostalCode": None}}},
	    {"operation": "PUT",
	     "body": {"ID": 1, "Name": "Widget Mk II"}},
	]

	result = importplan.preflight_batch(products, entries)
	print result.summary()

Nothing is written.  ``products.data`` and the model are unchanged and
``result.store_changed`` and ``result.model_changed`` are both False.

Per-leaf decisions
------------------

Every leaf of every address (complex) property gets an
:class:`~pyslet.odata2.importplan.AddressLeaf` with one of five
decisions:

``default``
    the declared default adopted by this entry (a nullable leaf with no
    explicit ``DefaultValue`` defaults to NULL).

``keep``
    the value already present at this point in the batch survives an
    omitted merge leaf.

``null``
    the request explicitly supplied JSON ``null``.

``provided``
    the request supplied a non-null value.

``rejected``
    the leaf cannot be applied.

Each leaf also records the complex type and CSDL namespace that declares
it.  This is what distinguishes two same-named address types with
different ``Region`` defaults::

	change.leaf("ShippingAddress.Region").declared_on
	# "ShippingModel.Address"

	change.leaf("BillingAddress.Region").declared_on
	# "BillingModel.Address"

The :attr:`~pyslet.odata2.importplan.AddressLeaf.source` attribute
records where the effective value came from: ``request``, ``entry N``
(an earlier entry in the same batch), ``model`` (a declared default) or
``store`` (the pre-existing stored value).

Batch-local receipts
--------------------

The preview is incremental.  The first time an entity key is seen, the
current store value is read once (read-only) into a private copy; all
later entries use that copy.  Two consequences are important:

* a merge that only supplies a city sees the city written by the earlier
  create;
* a merge over a create that omitted a leaf sees the create's NULL, not
  an automatic default.  The current store's "entity not found" state is
  never used to invent a default.

Defaults from a later ``PUT`` are never projected backwards into an
earlier receipt.

Inherited declarations
----------------------

Pyslet's CSDL model does not merge a ``BaseType``'s properties into the
derived type's ``Property`` list.  A required leaf declared only on a
base type is therefore absent from ``Entity.data_keys()`` and from the
in-memory tuple, so the current save path can neither write it nor raise
a constraint for it.  The preflight reports the declaration on
:attr:`~pyslet.odata2.importplan.Change.unmet` as an
:class:`~pyslet.odata2.importplan.UnmetDeclaration` with ``problem ==
"inherited"`` and a list of evidence strings.  An address leaf in this
position is also reported as ``rejected``.  ``Change.ok`` may still be
True because the save path would run; ``Change.honoured`` is False to
make the lost requirement explicit.

..	autoclass:: pyslet.odata2.importplan.PreflightResult
	:members:

..	autoclass:: pyslet.odata2.importplan.Change
	:members:

..	autoclass:: pyslet.odata2.importplan.AddressLeaf
	:members:

..	autoclass:: pyslet.odata2.importplan.UnmetDeclaration
	:members:

..	autoclass:: pyslet.odata2.importplan.Rejection
	:members:

..	autofunction:: pyslet.odata2.importplan.preflight_batch
