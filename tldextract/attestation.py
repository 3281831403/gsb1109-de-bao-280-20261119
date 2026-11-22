"""Selective, offline-checkable evidence for suffix grouping.

A monthly report often has to be handed to a partner who is allowed to see the
grouping for a fixed set of hosts, but not the full suffix list.  This module
turns the rules an extractor already loaded into a cryptographic commitment and
emits a bundle that

* contains only the host-derived rule labels needed by the authorized hosts,
* commits to every rule (including rules that are never disclosed) in a Merkle
  trie, so an offline verifier can prove both the presence *and* the absence of
  the rules that could change a lookup,
* recomputes the full :class:`~tldextract.tldextract.ExtractResult` for each
  host and both public/private modes, and
* reports, per row, whether the disclosed material actually proves the recorded
  grouping.

The bundle never carries a source URL or a copy of the private suffix list.  A
Merkle map proof reveals only opaque hashes for sibling rules, so proving the
grouping of one tenant cannot leak the text of unrelated private branches.

The trusted "version checksum" exchanged out of band is the value returned by
:func:`rules_commitment` (also embedded in the bundle as ``commitment``).  It
binds the canonical rule document to the public and private trie roots.  A
verifier must be given that value independently; a bundle cannot invent a new
commitment for itself.

Typical use::

    extractor = tldextract.TLDExtract(
        suffix_list_urls=["file:///srv/rules/month.dat"],
        include_psl_private_domains=True,
    )
    bundle = build_bundle(
        extractor,
        hosts=["city.cloud.test", "shop.tenant.cloud.test"],
        modes=("public", "private"),
    )
    Path("evidence.json").write_text(json.dumps(bundle))

    report = verify_bundle(
        json.loads(Path("evidence.json").read_text()),
        trusted_commitment="...",  # exchanged out of band
        rows=report_rows,
    )
"""

from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import os
import pathlib
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .remote import lenient_netloc, looks_like_ip, looks_like_ipv6
from .tldextract import ExtractResult, TLDExtract, _decode_punycode

FORMAT = "tldextract-attestation/1"
PROOF_FORMAT = "tldextract-attestation-proof/1"
RULES_FORMAT = "tldextract-attestation-rules/1"

MODE_PUBLIC = "public"
MODE_PRIVATE = "private"

STATUS_VERIFIED = "verified"
STATUS_MISMATCH = "mismatch"
STATUS_UNVERIFIABLE = "unverifiable"

REASON_HOST_NOT_COVERED = "host_not_covered"
REASON_MODE_NOT_IN_BUNDLE = "mode_not_in_bundle"
REASON_MISSING_EXCEPTION = "missing_exception_proof"
REASON_MISSING_WILDCARD = "missing_wildcard_proof"
REASON_PROOF_INVALID = "proof_invalid"
REASON_COMMITMENT_MISMATCH = "rules_commitment_mismatch"
REASON_RECORDED_MISMATCH = "recorded_result_mismatch"

_ROLE_NONE = ""
_ROLE_PUBLIC = "public"
_ROLE_PRIVATE = "private"

_EMPTY_MAP = hashlib.sha256(b"EMPTYMAP").hexdigest()


class AttestationError(ValueError):
    """Raised when a bundle cannot be produced from the given rules and hosts."""


# ---------------------------------------------------------------------------
# Hashing primitives
# ---------------------------------------------------------------------------


def _sha256_bytes(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _label_key(label: str) -> str:
    """Hash a rule label so non-disclosed sibling labels stay opaque."""
    return _sha256_hex(b"L" + label.encode("utf-8"))


def _leaf_hash(key_hash: str, child_hash: str) -> str:
    return _sha256_hex(b"F" + bytes.fromhex(key_hash) + bytes.fromhex(child_hash))


def _pair_hash(left: str, right: str) -> str:
    return _sha256_hex(b"N" + bytes.fromhex(left) + bytes.fromhex(right))


def _node_hash(end: bool, role: str, map_root: str) -> str:
    header = b"NODE1" + (b"\x01" if end else b"\x00") + role.encode("ascii")
    return _sha256_hex(header + b"\x00" + bytes.fromhex(map_root))


def _canonical_document(
    public: Iterable[str], private: Iterable[str], extra: Iterable[str]
) -> dict[str, Any]:
    return {
        "format": RULES_FORMAT,
        "public": sorted({rule for rule in public if rule}),
        "private": sorted({rule for rule in private if rule}),
        "extra": sorted({rule for rule in extra if rule}),
    }


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")


def rules_version(
    public: Iterable[str], private: Iterable[str], extra: Iterable[str] = ()
) -> str:
    """Return the content hash of the canonical rule document.

    The document is the rules that were actually loaded, not the URL they came
    from.  The same public/private/extra rules produce the same version even if
    they were read from a different path or cache.
    """
    return _sha256_hex(_canonical_json(_canonical_document(public, private, extra)))


def _commitment(version: str, public_root: str, private_root: str) -> str:
    return _sha256_hex(
        b"TLDEXTRACT-ATTESTATION/1\x00"
        + version.encode("ascii")
        + b"\x00"
        + public_root.encode("ascii")
        + b"\x00"
        + private_root.encode("ascii")
    )


# ---------------------------------------------------------------------------
# Committed trie
# ---------------------------------------------------------------------------


class _Node:
    __slots__ = ("children", "end", "role", "map_root", "hash", "entries")

    def __init__(self) -> None:
        self.children: dict[str, _Node] = {}
        self.end = False
        self.role = _ROLE_NONE
        self.map_root = _EMPTY_MAP
        self.hash = _node_hash(False, _ROLE_NONE, _EMPTY_MAP)
        # Sorted (label_key, child_hash, label) triples, by label_key.
        self.entries: list[tuple[str, str, str]] = []

    def header(self) -> dict[str, Any]:
        return {
            "end": self.end,
            "role": self.role,
            "map_root": self.map_root,
            "hash": self.hash,
        }


def _insert(root: _Node, suffix: str, role: str) -> None:
    node = root
    for label in reversed(suffix.split(".")):
        node = node.children.setdefault(label, _Node())
    node.end = True
    node.role = role


def _merkle_root(leaves: Sequence[str]) -> str:
    if not leaves:
        return _EMPTY_MAP
    level = list(leaves)
    while len(level) > 1:
        next_level: list[str] = []
        for index in range(0, len(level), 2):
            right = level[index + 1] if index + 1 < len(level) else level[index]
            next_level.append(_pair_hash(level[index], right))
        level = next_level
    return level[0]


def _map_root(leaves: Sequence[str]) -> str:
    """Commit a sorted leaf set together with its exact size.

    Including the size prevents last-node duplication from letting ``n`` and
    ``n + 1`` leaves (the latter with a repeated tail) share a root.  Without
    this, two different tree sizes could admit the same root and a forged
    absence proof could hide a real rule between non-adjacent neighbours.
    """
    size = len(leaves)
    pairs_root = _merkle_root(leaves)
    return _sha256_hex(b"MAP1" + size.to_bytes(8, "big") + bytes.fromhex(pairs_root))


def _seal(node: _Node) -> None:
    for child in node.children.values():
        _seal(child)

    entries = [
        (_label_key(label), child.hash, label) for label, child in node.children.items()
    ]
    entries.sort(key=lambda item: item[0])
    node.entries = entries
    node.map_root = _map_root([_leaf_hash(key, value) for key, value, _ in entries])
    node.hash = _node_hash(node.end, node.role, node.map_root)


def _merkle_proof(leaves: Sequence[str], index: int) -> list[str]:
    siblings: list[str] = []
    level = list(leaves)
    position = index
    while len(level) > 1:
        if position % 2 == 0:
            sibling = (
                level[position + 1] if position + 1 < len(level) else level[position]
            )
        else:
            sibling = level[position - 1]
        siblings.append(sibling)

        next_level: list[str] = []
        for cursor in range(0, len(level), 2):
            right = level[cursor + 1] if cursor + 1 < len(level) else level[cursor]
            next_level.append(_pair_hash(level[cursor], right))
        level = next_level
        position //= 2
    return siblings


def _root_from_proof(leaf: str, index: int, siblings: Sequence[str], size: int) -> str:
    """Rebuild the size-bound map root from one leaf and its audit path."""
    if size <= 0 or index < 0 or index >= size:
        raise AttestationError("leaf index is outside the committed map size")
    current = leaf
    position = index
    level_size = size
    for sibling in siblings:
        if level_size % 2 == 1 and position == level_size - 1:
            current = _pair_hash(current, current)
        elif position % 2 == 0:
            current = _pair_hash(current, sibling)
        else:
            current = _pair_hash(sibling, current)
        position //= 2
        level_size = (level_size + 1) // 2
    return _sha256_hex(b"MAP1" + size.to_bytes(8, "big") + bytes.fromhex(current))


def _leaf_entries(node: _Node) -> list[str]:
    return [_leaf_hash(key, value) for key, value, _ in node.entries]


def _entry_proof(node: _Node, index: int) -> dict[str, Any]:
    key, value, _ = node.entries[index]
    leaves = _leaf_entries(node)
    return {
        "key_hash": key,
        "child_hash": value,
        "index": index,
        "siblings": _merkle_proof(leaves, index),
        "tree_size": len(leaves),
    }


def _map_proof(node: _Node, label: str) -> dict[str, Any]:
    """Prove inclusion or non-inclusion of ``label`` in ``node``'s children.

    Non-inclusion is proven by two adjacent opaque key hashes.  No sibling rule
    text is revealed.
    """
    target = _label_key(label)
    keys = [entry[0] for entry in node.entries]
    index = bisect.bisect_left(keys, target)
    if index < len(keys) and keys[index] == target:
        return {"kind": "included", **_entry_proof(node, index)}

    proof: dict[str, Any] = {
        "kind": "absent",
        "key_hash": target,
        "tree_size": len(keys),
    }
    proof["left"] = _entry_proof(node, index - 1) if index > 0 else None
    proof["right"] = _entry_proof(node, index) if index < len(keys) else None
    return proof


def _verify_entry(entry: Mapping[str, Any], map_root: str) -> tuple[str, str]:
    """Verify one opaque leaf proof and return ``(key_hash, child_hash)``."""
    key_hash = str(entry["key_hash"])
    child_hash = str(entry["child_hash"])
    index = int(entry["index"])
    size = int(entry["tree_size"])
    siblings = [str(item) for item in entry["siblings"]]
    leaf = _leaf_hash(key_hash, child_hash)
    if _root_from_proof(leaf, index, siblings, size) != map_root:
        raise AttestationError("leaf is not committed by the node map")
    return key_hash, child_hash


def _verify_map_proof(
    proof: Mapping[str, Any] | None, label: str, map_root: str
) -> tuple[str, str | None]:
    """Verify a map query.

    Returns ``("included", child_hash)`` or ``("absent", None)``.
    """
    if proof is None:
        raise AttestationError(f"no proof for rule label {label!r}")
    kind = proof.get("kind")
    if kind == "included":
        key_hash, child_hash = _verify_entry(proof, map_root)
        if key_hash != _label_key(label):
            raise AttestationError("included leaf is for another label")
        return "included", child_hash
    if kind != "absent":
        raise AttestationError(f"unknown map proof kind {kind!r}")

    target = str(proof["key_hash"])
    if target != _label_key(label):
        raise AttestationError("absence proof is for another label")
    _check_absent_neighbours(proof, target, map_root)
    return "absent", None


def _absent_edge_neighbour(
    neighbour: object, map_root: str, edge: str
) -> tuple[str, int]:
    """Verify the sole committed neighbour at one edge of the key range."""
    if not isinstance(neighbour, Mapping):
        raise AttestationError(f"absence proof has a malformed {edge} neighbour")
    key_hash, _ = _verify_entry(neighbour, map_root)
    return key_hash, int(neighbour["index"])


def _check_absent_neighbours(
    proof: Mapping[str, Any], target: str, map_root: str
) -> None:
    """Check that two *adjacent* committed leaves bracket an absent key.

    Bracketing alone is not enough: an adversary could prove absence using two
    non-adjacent neighbours and hide a real rule in between.  Requiring the
    right index to be the left index plus one rules that out.
    """
    left = proof.get("left")
    right = proof.get("right")
    size = int(proof["tree_size"])
    if size < 0:
        raise AttestationError("absence proof has a negative tree size")
    if left is None and right is None:
        if size != 0:
            raise AttestationError(
                "absence proof omits both neighbours of a non-empty map"
            )
        return
    if left is None:
        right_key, right_index = _absent_edge_neighbour(right, map_root, "right")
        if not target < right_key or right_index != 0:
            raise AttestationError("absence proof has a wrong right neighbour")
        return
    if right is None:
        left_key, left_index = _absent_edge_neighbour(left, map_root, "left")
        if not left_key < target or left_index != size - 1:
            raise AttestationError("absence proof has a wrong left neighbour")
        return

    left_key, left_index = _absent_edge_neighbour(left, map_root, "left")
    right_key, right_index = _absent_edge_neighbour(right, map_root, "right")
    if not left_key < target < right_key:
        raise AttestationError("absence proof neighbours do not bracket the key")
    if right_index != left_index + 1:
        raise AttestationError("absence proof neighbours are not adjacent")


@dataclass(frozen=True)
class _Rules:
    public: tuple[str, ...]
    private: tuple[str, ...]
    extra: tuple[str, ...]
    version: str
    public_root: str
    private_root: str
    commitment: str
    public_tree: _Node
    private_tree: _Node


def _build_rules(
    public: Iterable[str], private: Iterable[str], extra: Iterable[str] = ()
) -> _Rules:
    public_tuple = tuple(sorted({rule for rule in public if rule}))
    private_tuple = tuple(sorted({rule for rule in private if rule}))
    extra_tuple = tuple(sorted({rule for rule in extra if rule}))

    public_tree = _Node()
    for rule in public_tuple + extra_tuple:
        _insert(public_tree, rule, _ROLE_PUBLIC)
    _seal(public_tree)

    private_tree = _Node()
    for rule in public_tuple + extra_tuple:
        _insert(private_tree, rule, _ROLE_PUBLIC)
    for rule in private_tuple:
        _insert(private_tree, rule, _ROLE_PRIVATE)
    _seal(private_tree)

    version = rules_version(public_tuple, private_tuple, extra_tuple)
    commitment = _commitment(version, public_tree.hash, private_tree.hash)
    return _Rules(
        public=public_tuple,
        private=private_tuple,
        extra=extra_tuple,
        version=version,
        public_root=public_tree.hash,
        private_root=private_tree.hash,
        commitment=commitment,
        public_tree=public_tree,
        private_tree=private_tree,
    )


def rules_commitment(
    public: Iterable[str], private: Iterable[str], extra: Iterable[str] = ()
) -> str:
    """Return the trusted version checksum for a set of loaded rules.

    Exchange this value over a channel independent of the evidence bundle.
    """
    rules = _build_rules(public, private, extra)
    return rules.commitment


# ---------------------------------------------------------------------------
# Proof generation
# ---------------------------------------------------------------------------


def _mode_name(include_psl_private_domains: bool) -> str:
    return MODE_PRIVATE if include_psl_private_domains else MODE_PUBLIC


def _mode_flag(mode: str) -> bool:
    if mode == MODE_PRIVATE:
        return True
    if mode == MODE_PUBLIC:
        return False
    raise AttestationError(f"unknown mode {mode!r}")


def _proof_for_host(rules: _Rules, host: str, mode: str) -> dict[str, Any]:
    labels = host.split(".")
    private_mode = _mode_flag(mode)
    root = rules.private_tree if private_mode else rules.public_tree

    steps: list[dict[str, Any]] = []
    node = root

    for label in reversed(labels):
        decoded = _decode_punycode(label)
        literal = _map_proof(node, decoded)
        step: dict[str, Any] = {
            "node": node.header(),
            "literal": literal,
        }

        if literal["kind"] == "included":
            child = node.children[decoded]
            step["child"] = child.header()
            steps.append(step)
            node = child
            continue

        wildcard = _map_proof(node, "*")
        step["wildcard"] = wildcard
        if wildcard["kind"] == "absent":
            steps.append(step)
            break

        wildcard_node = node.children["*"]
        step["wildcard_node"] = wildcard_node.header()
        step["exception"] = _map_proof(node, "!" + decoded)
        steps.append(step)
        break

    return {
        "format": PROOF_FORMAT,
        "host": host,
        "mode": mode,
        "root": root.hash,
        "steps": steps,
    }


def _fixed_host_result(host: str) -> ExtractResult | None:
    """Mirror the extractor's unconditional IPv6 handling, which needs no rules."""
    netloc = host.replace("。", ".").replace("．", ".").replace("｡", ".")
    min_num_ipv6_chars = 4
    if (
        len(netloc) >= min_num_ipv6_chars
        and netloc[0] == "["
        and netloc[-1] == "]"
        and looks_like_ipv6(netloc[1:-1])
    ):
        return ExtractResult("", netloc, "", is_private=False, registry_suffix="")
    return None


def _result_fields(result: ExtractResult) -> dict[str, Any]:
    return {
        "subdomain": result.subdomain,
        "domain": result.domain,
        "suffix": result.suffix,
        "is_private": result.is_private,
        "registry_suffix": result.registry_suffix,
        "fqdn": result.fqdn,
        "ipv4": result.ipv4,
        "ipv6": result.ipv6,
        "top_domain_under_public_suffix": result.top_domain_under_public_suffix,
        "top_domain_under_registry_suffix": result.top_domain_under_registry_suffix,
        "reverse_domain_name": result.reverse_domain_name,
    }


# ---------------------------------------------------------------------------
# Bundle construction
# ---------------------------------------------------------------------------


def _normalize_host(host: str) -> str:
    normalized = lenient_netloc(host.strip())
    if not normalized:
        raise AttestationError(f"empty host: {host!r}")
    return normalized


def _extractor_rules(extractor: TLDExtract) -> tuple[list[str], list[str], list[str]]:
    parsed = extractor._get_tld_extractor()  # noqa: SLF001 - same loaded rules
    return (
        list(parsed.public_tlds),
        list(parsed.private_tlds),
        list(parsed.extra_tlds),
    )


def build_bundle(
    extractor: TLDExtract,
    hosts: Sequence[str],
    *,
    modes: Sequence[str] = (MODE_PUBLIC, MODE_PRIVATE),
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Build an evidence bundle for exactly the given hosts.

    Only the rule labels that are also labels of an authorized host (plus the
    derived ``*``/``!label`` queries) are disclosed.  All other rules are
    represented solely by hashes.
    """
    if not hosts:
        raise AttestationError("at least one host is required")
    normalized_hosts: list[str] = []
    for host in hosts:
        normalized = _normalize_host(host)
        if normalized not in normalized_hosts:
            normalized_hosts.append(normalized)

    for mode in modes:
        _mode_flag(mode)

    public, private, extra = _extractor_rules(extractor)
    rules = _build_rules(public, private, extra)
    if rules.commitment != _commitment(
        rules.version, rules.public_root, rules.private_root
    ):
        raise AttestationError("internal commitment mismatch")

    modes_payload: dict[str, Any] = {}
    for mode in modes:
        include_private = _mode_flag(mode)
        records: list[dict[str, Any]] = []
        proofs: dict[str, Any] = {}
        for host in normalized_hosts:
            fixed = _fixed_host_result(host)
            if fixed is not None:
                records.append(
                    {
                        "host": host,
                        "include_psl_private_domains": include_private,
                        "result": _result_fields(fixed),
                    }
                )
                proofs[host] = {
                    "format": PROOF_FORMAT,
                    "host": host,
                    "mode": mode,
                    "kind": "fixed_host",
                }
                continue

            proof = _proof_for_host(rules, host, mode)
            recomputed = _compute_from_proof(proof)
            actual = extractor(host, include_psl_private_domains=include_private)
            if recomputed != actual:
                raise AttestationError(
                    f"proof model disagrees with extractor for {host!r} "
                    f"({mode} mode): {recomputed!r} != {actual!r}"
                )
            records.append(
                {
                    "host": host,
                    "include_psl_private_domains": include_private,
                    "result": _result_fields(actual),
                }
            )
            proofs[host] = proof

        modes_payload[mode] = {
            "include_psl_private_domains": include_private,
            "records": records,
            "proofs": proofs,
        }

    return {
        "format": FORMAT,
        "generated_at": generated_at,
        "rules_version": rules.version,
        "commitment": rules.commitment,
        "roots": {
            MODE_PUBLIC: rules.public_root,
            MODE_PRIVATE: rules.private_root,
        },
        "authorized_hosts": normalized_hosts,
        "modes": modes_payload,
    }


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def _compute_from_proof(proof: Mapping[str, Any]) -> ExtractResult:
    """Recompute an extraction result from an anchored proof.

    Raises :class:`AttestationError` when the disclosed material does not prove
    a complete lookup.  In particular, a wildcard result is accepted only when
    the exception branch is explicitly proven present or absent.
    """
    if proof.get("kind") == "fixed_host":
        host = str(proof["host"])
        fixed = _fixed_host_result(host)
        if fixed is None:
            raise AttestationError("fixed-host proof for a DNS host")
        return fixed

    host = str(proof["host"])
    labels = host.split(".")
    steps = list(proof["steps"])
    if len(steps) > len(labels):
        raise AttestationError("proof has more steps than host labels")
    if proof.get("format") != PROOF_FORMAT:
        raise AttestationError("unsupported proof format")

    walk = _walk_proof(labels, steps, str(proof["root"]))
    return _assemble_result(host, labels, walk)


@dataclass(frozen=True)
class _Walk:
    """Result of walking a host through a proof chain."""

    suffix_index: int
    registry_index: int
    suffix_role: str


def _check_header(header: Mapping[str, Any], expected_hash: str) -> None:
    """Recompute a node header hash and require the expected commitment."""
    if str(header["hash"]) != expected_hash:
        raise AttestationError("node header is not committed by its parent")
    if _node_hash(
        bool(header["end"]), str(header["role"]), str(header["map_root"])
    ) != str(header["hash"]):
        raise AttestationError("node header does not match its hash")


def _walk_literal(
    step: Mapping[str, Any],
    label: str,
    current_label_index: int,
    walk: _Walk,
) -> tuple[str, _Walk]:
    """Follow a literal (non-wildcard) branch and update suffix tracking."""
    literal_kind, literal_child = _verify_map_proof(
        step.get("literal"), label, str(step["node"]["map_root"])
    )
    if literal_kind != "included":
        raise AttestationError("literal branch is absent")

    child = step.get("child")
    if child is None:
        raise AttestationError("literal child header is missing")
    if str(child["hash"]) != literal_child:
        raise AttestationError("literal child hash is not committed")
    _check_header(child, str(child["hash"]))

    if not bool(child["end"]):
        return literal_child, walk

    role = str(child["role"])
    registry_index = (
        current_label_index - 1 if role == _ROLE_PUBLIC else walk.registry_index
    )
    return literal_child, _Walk(
        suffix_index=current_label_index - 1,
        registry_index=registry_index,
        suffix_role=role,
    )


def _walk_wildcard(
    step: Mapping[str, Any], label: str, current_label_index: int, walk: _Walk
) -> _Walk | None:
    """Follow the wildcard branch, requiring explicit exception evidence.

    Returns ``None`` when the wildcard branch is proven absent, meaning the
    lookup terminates without any suffix.  The registry boundary is inherited
    from the deepest public-suffix node already reached, matching the extractor:
    a wildcard refines the suffix without moving the registry split.
    """
    map_root = str(step["node"]["map_root"])
    wildcard = step.get("wildcard")
    if wildcard is None:
        raise AttestationError(
            f"{REASON_MISSING_WILDCARD}: literal label {label!r} is absent "
            "and no wildcard evidence was disclosed"
        )
    wildcard_kind, wildcard_child = _verify_map_proof(wildcard, "*", map_root)
    if wildcard_kind == "absent":
        return None

    wildcard_node = step.get("wildcard_node")
    if wildcard_node is None:
        raise AttestationError("wildcard child header is missing")
    if str(wildcard_node["hash"]) != wildcard_child:
        raise AttestationError("wildcard child hash is not committed")
    _check_header(wildcard_node, str(wildcard_child))

    exception = step.get("exception")
    if exception is None:
        raise AttestationError(
            f"{REASON_MISSING_EXCEPTION}: host label {label!r} falls under "
            "a wildcard, but neither the presence nor the absence of the "
            "exception branch is proven; the wildcard result has no evidence"
        )
    exception_kind, _ = _verify_map_proof(exception, "!" + label, map_root)
    suffix_index = (
        current_label_index if exception_kind == "included" else current_label_index - 1
    )
    return _Walk(
        suffix_index=suffix_index,
        registry_index=walk.registry_index,
        suffix_role=str(wildcard_node["role"]),
    )


def _walk_proof(labels: list[str], steps: list[Mapping[str, Any]], root: str) -> _Walk:
    """Walk the proof from the committed root toward the host."""
    walk = _Walk(
        suffix_index=len(labels),
        registry_index=len(labels),
        suffix_role=_ROLE_NONE,
    )
    expected = root
    terminated = False

    for reverse_offset, step in enumerate(steps):
        current_label_index = len(labels) - reverse_offset
        node = step["node"]
        if str(node["hash"]) != expected:
            raise AttestationError("proof chain does not match the committed root")
        _check_header(node, expected)

        label = _decode_punycode(labels[len(labels) - 1 - reverse_offset])
        literal_kind, _ = _verify_map_proof(
            step.get("literal"), label, str(node["map_root"])
        )
        if literal_kind == "included":
            expected, walk = _walk_literal(step, label, current_label_index, walk)
            continue

        wildcard_walk = _walk_wildcard(step, label, current_label_index, walk)
        if wildcard_walk is not None:
            walk = wildcard_walk
        terminated = True
        break

    if not terminated and len(steps) != len(labels):
        raise AttestationError(
            "proof stops before the whole host is resolved; a shorter suffix "
            "is not proven because longer rules may still exist"
        )
    if walk.suffix_role not in (_ROLE_NONE, _ROLE_PUBLIC, _ROLE_PRIVATE):
        raise AttestationError("unknown rule role in proof")
    if (walk.suffix_index == len(labels)) != (walk.suffix_role == _ROLE_NONE):
        raise AttestationError("proof suffix index and role disagree")
    return walk


def _assemble_result(host: str, labels: list[str], walk: _Walk) -> ExtractResult:
    """Turn proven suffix boundaries back into extractor-compatible fields."""
    if walk.suffix_index == len(labels):
        num_ipv4_labels = 4
        if len(labels) == num_ipv4_labels and looks_like_ip(host):
            return ExtractResult("", host, "", is_private=False, registry_suffix="")
        return ExtractResult(
            subdomain=".".join(labels[:-1]),
            domain=labels[-1],
            suffix="",
            is_private=False,
            registry_suffix="",
        )

    suffix_index = walk.suffix_index
    public_suffix = ".".join(labels[suffix_index:])
    subdomain = ".".join(labels[: suffix_index - 1]) if suffix_index >= 2 else ""
    domain = labels[suffix_index - 1] if suffix_index > 0 else ""
    registry_suffix = (
        ".".join(labels[walk.registry_index :])
        if walk.suffix_role == _ROLE_PRIVATE
        else public_suffix
    )
    return ExtractResult(
        subdomain=subdomain,
        domain=domain,
        suffix=public_suffix,
        is_private=walk.suffix_role == _ROLE_PRIVATE,
        registry_suffix=registry_suffix,
    )


@dataclass(frozen=True)
class RowVerification:
    """The outcome of verifying one delivery row."""

    host: str
    mode: str
    status: str
    reason: str
    message: str
    differences: tuple[str, ...] = ()
    computed: Mapping[str, Any] | None = None
    recorded: Mapping[str, Any] | None = None

    @property
    def ok(self) -> bool:
        """Whether this row is fully verified."""
        return self.status == STATUS_VERIFIED

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable view of the row."""
        return {
            "host": self.host,
            "mode": self.mode,
            "status": self.status,
            "reason": self.reason,
            "message": self.message,
            "differences": list(self.differences),
            "computed": dict(self.computed) if self.computed is not None else None,
            "recorded": dict(self.recorded) if self.recorded is not None else None,
        }


@dataclass(frozen=True)
class VerificationReport:
    """Per-row results; one uncovered row never hides another row's evidence."""

    rows: tuple[RowVerification, ...]
    commitment_ok: bool
    commitment_message: str = ""

    @property
    def ok(self) -> bool:
        """Whether the commitment matched and every row verified."""
        return self.commitment_ok and all(row.ok for row in self.rows)

    @property
    def verified(self) -> tuple[RowVerification, ...]:
        """The rows whose grouping was re-derived from committed rules."""
        return tuple(row for row in self.rows if row.status == STATUS_VERIFIED)

    @property
    def unverified(self) -> tuple[RowVerification, ...]:
        """The rows that were rejected or could not be proven offline."""
        return tuple(row for row in self.rows if not row.ok)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable view of the report."""
        return {
            "ok": self.ok,
            "commitment_ok": self.commitment_ok,
            "commitment_message": self.commitment_message,
            "counts": {
                STATUS_VERIFIED: sum(
                    1 for row in self.rows if row.status == STATUS_VERIFIED
                ),
                STATUS_MISMATCH: sum(
                    1 for row in self.rows if row.status == STATUS_MISMATCH
                ),
                STATUS_UNVERIFIABLE: sum(
                    1 for row in self.rows if row.status == STATUS_UNVERIFIABLE
                ),
            },
            "rows": [row.to_dict() for row in self.rows],
        }


def _row_mode(row: Mapping[str, Any]) -> str:
    if "mode" in row:
        return str(row["mode"])
    flag = row.get("include_psl_private_domains")
    if flag is None:
        raise AttestationError("row has no mode or include_psl_private_domains")
    return _mode_name(bool(flag))


def _compare_fields(
    computed: Mapping[str, Any], recorded: Mapping[str, Any]
) -> tuple[str, ...]:
    differences = []
    for key, value in computed.items():
        if key not in recorded:
            continue
        if recorded[key] != value:
            differences.append(key)
    return tuple(sorted(differences))


def _bundle_records(bundle: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    modes = bundle.get("modes", {})
    for mode, payload in modes.items():
        for record in payload.get("records", []):
            rows.append(
                {
                    "host": record["host"],
                    "mode": mode,
                    "result": record.get("result", {}),
                }
            )
    return rows


def _reject(
    host: str,
    mode: str,
    reason: str,
    message: str,
    recorded: object,
) -> RowVerification:
    """Build an unverifiable row with a stable machine-readable reason."""
    return RowVerification(
        host=host,
        mode=mode,
        status=STATUS_UNVERIFIABLE,
        reason=reason,
        message=message,
        recorded=recorded if isinstance(recorded, Mapping) else None,
    )


def _reason_from_message(message: str) -> str:
    """Map a proof failure message to the most specific reason code."""
    if message.startswith(REASON_MISSING_EXCEPTION):
        return REASON_MISSING_EXCEPTION
    if message.startswith(REASON_MISSING_WILDCARD):
        return REASON_MISSING_WILDCARD
    return REASON_PROOF_INVALID


def _verify_row(
    raw_row: Mapping[str, Any],
    modes: Mapping[str, Any],
    roots: Mapping[str, Any],
    commitment_ok: bool,
    commitment_message: str,
) -> RowVerification:
    """Verify exactly one delivery row, never sharing failure state with others."""
    host = _normalize_host(str(raw_row.get("host", "")))
    try:
        mode = _row_mode(raw_row)
    except AttestationError as exc:
        return _reject(
            host, "", REASON_MODE_NOT_IN_BUNDLE, str(exc), raw_row.get("result")
        )

    recorded = raw_row.get("result")
    if not commitment_ok:
        return _reject(
            host,
            mode,
            REASON_COMMITMENT_MISMATCH,
            commitment_message,
            recorded,
        )

    mode_payload = modes.get(mode)
    if not isinstance(mode_payload, Mapping):
        return _reject(
            host,
            mode,
            REASON_MODE_NOT_IN_BUNDLE,
            f"bundle has no {mode!r} mode section",
            recorded,
        )

    proofs = mode_payload.get("proofs", {})
    proof = proofs.get(host) if isinstance(proofs, Mapping) else None
    if not isinstance(proof, Mapping):
        return _reject(
            host,
            mode,
            REASON_HOST_NOT_COVERED,
            "no independent rule material covers this host; "
            "it cannot be verified offline",
            recorded,
        )

    if proof.get("kind") != "fixed_host" and str(proof.get("root")) != str(roots[mode]):
        return _reject(
            host,
            mode,
            REASON_PROOF_INVALID,
            f"proof is not anchored to the committed {mode!r} root",
            recorded,
        )
    if proof.get("kind") != "fixed_host" and proof.get("mode") != mode:
        return _reject(
            host,
            mode,
            REASON_PROOF_INVALID,
            "proof was built for a different mode",
            recorded,
        )

    try:
        computed = _result_fields(_compute_from_proof(proof))
    except AttestationError as exc:
        message = str(exc)
        return _reject(host, mode, _reason_from_message(message), message, recorded)

    if not isinstance(recorded, Mapping):
        return RowVerification(
            host=host,
            mode=mode,
            status=STATUS_UNVERIFIABLE,
            reason=REASON_PROOF_INVALID,
            message="row has no recorded result to compare",
            computed=computed,
        )

    differences = _compare_fields(computed, recorded)
    if differences:
        return RowVerification(
            host=host,
            mode=mode,
            status=STATUS_MISMATCH,
            reason=REASON_RECORDED_MISMATCH,
            message=(
                "disclosed rules prove a different grouping: " + ", ".join(differences)
            ),
            differences=differences,
            computed=computed,
            recorded=recorded,
        )

    return RowVerification(
        host=host,
        mode=mode,
        status=STATUS_VERIFIED,
        reason="",
        message="proof anchored to the trusted rule commitment",
        computed=computed,
        recorded=recorded,
    )


def _check_commitment(
    bundle: Mapping[str, Any], trusted_commitment: str
) -> tuple[bool, str, dict[str, Any]]:
    """Check that the bundle's commitment binds its roots to the trusted value."""
    roots = bundle.get("roots", {})
    if not isinstance(roots, Mapping):
        return False, "bundle does not contain both trie roots", {}
    try:
        expected = _commitment(
            str(bundle.get("rules_version", "")),
            str(roots[MODE_PUBLIC]),
            str(roots[MODE_PRIVATE]),
        )
    except (KeyError, TypeError):
        return False, "bundle does not contain both trie roots", dict(roots)

    claimed = str(bundle.get("commitment", ""))
    if claimed != expected:
        return (
            False,
            "bundle commitment does not bind its roots and version",
            dict(roots),
        )
    if trusted_commitment != claimed:
        return (
            False,
            "bundle commitment does not match the trusted checksum",
            dict(roots),
        )
    return True, "", dict(roots)


def verify_bundle(
    bundle: Mapping[str, Any],
    *,
    trusted_commitment: str,
    rows: Sequence[Mapping[str, Any]] | None = None,
) -> VerificationReport:
    """Verify delivery rows against a bundle and a trusted version checksum.

    ``rows`` defaults to the rows recorded inside the bundle.  Supplying an
    external list lets a verifier replay exactly the delivered rows and detect a
    host changed for one that the evidence does not cover.
    """
    if bundle.get("format") != FORMAT:
        return VerificationReport(
            rows=(),
            commitment_ok=False,
            commitment_message=f"unsupported bundle format {bundle.get('format')!r}",
        )

    commitment_ok, commitment_message, roots = _check_commitment(
        bundle, trusted_commitment
    )
    selected_rows = (
        [dict(row) for row in rows] if rows is not None else _bundle_records(bundle)
    )
    modes = bundle.get("modes", {})
    results = [
        _verify_row(row, modes, roots, commitment_ok, commitment_message)
        for row in selected_rows
    ]
    return VerificationReport(
        rows=tuple(results),
        commitment_ok=commitment_ok,
        commitment_message=commitment_message,
    )


# ---------------------------------------------------------------------------
# CLI (kept separate from the daily extraction CLI)
# ---------------------------------------------------------------------------


def _read_json(path: str) -> Any:
    with open(path, encoding="utf-8") as stream:
        return json.load(stream)


def main(argv: Sequence[str] | None = None) -> None:
    """Export or verify an attestation bundle from the command line."""
    parser = argparse.ArgumentParser(prog="python -m tldextract.attestation")
    subparsers = parser.add_subparsers(dest="command", required=True)

    export = subparsers.add_parser("export", help="build a bundle for known hosts")
    export.add_argument("--out", required=True, help="bundle JSON path")
    export.add_argument(
        "--host", action="append", default=[], help="authorized host (repeatable)"
    )
    export.add_argument(
        "--suffix_list_url",
        action="append",
        default=[],
        help="local file or URL for the suffix list (repeatable)",
    )
    export.add_argument(
        "--include_psl_private_domains",
        action="store_true",
        help="load private rules when the extractor is constructed",
    )

    verify = subparsers.add_parser("verify", help="verify delivered rows")
    verify.add_argument("--bundle", required=True)
    verify.add_argument(
        "--commitment",
        required=True,
        help="trusted rule version checksum exchanged out of band",
    )
    verify.add_argument(
        "--rows",
        help="JSON file of delivery rows; defaults to the rows inside the bundle",
    )

    args = parser.parse_args(argv)

    if args.command == "export":
        sources = []
        for source in args.suffix_list_url:
            if os.path.isfile(source):
                sources.append(pathlib.Path(os.path.abspath(source)).as_uri())
            else:
                sources.append(source)
        extractor = TLDExtract(
            suffix_list_urls=tuple(sources),
            include_psl_private_domains=bool(args.include_psl_private_domains),
        )
        bundle = build_bundle(extractor, args.host)
        with open(args.out, "w", encoding="utf-8") as stream:
            json.dump(bundle, stream, ensure_ascii=False, indent=2, sort_keys=True)
        return

    bundle = _read_json(args.bundle)
    rows = _read_json(args.rows) if args.rows else None
    report = verify_bundle(bundle, trusted_commitment=args.commitment, rows=rows)
    json.dump(
        report.to_dict(), sys.stdout, ensure_ascii=False, indent=2, sort_keys=True
    )
    sys.stdout.write("\n")
    if not report.ok:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
