#! /usr/bin/env python
"""Non-mutating preflight for in-memory OData v2 JSON imports.

The in-memory provider in :py:mod:`pyslet.odata2.memds` applies a batch of
JSON mutations with three distinct semantics:

``POST``
    insert.  A new entity starts from the declared defaults: a property
    that is not supplied takes its CSDL ``DefaultValue``, or NULL when
    it is nullable.  A non-nullable property with no default cannot be
    inserted.

``MERGE``
    update.  Only supplied properties change; every omitted property
    keeps the value the entity had *at that point in the batch*.  No
    default is ever applied on a merge.

``PUT``
    replace.  The entity is rewritten from the declared defaults for
    everything the request does not supply.  This is the existing
    ``InMemoryEntityStore.update_entity(..., merge=False)`` convention
    and is unchanged here.

This module simulates those semantics on a private copy of the values
and returns a :class:`PreflightResult`.  For every leaf of every address
(complex) property it reports one of:

``default``
    the declared default adopted by this entry (for a nullable leaf
    with no explicit ``DefaultValue`` the default is NULL);

``keep``
    the value already present at this point in the batch survives an
    omitted merge leaf;

``null``
    the request explicitly supplied JSON ``null``;

``provided``
    the request supplied a non-null value;

``rejected``
    the leaf cannot be applied (explicit null on a non-nullable leaf,
    an invalid value, or a required declaration the model/persistence
    path cannot honour).

Each leaf records the declaring complex type and its CSDL namespace, so
two identically-named address types, e.g. ``Contoso.Shipping.Address``
and ``Contoso.Billing.Address``, can always be told apart even when
their leaves share names and only their defaults differ.

Batch-local receipts
--------------------

The simulation is incremental.  The first time an entity key is seen the
current store value is read, read-only, into a private shadow; all
subsequent entries use that shadow.  As a result:

* a merge that only supplies a city sees the city written by an earlier
  create in the same batch;
* an omitted leaf after such a create is reported as ``keep`` with the
  earlier create's effective value, which may be NULL.  The current
  store's "entity missing" state is *not* treated as an automatic
  default;
* a later full replace's defaults are never projected backwards into an
  earlier receipt.

The call never invokes ``insert_entity``, ``update_entity`` or any
mutating value method on the model.  :attr:`PreflightResult.store_changed`
and :attr:`PreflightResult.model_changed` are therefore always False.

Inherited declarations
----------------------

Pyslet's CSDL model does not merge a ``BaseType``'s properties into the
derived type's ``Property`` list.  If a required leaf is declared only on
a base type then it is absent from ``Entity.data_keys()`` and from the
tuple written by :class:`~pyslet.odata2.memds.InMemoryEntityStore`, so the
current save path can neither write it nor validate it.  The preflight
reports such a leaf as ``rejected`` with an :class:`UnmetDeclaration`
whose :attr:`UnmetDeclaration.evidence` explains exactly why.  Required
inherited entity properties are reported the same way, without a leaf
decision, because they are not part of an address block.

The API is :func:`preflight_batch` plus the result classes.  Entries are
plain parsed JSON objects (python ``dict`` instances); no JSON text is
parsed and no network or database access is performed.
"""

import json

from . import csdl as edm

#: the supported mutation verbs
POST = 'POST'
MERGE = 'MERGE'
PUT = 'PUT'

#: per-leaf decisions
DEFAULT = 'default'
KEEP = 'keep'
NULL = 'null'
PROVIDED = 'provided'
REJECTED = 'rejected'

#: provenance labels for :attr:`AddressLeaf.source`
SOURCE_REQUEST = 'request'
SOURCE_MODEL = 'model'
SOURCE_STORE = 'store'


class AddressLeaf(object):

    """The preflight decision for one leaf of one address block.

    :attr:`path` is the full path, e.g. ``"ShippingAddress.City"``.
    :attr:`decision` is one of :data:`DEFAULT`, :data:`KEEP`,
    :data:`NULL`, :data:`PROVIDED` or :data:`REJECTED`.

    :attr:`value` is the effective value after this entry, or ``None``
    when the leaf is NULL or rejected.  :attr:`baseline` is the value
    the entity had *before* this entry, which lets a caller see exactly
    what a merge kept.

    :attr:`source` is the provenance of the effective value:
    ``"request"`` (this entry supplied it), ``"entry N"`` (it was
    written by earlier entry *N* in the batch), ``"model"`` (a declared
    default) or ``"store"`` (the pre-existing stored value).

    :attr:`declaration` is the leaf's declared name (e.g. ``"Region"``),
    :attr:`declared_on` the fully-qualified complex type that declares
    it, and :attr:`namespace` that type's CSDL namespace.  These are set
    for every leaf, not just inherited ones.

    :attr:`explicit` is True when a ``NULL`` decision came from JSON
    ``null`` in the request, and False when it is the implicit NULL a
    new entity gets for a leaf missing from a supplied block.

    :attr:`honoured` is False only when the leaf's declared requirement
    cannot be met by the current model/save path (the inherited case).
    Such a leaf is reported as ``rejected`` but does not, on its own,
    make the entry unrunnable; the entry's :attr:`Change.unmet` carries
    the evidence.
    """

    def __init__(self, path, decision, value=None, reason=None,
                 source=None, declaration=None, declared_on=None,
                 namespace=None, baseline=None, inherited=False,
                 type_name=None, block_type=None, explicit=False,
                 honoured=True):
        self.path = path
        self.decision = decision
        self.value = value
        self.reason = reason
        self.source = source
        self.declaration = declaration
        self.declared_on = declared_on
        self.namespace = namespace
        self.baseline = baseline
        self.inherited = inherited
        #: the leaf's declared CSDL type, e.g. ``"Edm.Int32"``
        self.type_name = type_name
        #: the address block's declared CSDL type
        self.block_type = block_type
        #: True for an explicit JSON null, False for an implicit NULL
        self.explicit = explicit
        #: False when the declaration cannot be honoured by the save path
        self.honoured = honoured

    def to_dict(self):
        return {
            'path': self.path,
            'decision': self.decision,
            'value': self.value,
            'reason': self.reason,
            'source': self.source,
            'declaration': self.declaration,
            'declared_on': self.declared_on,
            'namespace': self.namespace,
            'baseline': self.baseline,
            'inherited': self.inherited,
            'type_name': self.type_name,
            'block_type': self.block_type,
            'explicit': self.explicit,
            'honoured': self.honoured}

    def __repr__(self):
        suffix = "" if self.value is None else "=%r" % (self.value,)
        return "<AddressLeaf %s %s%s>" % (self.path, self.decision, suffix)


class Rejection(object):

    """A structural reason why an entry cannot be applied."""

    def __init__(self, code, path, reason):
        self.code = code
        self.path = path
        self.reason = reason

    def to_dict(self):
        return {'code': self.code, 'path': self.path, 'reason': self.reason}

    def __repr__(self):
        return "<Rejection %s %s: %s>" % (
            self.code, self.path, self.reason)


class UnmetDeclaration(object):

    """Evidence for a required declaration that cannot be honoured.

    :attr:`property_path` is the full path (e.g.
    ``"ShippingAddress.Country"``); :attr:`declared_on` is the
    fully-qualified type that declares the leaf; :attr:`entity_type` is
    the concrete type being saved; :attr:`problem` is ``"inherited"``
    when the declaration sits on a ``BaseType`` that the derived type
    does not expose, or ``"no-default"`` when the leaf is simply
    non-nullable without a default (or non-nullable and omitted by an
    insert/replace).

    :attr:`evidence` is a list of strings that can be shown directly.
    """

    def __init__(self, property_path, declared_on, entity_type, problem,
                 evidence):
        self.property_path = property_path
        self.declared_on = declared_on
        self.entity_type = entity_type
        self.problem = problem
        self.evidence = evidence

    def to_dict(self):
        return {
            'property_path': self.property_path,
            'declared_on': self.declared_on,
            'entity_type': self.entity_type,
            'problem': self.problem,
            'evidence': list(self.evidence)}

    def __repr__(self):
        return "<UnmetDeclaration %s on %s>" % (
            self.property_path, self.declared_on)


class Change(object):

    """The preflight of one entry in a batch."""

    def __init__(self, index, key, operation):
        self.index = index
        self.key = key
        self.operation = operation
        self.exists_before = False
        self.exists_after = False
        #: True if this entry can run against the current save path
        self.ok = True
        #: True if every declared requirement can be honoured
        self.honoured = True
        #: ordered :class:`AddressLeaf` decisions for all address leaves
        self.leaves = []
        #: names of the complex properties that were inspected
        self.address_properties = []
        #: effective simple property values after this entry
        self.fields = {}
        #: structural problems that prevent this entry from running
        self.rejections = []
        #: required declarations the current save path cannot honour
        self.unmet = []

    def leaf(self, path):
        """Returns the :class:`AddressLeaf` with *path*, or None."""
        for lf in self.leaves:
            if lf.path == path:
                return lf
        return None

    def leaves_for(self, property_name):
        """Returns the leaves under the named complex property."""
        prefix = property_name + "."
        return [lf for lf in self.leaves if lf.path.startswith(prefix)]

    def decision(self, path):
        """Returns the decision string for *path*, or None."""
        lf = self.leaf(path)
        return None if lf is None else lf.decision

    def to_dict(self):
        return {
            'index': self.index,
            'key': self.key,
            'operation': self.operation,
            'exists_before': self.exists_before,
            'exists_after': self.exists_after,
            'ok': self.ok,
            'honoured': self.honoured,
            'address_properties': list(self.address_properties),
            'fields': self.fields,
            'leaves': [lf.to_dict() for lf in self.leaves],
            'rejections': [r.to_dict() for r in self.rejections],
            'unmet': [u.to_dict() for u in self.unmet]}

    def __repr__(self):
        return "<Change %i %s %r>" % (
            self.index, self.operation, self.key)


class PreflightResult(object):

    """The non-mutating result of :func:`preflight_batch`.

    :attr:`changes` is ordered in batch order.  :attr:`ok` is False if
    any entry was rejected.  :attr:`store_changed` and
    :attr:`model_changed` are always False; they exist so callers and
    tests can assert the non-mutating contract directly.
    """

    def __init__(self, entity_set):
        self.entity_set = entity_set
        self.entity_type = entity_set.entityType.get_fqname()
        self.changes = []
        #: True if every entry can run against the current save path
        self.ok = True
        #: True if every declared requirement can be honoured
        self.honoured = True
        self.store_changed = False
        self.model_changed = False

    def to_dict(self):
        return {
            'entity_type': self.entity_type,
            'ok': self.ok,
            'honoured': self.honoured,
            'store_changed': self.store_changed,
            'model_changed': self.model_changed,
            'changes': [c.to_dict() for c in self.changes]}

    def summary(self):
        """Returns a compact, line-oriented human-readable report."""
        lines = ["Preflight for %s (%i entr%s), ok=%s, honoured=%s" % (
            self.entity_type, len(self.changes),
            "y" if len(self.changes) == 1 else "ies",
            "yes" if self.ok else "no",
            "yes" if self.honoured else "no")]
        for c in self.changes:
            lines.append("%i. %s %r exists %s -> %s%s" % (
                c.index, c.operation, c.key,
                "yes" if c.exists_before else "no",
                "yes" if c.exists_after else "no",
                "" if c.ok else "  UNRUNNABLE"))
            for lf in c.leaves:
                lines.append("   %s: %s%s [%s] (%s)" % (
                    lf.path, lf.decision,
                    "" if lf.value is None else "=%r" % (lf.value,),
                    lf.declared_on, lf.reason))
            for u in c.unmet:
                lines.append("   unmet %s on %s: %s" % (
                    u.property_path, u.declared_on,
                    "; ".join(u.evidence)))
            for r in c.rejections:
                lines.append("   reject %s: %s" % (r.path, r.reason))
        return "\n".join(lines)

    def __repr__(self):
        return "<PreflightResult %s %i changes ok=%s>" % (
            self.entity_type, len(self.changes), self.ok)


# ---------------------------------------------------------------------------
# model introspection
# ---------------------------------------------------------------------------

def _type_scope(type_def):
    """Returns a name-table scope in which *type_def*'s BaseType can be
    resolved, or None if there isn't one."""
    schema = type_def.find_parent(edm.Schema)
    if schema is None:
        return None
    parent = schema.parent
    if isinstance(parent, edm.NameTableMixin):
        return parent
    # A bare Schema: its own declarations are in its nameTable.
    return schema


class _TypeInfo(object):

    """Read-only view of a complex or entity type and its base types."""

    def __init__(self, type_def, _seen=None):
        self.type_def = type_def
        self.fqname = type_def.get_fqname()
        schema = type_def.find_parent(edm.Schema)
        self.namespace = schema.name if schema is not None else None
        self.properties = list(type_def.Property)
        self.by_name = {}
        for p in self.properties:
            self.by_name[p.name] = p
        self.navigation = set(
            np.name for np in getattr(type_def, 'NavigationProperty', ()))
        self.base = None
        self.base_name = getattr(type_def, 'baseType', None)
        if self.base_name:
            scope = _type_scope(type_def)
            candidate = None
            if scope is not None:
                try:
                    candidate = scope[self.base_name]
                except KeyError:
                    candidate = None
            if isinstance(candidate, edm.Type):
                seen = [] if _seen is None else _seen
                if candidate is not type_def and \
                        all(candidate is not t for t in seen):
                    seen = seen + [candidate]
                    self.base = _TypeInfo(candidate, seen)

    def property_chain(self):
        """Yields ``(property, declaring _TypeInfo, inherited)``,
        most-derived declaration first, without duplicates.

        *inherited* is True when the declaration comes from a base type
        rather than from this type itself."""
        seen = set()
        info = self
        while info is not None:
            inherited = info is not self
            for p in info.properties:
                if p.name not in seen:
                    seen.add(p.name)
                    yield p, info, inherited
            info = info.base

    def inherited_properties(self):
        """Yields ``(property, declaring _TypeInfo)`` for properties
        declared only on base types."""
        for p, info, inherited in self.property_chain():
            if inherited:
                yield p, info

    def inherited_names(self):
        return [p.name for p, info in self.inherited_properties()]


def _coerce(property_def, value):
    """Coerces a JSON value exactly as the current save path does."""
    from . import core as odata
    v = property_def()
    if value is None:
        v.set_from_value(None)
    else:
        odata.simple_value_from_json(v, value)
    return v.value


def _leaf_properties(type_info):
    """Yields ``(relative_path, property, declaring_info, inherited,
    owner_info)`` for every simple leaf under *type_info*, recursing
    into nested complex types.

    *inherited* is True when the leaf is declared only on a base type
    of *owner_info* (the type whose ``Property`` list directly contains
    it)."""
    for p, info, inherited in type_info.property_chain():
        if p.simpleTypeCode is not None:
            yield p.name, p, info, inherited, type_info
        elif p.complexType is not None:
            child = _TypeInfo(p.complexType)
            for sub_path, sp, sinfo, sub_inherited, sub_owner in \
                    _leaf_properties(child):
                yield (p.name + "." + sub_path, sp, sinfo,
                       inherited or sub_inherited, sub_owner)


def _default_value(property_def):
    """Returns ``(ok, value, reason)`` for an omitted leaf."""
    if property_def.defaultValue is not None:
        try:
            return (True, _coerce(property_def, property_def.defaultValue),
                    "declared DefaultValue adopted")
        except (TypeError, ValueError) as e:
            return False, None, "invalid DefaultValue: %s" % (e,)
    if property_def.nullable:
        return True, None, "nullable leaf, default is NULL"
    return False, None, "non-nullable leaf with no DefaultValue"


def _key_names(type_info):
    key = getattr(type_info.type_def, 'Key', None)
    if key is None:
        return set()
    return set(pr.name for pr in key.PropertyRef)


# ---------------------------------------------------------------------------
# private mutable shadow
# ---------------------------------------------------------------------------

class _ComplexState(object):

    def __init__(self):
        self.values = {}

    def copy(self):
        other = _ComplexState()
        for k, v in self.values.items():
            other.values[k] = v.copy() if isinstance(v, _ComplexState) else v
        return other


class _Shadow(object):
    """The batch's private copy of one entity."""

    def __init__(self, key, exists, type_info, seeded=False):
        self.key = key
        self.exists = exists
        self.type_info = type_info
        self.fields = {}
        #: leaf path -> batch entry index that wrote it (None = store)
        self.origin = {}
        self.seeded = seeded

    def copy(self):
        other = _Shadow(self.key, self.exists, self.type_info, self.seeded)
        for k, v in self.fields.items():
            other.fields[k] = v.copy() if isinstance(v, _ComplexState) else v
        other.origin = dict(self.origin)
        return other

    def origin_of(self, path):
        if path not in self.origin:
            return SOURCE_STORE if self.seeded else SOURCE_MODEL
        index = self.origin[path]
        if index is None:
            return SOURCE_STORE
        return "entry %i" % index


def _complex_from_value(value):
    state = _ComplexState()
    for name, child in value.iteritems():
        if isinstance(child, edm.Complex):
            state.values[name] = _complex_from_value(child)
        else:
            state.values[name] = child.value
    return state


def _seed_from_store(entity_set, key, type_info):
    """Reads *key* into a shadow without mutating anything.

    Returns ``None`` if the key is not present."""
    try:
        with entity_set.open() as collection:
            entity = collection[key]
    except (KeyError, edm.NonExistentEntity):
        return None
    shadow = _Shadow(key, True, type_info, seeded=True)
    for name, value in entity.data_items():
        if isinstance(value, edm.Complex):
            shadow.fields[name] = _complex_from_value(value)
        else:
            shadow.fields[name] = value.value
    # mark store provenance for every visible address leaf
    for prop, declaring_info, inherited in type_info.property_chain():
        if prop.complexType is None:
            continue
        ct_info = _TypeInfo(prop.complexType)
        for path, leaf_def, info, leaf_inherited, owner in \
                _leaf_properties(ct_info):
            if not leaf_inherited:
                shadow.origin[prop.name + "." + path] = None
    return shadow


# ---------------------------------------------------------------------------
# entry parsing
# ---------------------------------------------------------------------------

_MISSING = object()


def _resolve_entry(entry):
    """Returns ``(operation, obj, key_override)`` for a batch entry."""
    if not isinstance(entry, dict):
        raise ValueError("entry is not a JSON object: %r" % (entry,))
    operation = entry.get('operation', entry.get('op', entry.get('method')))
    if operation is None:
        raise ValueError("entry has no operation: %r" % (entry,))
    operation = str(operation).upper()
    if operation == 'PATCH':
        operation = MERGE
    if operation not in (POST, MERGE, PUT):
        raise ValueError("unsupported operation: %r" % (operation,))
    key_override = entry.get('key', _MISSING)
    if 'body' in entry:
        obj = entry['body']
    elif 'data' in entry:
        obj = entry['data']
    else:
        obj = dict((k, v) for k, v in entry.items()
                   if k not in ('operation', 'op', 'method', 'key'))
    if not isinstance(obj, dict):
        raise ValueError("entry body is not a JSON object: %r" % (obj,))
    return operation, obj, key_override


def _key_of(entity_set, obj, key_override):
    """Returns ``(key, rejection)`` for an entry."""
    if key_override is not _MISSING:
        raw_values = key_override if isinstance(key_override, (tuple, list)) \
            else (key_override,)
        if len(raw_values) != len(entity_set.keys):
            return None, Rejection(
                'bad-key', 'key',
                "key %r does not match the %i-part entity key" % (
                    key_override, len(entity_set.keys)))
        values = []
        for name, value in zip(entity_set.keys, raw_values):
            try:
                values.append(_coerce(entity_set.entityType[name], value))
            except (TypeError, ValueError) as e:
                return None, Rejection(
                    'bad-key', name, "invalid key value: %s" % (e,))
        return (values[0] if len(values) == 1 else tuple(values)), None
    values = []
    for name in entity_set.keys:
        if name in obj:
            raw = obj[name]
        elif len(entity_set.keys) == 1 and '' in obj:
            raw = obj['']
        else:
            return None, Rejection(
                'missing-key', name,
                "key property %s is missing from the entry" % name)
        try:
            values.append(_coerce(entity_set.entityType[name], raw))
        except (TypeError, ValueError) as e:
            return None, Rejection(
                'bad-key', name,
                "key property %s has an invalid value: %s" % (name, e))
    return (values[0] if len(values) == 1 else tuple(values)), None


def _known_names(type_info):
    known = set(type_info.by_name) | type_info.navigation
    known.add('__metadata')
    known.update(type_info.inherited_names())
    return known


# ---------------------------------------------------------------------------
# decisions
# ---------------------------------------------------------------------------

def _make_leaf(change, prop_name, path, leaf_def, declaring_info,
               inherited, decision, value, reason, source, baseline,
               block_type, explicit=False, honoured=True):
    change.leaves.append(AddressLeaf(
        prop_name + "." + path, decision, value, reason, source,
        leaf_def.name, declaring_info.fqname, declaring_info.namespace,
        baseline, inherited, leaf_def.type, block_type, explicit,
        honoured))


def _reject_leaf(change, prop_name, path, leaf_def, declaring_info,
                 inherited, reason, baseline, block_type,
                 code='rejected'):
    _make_leaf(change, prop_name, path, leaf_def, declaring_info, inherited,
               REJECTED, None, reason, SOURCE_REQUEST, baseline,
               block_type)
    change.rejections.append(Rejection(
        code, prop_name + "." + path, reason))
    change.ok = False


def _inherited_evidence(change, prop_name, path, leaf_def, declaring_info,
                        block_info, operation, supplied):
    """Records a required inherited leaf that cannot be honoured.

    The declaration is evidence rather than an ordinary validation
    failure: the current save path will happily drop the leaf, so it is
    important that the receipt says so explicitly instead of pretending
    the value was stored."""
    full_path = prop_name + "." + path
    evidence = [
        "%s is declared with Nullable=\"false\" on %s" % (
            leaf_def.name, declaring_info.fqname),
        "%s is a BaseType of %s but %s.Property does not list %s" % (
            declaring_info.fqname, block_info.fqname, block_info.fqname,
            leaf_def.name),
        "%s.data_keys() therefore never visits the leaf" % (
            block_info.fqname,),
        "the in-memory insert/update tuple has no slot for %s, so the "
        "current save path cannot write it or raise a constraint for it" % (
            leaf_def.name,)]
    if supplied:
        evidence.append(
            "this %s supplies a value but the current save path has no "
            "storage slot for it and would silently drop it" % operation)
    else:
        evidence.append(
            "this %s omits the required leaf, so no later write can "
            "supply it" % operation)
    change.unmet.append(UnmetDeclaration(
        full_path, declaring_info.fqname, change.entity_type,
        'inherited', evidence))
    change.honoured = False
    _make_leaf(change, prop_name, path, leaf_def, declaring_info, True,
               REJECTED, None,
               "required leaf is only declared on the BaseType; the "
               "current save path would silently drop it",
               SOURCE_MODEL, None, block_info.fqname,
               explicit=False, honoured=False)


def _current_leaf(state, path):
    if not isinstance(state, _ComplexState):
        return None
    parts = path.split(".")
    node = state
    for part in parts[:-1]:
        node = node.values.get(part)
        if not isinstance(node, _ComplexState):
            return None
    return node.values.get(parts[-1])


def _nested_value(obj, path):
    parts = path.split(".")
    node = obj
    for part in parts:
        if not isinstance(node, dict) or part not in node:
            return False, None
        node = node[part]
    return True, node


def _set_nested(state, path, value):
    parts = path.split(".")
    node = state
    for part in parts[:-1]:
        child = node.values.get(part)
        if not isinstance(child, _ComplexState):
            child = _ComplexState()
            node.values[part] = child
        node = child
    node.values[parts[-1]] = value


def _apply_address_block(change, shadow, prop_def, supplied, operation):
    """Decides every leaf of one complex property and updates *shadow*.

    The rules mirror the raw in-memory save path, which selects whole
    properties, not leaves:

    * a wholly omitted block is unselected, so ``add_entity`` fills it
      from the declared defaults (POST/PUT) or ``update_entity`` leaves
      it untouched (MERGE);
    * a supplied block is selected, so every leaf present in the object
      is written.  A leaf missing from a POST'd block is NULL on the new
      entity; a leaf missing from a MERGE'd/PUT'd block keeps the value
      the entity already had.
    """
    prop_name = prop_def.name
    change.address_properties.append(prop_name)
    block_type = prop_def.type
    ct_info = _TypeInfo(prop_def.complexType)
    block_omitted = supplied is _MISSING
    block_null = supplied is None
    if not block_omitted and not block_null and \
            not isinstance(supplied, dict):
        change.ok = False
        change.rejections.append(Rejection(
            'bad-complex', prop_name,
            "%s must be a JSON object or null, got %r" % (
                prop_name, supplied)))
        return
    if block_null and not prop_def.nullable:
        change.ok = False
        change.rejections.append(Rejection(
            'null-not-allowed', prop_name,
            "%s is not nullable and cannot be set to null" % prop_name))
    supplied_dict = supplied if isinstance(supplied, dict) else {}

    current = shadow.fields.get(prop_name)
    if not isinstance(current, _ComplexState):
        current = _ComplexState()

    whole_default = block_omitted and operation in (POST, PUT)
    if whole_default or block_null:
        # unselected block: insert/replace uses the default tuple;
        # explicit null selects an all-NULL block
        state = _ComplexState()
    else:
        # a supplied block starts from the entity's current values
        state = current.copy()

    for path, leaf_def, declaring_info, inherited, owner in \
            _leaf_properties(ct_info):
        baseline = _current_leaf(current, path)
        present, json_value = _nested_value(supplied_dict, path)
        if inherited and not leaf_def.nullable:
            _inherited_evidence(change, prop_name, path, leaf_def,
                                declaring_info, ct_info, operation, present)
            continue
        if block_omitted and operation == MERGE:
            _make_leaf(
                change, prop_name, path, leaf_def, declaring_info, inherited,
                KEEP, baseline,
                "whole block omitted; merge keeps the current value",
                shadow.origin_of(prop_name + "." + path), baseline,
                block_type)
            _set_nested(state, path, baseline)
            continue
        if block_null:
            # an explicit all-NULL block writes NULL leaves; a
            # non-nullable leaf is also called out as a rejection.
            _make_leaf(
                change, prop_name, path, leaf_def, declaring_info,
                inherited, NULL, None,
                "whole block set to null in the request",
                SOURCE_REQUEST, baseline, block_type, explicit=True)
            _set_nested(state, path, None)
            if not leaf_def.nullable:
                change.ok = False
                change.rejections.append(Rejection(
                    'null-not-allowed', prop_name + "." + path,
                    "%s is not nullable but the whole block was set to "
                    "null" % leaf_def.name))
            continue
        if present:
            if json_value is None:
                if leaf_def.nullable:
                    _make_leaf(
                        change, prop_name, path, leaf_def, declaring_info,
                        inherited, NULL, None,
                        "explicit JSON null in the request",
                        SOURCE_REQUEST, baseline, block_type,
                        explicit=True)
                    _set_nested(state, path, None)
                else:
                    _reject_leaf(
                        change, prop_name, path, leaf_def, declaring_info,
                        inherited,
                        "explicit JSON null but %s is not nullable" % (
                            leaf_def.name), baseline, block_type,
                        'null-not-allowed')
                continue
            try:
                value = _coerce(leaf_def, json_value)
            except (TypeError, ValueError) as e:
                _reject_leaf(
                    change, prop_name, path, leaf_def, declaring_info,
                    inherited, "invalid value: %s" % (e,), baseline,
                    block_type, 'bad-value')
                continue
            _make_leaf(
                change, prop_name, path, leaf_def, declaring_info, inherited,
                PROVIDED, value, "value supplied by this entry",
                SOURCE_REQUEST, baseline, block_type)
            _set_nested(state, path, value)
            shadow.origin[prop_name + "." + path] = change.index
            continue
        # leaf omitted
        if operation == MERGE:
            _make_leaf(
                change, prop_name, path, leaf_def, declaring_info, inherited,
                KEEP, baseline,
                "block supplied but leaf omitted; merge keeps the current "
                "value", shadow.origin_of(prop_name + "." + path), baseline,
                block_type)
            _set_nested(state, path, baseline)
            continue
        if operation == PUT and not whole_default:
            _make_leaf(
                change, prop_name, path, leaf_def, declaring_info, inherited,
                KEEP, baseline,
                "block supplied but leaf omitted; the selected block keeps "
                "the entity's current value",
                shadow.origin_of(prop_name + "." + path), baseline,
                block_type)
            _set_nested(state, path, baseline)
            continue
        if whole_default:
            # unselected block: declared defaults
            ok, value, reason = _default_value(leaf_def)
            if not ok:
                change.ok = False
                change.honoured = False
                change.unmet.append(UnmetDeclaration(
                    prop_name + "." + path, declaring_info.fqname,
                    change.entity_type, 'no-default',
                    ["%s is declared Nullable=\"false\" with no DefaultValue" %
                     leaf_def.name,
                     "the %s omits the block, so the current save path "
                     "raises ConstraintError" % (
                         "insert" if operation == POST else "replace")]))
                _reject_leaf(
                    change, prop_name, path, leaf_def, declaring_info,
                    inherited, reason, baseline, block_type, 'no-default')
                continue
            _make_leaf(
                change, prop_name, path, leaf_def, declaring_info, inherited,
                DEFAULT, value, "%s: %s" % (
                    "insert" if operation == POST else "replace", reason),
                SOURCE_MODEL, baseline, block_type)
            _set_nested(state, path, value)
            shadow.origin[prop_name + "." + path] = change.index
            continue
        # POST with a supplied block: the block is selected as a whole,
        # so missing leaves are not filled from their declared defaults;
        # they keep the new entity's initial NULL.  A nullable leaf is
        # therefore at its effective default, but a non-nullable leaf
        # ends up NULL even when the model declares a default, which the
        # current save path cannot honour.
        if operation == POST:
            if leaf_def.nullable:
                _make_leaf(
                    change, prop_name, path, leaf_def, declaring_info,
                    inherited, DEFAULT, None,
                    "block supplied but leaf omitted; a new entity "
                    "initialises the nullable leaf to NULL",
                    SOURCE_MODEL, baseline, block_type)
                _set_nested(state, path, None)
                shadow.origin[prop_name + "." + path] = change.index
            else:
                change.honoured = False
                change.unmet.append(UnmetDeclaration(
                    prop_name + "." + path, declaring_info.fqname,
                    change.entity_type, 'no-default',
                    ["%s is declared Nullable=\"false\"%s" % (
                        leaf_def.name,
                        " with DefaultValue=%r" % leaf_def.defaultValue
                        if leaf_def.defaultValue is not None else
                        " with no DefaultValue"),
                     "the insert supplies the %s block, so the whole "
                     "complex value is selected and its declared defaults "
                     "are bypassed" % prop_name,
                     "the in-memory insert tuple takes each leaf's current "
                     "value, which is NULL for the omitted leaf, so the "
                     "current save path writes NULL and neither applies "
                     "the default nor raises a constraint"]))
                _make_leaf(
                    change, prop_name, path, leaf_def, declaring_info,
                    inherited, REJECTED, None,
                    "required leaf omitted from a supplied block; the "
                    "current save path would write NULL",
                    SOURCE_MODEL, baseline, block_type,
                    honoured=False)
            continue
        # POST is handled above; PUT with a supplied block keeps the
        # entity's current value for omitted leaves.
        _make_leaf(
            change, prop_name, path, leaf_def, declaring_info, inherited,
            KEEP, baseline,
            "block supplied but leaf omitted; the selected block keeps "
            "the entity's current value",
            shadow.origin_of(prop_name + "." + path), baseline,
            block_type)
        _set_nested(state, path, baseline)
    shadow.fields[prop_name] = state


def _apply_simple_fields(change, shadow, type_info, obj, operation):
    for prop, declaring_info, inherited in type_info.property_chain():
        if prop.complexType is not None:
            continue
        name = prop.name
        if inherited:
            # reported by _report_inherited_entity_properties; not stored
            continue
        if name in obj:
            raw = obj[name]
            if raw is None:
                if not prop.nullable:
                    change.ok = False
                    change.rejections.append(Rejection(
                        'null-not-allowed', name,
                        "%s is not nullable and cannot be set to null" %
                        name))
                else:
                    shadow.fields[name] = None
                continue
            try:
                value = _coerce(prop, raw)
            except (TypeError, ValueError) as e:
                change.ok = False
                change.rejections.append(Rejection(
                    'bad-value', name,
                    "invalid value for %s: %s" % (name, e)))
                continue
            shadow.fields[name] = value
            continue
        if operation == MERGE:
            continue
        ok, value, reason = _default_value(prop)
        if not ok:
            change.ok = False
            change.honoured = False
            change.unmet.append(UnmetDeclaration(
                name, declaring_info.fqname, type_info.fqname,
                'no-default',
                ["%s is declared Nullable=\"false\" with no DefaultValue" %
                 name,
                 "the %s omits it, so the current save path raises "
                 "ConstraintError" % (
                     "insert" if operation == POST else "replace")]))
            change.rejections.append(Rejection(
                'no-default', name, reason))
            continue
        shadow.fields[name] = value


def _report_inherited_entity_properties(change, type_info):
    """Adds evidence for required properties declared only on a base
    type of the entity (outside any address block)."""
    for prop, declaring_info in type_info.inherited_properties():
        if prop.simpleTypeCode is None or prop.nullable:
            continue
        evidence = [
            "%s is declared with Nullable=\"false\" on %s" % (
                prop.name, declaring_info.fqname),
            "%s is a BaseType of %s but %s.Property does not list %s" % (
                declaring_info.fqname, type_info.fqname,
                type_info.fqname, prop.name),
            "%s.data_keys() therefore never visits %s" % (
                type_info.fqname, prop.name),
            "the in-memory insert/update tuple has no slot for %s, so the "
            "current save path cannot write it or raise a constraint for "
            "it" % (prop.name,)]
        change.unmet.append(UnmetDeclaration(
            prop.name, declaring_info.fqname, type_info.fqname,
            'inherited', evidence))
        change.honoured = False


def _set_key_value(shadow, type_info, name, key):
    keys = [pr.name for pr in type_info.type_def.Key.PropertyRef]
    if isinstance(key, tuple):
        try:
            value = key[keys.index(name)]
        except (ValueError, IndexError):
            value = key
    else:
        value = key
    shadow.fields[name] = value


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------

def preflight_batch(entity_set, entries, address_properties=None):
    """Preflights *entries* against *entity_set* without writing.

    entity_set
        An in-memory :class:`~pyslet.odata2.csdl.EntitySet`, normally
        bound to an :class:`~pyslet.odata2.memds.InMemoryEntityContainer`.

    entries
        An iterable of JSON objects (python ``dict``), or a single JSON
        document (``str``/``bytes``) containing a list of such objects.
        Each entry has an operation (``operation``/``op``/``method``;
        ``PATCH`` is treated as ``MERGE``) and a body, either nested
        under ``body``/``data`` or inline.

    address_properties
        Names of the complex properties to report.  ``None`` (the
        default) reports every complex property declared on the entity
        type, including inherited ones.  A string is accepted as a
        single name.

    Returns a :class:`PreflightResult`.  The store and the model are
    only read.  The result's ``store_changed`` and ``model_changed``
    attributes are always False.
    """
    if isinstance(address_properties, str):
        address_properties = (address_properties,)
    if isinstance(entries, (str, bytes)):
        entries = json.loads(entries)
    type_info = _TypeInfo(entity_set.entityType)
    chain = list(type_info.property_chain())
    if address_properties is None:
        address_names = [p.name for p, info, inherited in chain
                         if p.complexType is not None]
    else:
        by_name = dict((p.name, p) for p, info, inherited in chain)
        address_names = []
        for name in address_properties:
            prop = by_name.get(name, None)
            if prop is not None and prop.complexType is not None:
                address_names.append(name)
    by_name = dict((p.name, p) for p, info, inherited in chain)
    result = PreflightResult(entity_set)
    alive = {}

    def get_shadow(key):
        shadow = alive.get(key, None)
        if shadow is None:
            shadow = _seed_from_store(entity_set, key, type_info)
            if shadow is None:
                shadow = _Shadow(key, False, type_info)
            alive[key] = shadow
        return shadow

    for index, entry in enumerate(entries):
        try:
            operation, obj, key_override = _resolve_entry(entry)
        except ValueError as e:
            change = Change(index, None, "UNKNOWN")
            change.ok = False
            change.rejections.append(Rejection('bad-entry', '', str(e)))
            result.changes.append(change)
            result.ok = False
            continue
        key, key_error = _key_of(entity_set, obj, key_override)
        change = Change(index, key, operation)
        change.entity_type = type_info.fqname
        result.changes.append(change)
        if key_error is not None:
            change.ok = False
            change.rejections.append(key_error)
            result.ok = False
            continue
        known = _known_names(type_info)
        for name in obj:
            if name not in known:
                change.ok = False
                change.rejections.append(Rejection(
                    'unknown-property', name,
                    "%s has no property %s" % (type_info.fqname, name)))
        shadow = get_shadow(key)
        change.exists_before = shadow.exists
        if operation == POST:
            if shadow.exists:
                change.ok = False
                change.rejections.append(Rejection(
                    'exists', str(key),
                    "POST targets key %r which already exists" % (key,)))
                result.ok = False
                continue
            new_shadow = _Shadow(key, True, type_info)
            for name in entity_set.keys:
                _set_key_value(new_shadow, type_info, name, key)
            shadow = new_shadow
        else:
            if not shadow.exists:
                change.ok = False
                change.rejections.append(Rejection(
                    'missing', str(key),
                    "%s targets key %r which does not exist and was not "
                    "created by this batch" % (operation, key)))
                result.ok = False
                continue
            shadow = shadow.copy()
        _report_inherited_entity_properties(change, type_info)
        for name in address_names:
            prop = by_name[name]
            supplied = obj.get(name, _MISSING)
            _apply_address_block(change, shadow, prop, supplied, operation)
        _apply_simple_fields(change, shadow, type_info, obj, operation)
        if change.ok:
            # Only a runnable entry affects later receipts.  A rejected
            # entry leaves the batch's view of the entity untouched, so
            # a later entry sees exactly what a real import would.
            alive[key] = shadow
        # Expose effective simple values, including merged ones.
        for p, info, inherited in chain:
            if p.complexType is None and not inherited:
                change.fields[p.name] = shadow.fields.get(p.name, None)
        change.exists_after = shadow.exists and change.ok
        if not change.ok:
            result.ok = False
        if not change.honoured:
            result.honoured = False
    return result


#: convenience alias
preflight = preflight_batch
