#! /usr/bin/env python
"""Leaf-level merge with optimistic receipts.

This module implements *leaf level* optimistic concurrency control on top
of the existing entity-level OData update machinery.  A client reads an
entity and obtains a *receipt*: for every leaf (a simple property,
including simple properties nested inside complex properties) the receipt
records the monotonically increasing version of that leaf at the time it
was read, together with the identity of the entity *instance* and an
entity *generation*.

When the client later submits a merge it sends only the leaves it wants to
change together with their new values.  Leaves that are not mentioned are
left untouched.  An explicit JSON ``null`` is distinct from a leaf that is
simply absent from the request.

A leaf may be updated only while the receipt still matches the current
state of that leaf.  Updates to unrelated leaves therefore never conflict.
Resending a request whose effects are already present is reported as
already applied without writing anything again.
"""

import base64
import decimal
import hashlib
import json
import uuid

from . import core
from . import csdl as edm
from .. import iso8601 as iso
from ..py2 import to_text


#: the prefix used to recognise a leaf receipt encoded as an ETag
RECEIPT_PREFIX = "LM1"

#: returned by a merge when at least one leaf was written
MERGE_APPLIED = "applied"

#: returned by a merge when nothing needed to be written because the
#: request had already been applied
MERGE_ALREADY_APPLIED = "already-applied"


class LeafMergeError(edm.EDMError):

    """Base class for errors raised during leaf level merge."""

    #: the HTTP status code used to report the error
    status_code = 400


class LeafReceiptExpired(LeafMergeError):

    """Raised when a receipt no longer matches the current state.

    When the offending state can be traced to a single leaf its path is
    recorded in :attr:`leaf` (an empty tuple means the entity as a whole is
    out of date, for example following a full replacement)."""

    status_code = 412

    def __init__(self, leaf, message):
        super(LeafReceiptExpired, self).__init__(message)
        #: the path of the leaf that can no longer be updated, or ()
        self.leaf = leaf


class LeafInstanceExpired(LeafMergeError):

    """Raised when a receipt refers to an entity instance that no longer
    exists (for example, because the entity was deleted and recreated with
    the same business key)."""

    status_code = 412

    def __init__(self, key, old_instance, new_instance):
        super(LeafInstanceExpired, self).__init__(
            "Receipt for entity %s instance %s is no longer valid, "
            "current instance is %s" %
            (to_text(key), to_text(old_instance), to_text(new_instance)))
        self.key = key
        self.old_instance = old_instance
        self.new_instance = new_instance


class LeafRequiredError(LeafMergeError):

    """Raised when an attempt is made to set a non-nullable leaf to NULL."""

    status_code = 400

    def __init__(self, leaf):
        super(LeafRequiredError, self).__init__(
            "Leaf %s is not nullable and cannot be set to NULL" %
            "/".join(leaf))
        self.leaf = leaf


class LeafReceipt(object):

    """An opaque receipt describing the leaf versions observed on read."""

    def __init__(self, entity_set_name, key, instance_id, generation,
                 versions):
        #: the name of the entity set
        self.entity_set_name = entity_set_name
        #: the entity key as a python value (or tuple for compound keys)
        self.key = key
        #: the identity of the entity instance
        self.instance_id = instance_id
        #: the entity generation observed on read
        self.generation = generation
        #: mapping of leaf path tuple to the version observed on read
        self.versions = dict(versions)

    def encode(self):
        """Encodes the receipt as a quoted, opaque ETag string."""
        payload = {
            'es': self.entity_set_name,
            'key': _key_to_str(self.key),
            'inst': self.instance_id,
            'gen': self.generation,
            'v': dict(("/".join(path), ver)
                      for path, ver in self.versions.items())
        }
        raw = json.dumps(payload, sort_keys=True).encode('utf-8')
        body = base64.urlsafe_b64encode(raw).decode('ascii')
        return '"%s:%s"' % (RECEIPT_PREFIX, body)

    @staticmethod
    def decode(text):
        """Decodes a receipt previously produced by :meth:`encode`.

        Raises ValueError if *text* is not a leaf receipt."""
        if text is None:
            raise ValueError("No receipt supplied")
        text = text.strip()
        if len(text) < 2 or not (text[0] == text[-1] == '"'):
            raise ValueError("Receipt is not quoted")
        inner = text[1:-1]
        prefix, sep, body = inner.partition(':')
        if not sep or prefix != RECEIPT_PREFIX:
            raise ValueError("Not a leaf receipt")
        raw = base64.urlsafe_b64decode(body.encode('ascii'))
        payload = json.loads(raw.decode('utf-8'))
        versions = dict(
            (tuple(path.split('/')), ver)
            for path, ver in payload['v'].items())
        return LeafReceipt(
            payload['es'], _key_from_str(payload['key']),
            payload['inst'], payload.get('gen', 0), versions)


def _key_to_str(key):
    """Encodes an entity key (which may be a tuple) as a stable string."""
    return json.dumps(_encode_key(key), sort_keys=True)


def _key_from_str(text):
    return _decode_key(json.loads(text))


def _encode_key(key):
    if isinstance(key, tuple):
        return {'t': 'tuple', 'v': [_encode_scalar(x) for x in key]}
    return _encode_scalar(key)


def _decode_key(obj):
    if isinstance(obj, dict) and obj.get('t') == 'tuple':
        return tuple(_decode_scalar(x) for x in obj['v'])
    return _decode_scalar(obj)


def _encode_scalar(value):
    if value is None:
        return {'t': 'null'}
    if isinstance(value, bool):
        return {'t': 'bool', 'v': value}
    if isinstance(value, int):
        return {'t': 'int', 'v': value}
    if isinstance(value, float):
        return {'t': 'float', 'v': value}
    if isinstance(value, decimal.Decimal):
        return {'t': 'dec', 'v': str(value)}
    if isinstance(value, uuid.UUID):
        return {'t': 'guid', 'v': str(value)}
    if isinstance(value, bytes):
        return {'t': 'bin', 'v': base64.b64encode(value).decode('ascii')}
    if isinstance(value, iso.TimePoint):
        return {'t': 'tp', 'v': str(value)}
    if isinstance(value, iso.Time):
        return {'t': 'time', 'v': str(value)}
    return {'t': 'str', 'v': to_text(value)}


def _decode_scalar(obj):
    tag = obj['t']
    if tag == 'null':
        return None
    if tag == 'bool':
        return obj['v']
    if tag == 'int':
        return obj['v']
    if tag == 'float':
        return obj['v']
    if tag == 'dec':
        return decimal.Decimal(obj['v'])
    if tag == 'guid':
        return uuid.UUID(obj['v'])
    if tag == 'bin':
        return base64.b64decode(obj['v'].encode('ascii'))
    if tag == 'tp':
        return iso.TimePoint.from_str(obj['v'])
    if tag == 'time':
        return iso.Time.from_str(obj['v'])
    return obj['v']


def is_receipt(text):
    """Returns True if *text* looks like a leaf receipt."""
    try:
        if text is None:
            return False
        text = text.strip()
        return text.startswith('"%s:' % RECEIPT_PREFIX)
    except AttributeError:
        return False


def iter_leaf_paths(type_def, prefix=()):

    """Yields the path tuple of every simple (leaf) property in *type_def*.

    Simple properties yield a single element path, complex properties are
    recursed into so that their simple properties yield multi-element
    paths."""
    for p_def in type_def.Property:
        path = prefix + (p_def.name,)
        if p_def.complexType is not None:
            for sub_path in iter_leaf_paths(p_def.complexType, path):
                yield sub_path
        else:
            yield path


def resolve_leaf(entity, path):

    """Resolves *path* (a tuple of property names) on *entity*.

    Returns a tuple of the containing :class:`~pyslet.odata2.csdl.TypeInstance`
    and the target :class:`~pyslet.odata2.csdl.SimpleValue`."""
    container = entity
    for name in path[:-1]:
        container = container[name]
    return container, container[path[-1]]


def resolve_leaf_def(entity, path):

    """Resolves the :class:`~pyslet.odata2.csdl.Property` definition of the
    leaf identified by *path*."""
    type_def = entity.type_def
    p_def = None
    for name in path:
        p_def = type_def[name]
        if p_def.complexType is not None:
            type_def = p_def.complexType
    return p_def


def extract_changes(entity, obj):

    """Extracts the leaves explicitly provided in a JSON object.

    The returned mapping uses leaf path tuples as keys and the parsed JSON
    value as values.  An explicit JSON ``null`` is represented by ``None``
    and is therefore distinguishable from a leaf that is simply absent from
    *obj*."""
    changes = {}
    if not isinstance(obj, dict):
        raise core.InvalidData("MERGE body must be a JSON object")
    for p_def in entity.type_def.Property:
        name = p_def.name
        if name not in obj:
            continue
        json_value = obj[name]
        if p_def.complexType is not None:
            if json_value is None:
                # setting a whole complex to null clears every leaf
                for leaf in iter_leaf_paths(p_def.complexType, (name,)):
                    changes[leaf] = None
            else:
                _extract_complex_changes(p_def.complexType, (name,),
                                         json_value, changes)
        else:
            changes[(name,)] = json_value
    return changes


def _extract_complex_changes(type_def, prefix, obj, changes):
    if not isinstance(obj, dict):
        raise core.InvalidData(
            "Expected JSON object for complex property %s" % "/".join(prefix))
    for p_def in type_def.Property:
        name = p_def.name
        if name not in obj:
            continue
        path = prefix + (name,)
        json_value = obj[name]
        if p_def.complexType is not None:
            if json_value is None:
                for leaf in iter_leaf_paths(p_def.complexType, path):
                    changes[leaf] = None
            else:
                _extract_complex_changes(p_def.complexType, path,
                                         json_value, changes)
        else:
            changes[path] = json_value


def check_required_leaves(entity, changes):

    """Raises :class:`LeafRequiredError` if any changed leaf is being set to
    NULL despite being non-nullable.

    The check is performed before any data is written."""
    for path, json_value in changes.items():
        if json_value is not None:
            continue
        p_def = resolve_leaf_def(entity, path)
        if not p_def.nullable:
            raise LeafRequiredError(path)


def apply_changes(entity, changes):

    """Applies *changes* to a fully loaded *entity*.

    The entity must have been freshly read from the store so that leaves
    absent from *changes* retain their current values.  Returns the set of
    top-level property names that need to be written back."""
    top_level = set()
    for path, json_value in changes.items():
        container, value = resolve_leaf(entity, path)
        core.simple_value_from_json(value, json_value)
        top_level.add(path[0])
    return top_level


def value_digest(simple_value):

    """Returns a stable digest string for a leaf's current value.

    NULL leaves digest to the special string ``null``."""
    if simple_value.is_null():
        return "null"
    literal = core.ODataURI.format_literal(simple_value)
    return hashlib.sha256(literal.encode('utf-8')).hexdigest()


def entity_digests(entity):

    """Returns a mapping of every leaf path in *entity* to its value
    digest."""
    result = {}
    for path in iter_leaf_paths(entity.type_def):
        container, value = resolve_leaf(entity, path)
        result[path] = value_digest(value)
    return result


class MemoryLeafBackend(object):

    """A process local, dictionary backed persistence layer."""

    def __init__(self):
        self._state = {}

    def _key(self, entity_set_name, key):
        return (entity_set_name, _key_to_str(key))

    def load(self, entity_set_name, key):
        return self._state.get(self._key(entity_set_name, key))

    def save(self, entity_set_name, key, state):
        self._state[self._key(entity_set_name, key)] = state


def serialize_state(state):

    """Converts a version store state into a JSON encodable dictionary.

    Leaf path tuples are rendered as ``/`` joined strings."""
    return {
        'instance': state['instance'],
        'generation': state['generation'],
        'alive': state['alive'],
        'versions': dict(("/".join(path), ver)
                         for path, ver in state['versions'].items())
    }


def deserialize_state(data):

    """Reverses :func:`serialize_state`."""
    return {
        'instance': data['instance'],
        'generation': data['generation'],
        'alive': data['alive'],
        'versions': dict((tuple(path.split('/')), ver)
                         for path, ver in data['versions'].items())
    }


class LeafVersionStore(object):

    """Tracks leaf versions, entity generations and instance identities.

    The store is keyed by entity set name and entity key.  For each key it
    records:

    *   a monotonically increasing *instance* identity, advanced whenever the
        entity is deleted (including deletion followed by recreation with the
        same key);
    *   an entity *generation*, advanced by whole-entity (full) replacements
        so that any outstanding receipt is invalidated;
    *   per leaf, a version counter advanced only by leaf level merges.

    Persistence is delegated to a backend object, allowing the same logic to
    run against an in memory dictionary or a durable SQL table."""

    def __init__(self, backend=None):
        self.backend = backend if backend is not None else MemoryLeafBackend()

    def _blank_state(self):
        return {
            'instance': 1,
            'generation': 0,
            'alive': True,
            'versions': {}
        }

    def _ensure(self, entity_set_name, key, digests):
        state = self.backend.load(entity_set_name, key)
        if state is None:
            state = self._blank_state()
        elif not state['alive']:
            # the entity was deleted and has now been recreated
            state['instance'] += 1
            state['generation'] = 0
            state['alive'] = True
            state['versions'] = {}
        for path in digests:
            state['versions'].setdefault(path, 0)
        self.backend.save(entity_set_name, key, state)
        return state

    def receipt_snapshot(self, entity_set_name, key, digests):
        """Returns (instance, generation, versions) for a receipt."""
        state = self._ensure(entity_set_name, key, digests)
        return (state['instance'], state['generation'],
                dict(state['versions']))

    def current_state(self, entity_set_name, key, digests):
        """Returns the current state, seeding any previously unseen leaves."""
        return self._ensure(entity_set_name, key, digests)

    def validate_envelope(self, entity_set_name, key, receipt, digests):
        """Validates the instance identity and entity generation.

        These checks invalidate the whole receipt, so companion leaves in the
        same request are also rejected."""
        state = self._ensure(entity_set_name, key, digests)
        if state['instance'] != receipt.instance_id:
            raise LeafInstanceExpired(
                key, receipt.instance_id, state['instance'])
        if state['generation'] != receipt.generation:
            raise LeafReceiptExpired(
                (),
                "Entity was fully replaced since the receipt was issued")

    def validate_leaf(self, path, receipt, state):
        """Validates a single leaf's version against *state*."""
        if path not in receipt.versions:
            raise LeafReceiptExpired(
                path,
                "No receipt was provided for leaf %s" % "/".join(path))
        if receipt.versions[path] != state['versions'].get(path, 0):
            raise LeafReceiptExpired(
                path,
                "Leaf %s has changed since the receipt was issued" %
                "/".join(path))

    def bump_leaves(self, entity_set_name, key, changed_paths, digests):
        """Advances the version of each changed leaf."""
        state = self._ensure(entity_set_name, key, digests)
        for path in changed_paths:
            state['versions'][path] = state['versions'].get(path, 0) + 1
        self.backend.save(entity_set_name, key, state)

    def bump_generation(self, entity_set_name, key, digests):
        """Advances the entity generation, invalidating all receipts.

        Leaf versions are reset so that freshly issued receipts start from a
        consistent baseline."""
        state = self._ensure(entity_set_name, key, digests)
        state['generation'] += 1
        for path in digests:
            state['versions'][path] = 0
        self.backend.save(entity_set_name, key, state)

    def on_delete(self, entity_set_name, key):
        """Records a deletion, leaving a tombstone with a new instance."""
        state = self.backend.load(entity_set_name, key)
        if state is None:
            state = self._blank_state()
        state['instance'] += 1
        state['alive'] = False
        state['generation'] = 0
        state['versions'] = {}
        self.backend.save(entity_set_name, key, state)


class LeafMergeController(object):

    """Orchestrates leaf level merges against a data provider.

    A single controller is shared by all of an entity set's collections and
    holds the :class:`LeafVersionStore`.  Providers must supply a critical
    section lock, a way to load a fully populated entity and a way to persist
    selected top-level properties back to the store."""

    def __init__(self, version_store=None):
        self.versions = version_store
        if self.versions is None:
            self.versions = LeafVersionStore()

    def receipt_for(self, entity):
        """Builds a :class:`LeafReceipt` for a freshly read *entity*."""
        entity_set_name = entity.entity_set.name
        digests = entity_digests(entity)
        instance_id, generation, versions = self.versions.receipt_snapshot(
            entity_set_name, entity.key(), digests)
        return LeafReceipt(
            entity_set_name, entity.key(), instance_id, generation, versions)

    def merge(self, provider, key, receipt, changes):
        """Performs a leaf level merge.

        provider
            An object exposing ``leaf_lock`` (a context manager),
            ``load_full_entity(key)`` and ``persist_leaves(entity,
            top_level)``.

        Returns a tuple of (result constant, updated entity).  Raises a
        :class:`LeafMergeError` subclass on failure."""
        entity_set_name = provider.entity_set.name
        with provider.leaf_lock():
            entity = provider.load_full_entity(key)
            if entity is None:
                raise core.MissingURISegment(
                    "No entity found with key %s" % to_text(key))
            digests = entity_digests(entity)
            state = self.versions.current_state(
                entity_set_name, key, digests)
            # a stale instance or generation invalidates the entire receipt
            self.versions.validate_envelope(
                entity_set_name, key, receipt, digests)
            check_required_leaves(entity, changes)
            effective = {}
            for path, json_value in changes.items():
                if path not in receipt.versions:
                    raise LeafReceiptExpired(
                        path,
                        "No receipt was provided for leaf %s" %
                        "/".join(path))
                candidate = edm.EDMValue.from_property(
                    resolve_leaf(entity, path)[1].p_def)
                core.simple_value_from_json(candidate, json_value)
                target_digest = value_digest(candidate)
                current_version = state['versions'].get(path, 0)
                receipt_version = receipt.versions[path]
                if target_digest == digests[path]:
                    # the requested end state is already present.  This is
                    # idempotent only if the leaf was never touched beyond
                    # the single write represented by this request: either
                    # nothing changed it at all or it advanced exactly once
                    # to the value we asked for.  If other writes cycled the
                    # value back the stale receipt must still fail.
                    if current_version == receipt_version or \
                            current_version == receipt_version + 1:
                        continue
                    raise LeafReceiptExpired(
                        path,
                        "Leaf %s cycled back to the requested value but the "
                        "receipt is out of date" % "/".join(path))
                # a genuine change is required, the leaf receipt must be
                # current otherwise this is a conflicting update
                self.versions.validate_leaf(path, receipt, state)
                effective[path] = json_value
            if not effective:
                return MERGE_ALREADY_APPLIED, entity
            top_level = apply_changes(entity, effective)
            provider.persist_leaves(entity, top_level)
            new_digests = entity_digests(entity)
            self.versions.bump_leaves(
                entity_set_name, key, list(effective.keys()), new_digests)
            return MERGE_APPLIED, entity

    def note_full_update(self, entity):
        """Records a whole-entity (full) replacement of *entity*."""
        self.versions.bump_generation(
            entity.entity_set.name, entity.key(), entity_digests(entity))

    def on_delete(self, entity_set_name, key):
        self.versions.on_delete(entity_set_name, key)
