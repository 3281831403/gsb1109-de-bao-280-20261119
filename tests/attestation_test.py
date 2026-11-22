"""Tests for selective, offline attestation of suffix groupings."""

import copy
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest

import tldextract
from tldextract import attestation
from tldextract.attestation import (
    MODE_PRIVATE,
    MODE_PUBLIC,
    STATUS_MISMATCH,
    STATUS_UNVERIFIABLE,
    STATUS_VERIFIED,
    AttestationError,
    build_bundle,
    rules_commitment,
    verify_bundle,
)

RULES = """test
cloud.test
*.cloud.test
!city.cloud.test
*.wild.test
// ===BEGIN PRIVATE DOMAINS===
tenant.cloud.test
secret.other.test
*.hosted.test
!safe.hosted.test
leased.cloud.test
"""

AUTHORIZED = [
    "city.cloud.test",
    "shop.cloud.test",
    "shop.tenant.cloud.test",
    "tenant.cloud.test",
    "x.tenant.cloud.test",
    "other.test",
]


def _write_rules(tmp_path: Path, text: str = RULES) -> str:
    path = tmp_path / "suffixes.dat"
    path.write_text(text, encoding="utf-8")
    return path.as_uri()


@pytest.fixture
def extractor(tmp_path: Path) -> tldextract.TLDExtract:
    """Load an extractor over only the fixed local test list."""
    return tldextract.TLDExtract(
        cache_dir=None,
        suffix_list_urls=[_write_rules(tmp_path)],
        fallback_to_snapshot=False,
        include_psl_private_domains=True,
    )


def _trusted(extractor: tldextract.TLDExtract) -> str:
    parsed = extractor._get_tld_extractor()
    return rules_commitment(parsed.public_tlds, parsed.private_tlds, parsed.extra_tlds)


def _rows(bundle: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for mode, payload in bundle["modes"].items():
        for record in payload["records"]:
            rows.append(
                {"host": record["host"], "mode": mode, "result": record["result"]}
            )
    return rows


def _row(bundle: Mapping[str, Any], host: str, mode: str) -> dict[str, Any]:
    for record in bundle["modes"][mode]["records"]:
        if record["host"] == host:
            return cast(dict[str, Any], record)
    raise AssertionError(f"no {mode} row for {host}")


def test_valid_bundle_verifies_both_modes(
    extractor: tldextract.TLDExtract,
) -> None:
    """Both granted modes re-derive the original grouping from granted material."""
    bundle = build_bundle(extractor, AUTHORIZED)
    report = verify_bundle(bundle, trusted_commitment=_trusted(extractor))

    assert report.ok
    assert report.commitment_ok
    assert len(report.rows) == len(AUTHORIZED) * 2
    assert {row.status for row in report.rows} == {STATUS_VERIFIED}
    for row in report.rows:
        assert row.computed == row.recorded


def test_both_groupings_are_checked_not_just_the_suffix(
    extractor: tldextract.TLDExtract,
) -> None:
    """A row must carry the organization and tenant grouping, not only a suffix."""
    bundle = build_bundle(extractor, ["shop.tenant.cloud.test"])
    public = _row(bundle, "shop.tenant.cloud.test", MODE_PUBLIC)["result"]
    private = _row(bundle, "shop.tenant.cloud.test", MODE_PRIVATE)["result"]

    # Identical final suffix text, but the grouping under it differs.
    assert public["suffix"] == private["suffix"] == "tenant.cloud.test"
    assert public["is_private"] is False
    assert private["is_private"] is True
    assert public["top_domain_under_registry_suffix"] == "shop.tenant.cloud.test"
    assert private["top_domain_under_registry_suffix"] == "tenant.cloud.test"
    assert public["registry_suffix"] == "tenant.cloud.test"
    assert private["registry_suffix"] == "cloud.test"

    # Tampering with only the organization grouping is caught.
    tampered = copy.deepcopy(bundle)
    _row(tampered, "shop.tenant.cloud.test", MODE_PRIVATE)["result"][
        "top_domain_under_registry_suffix"
    ] = "shop.tenant.cloud.test"
    report = verify_bundle(tampered, trusted_commitment=_trusted(extractor))
    bad = [row for row in report.rows if row.host == "shop.tenant.cloud.test"]
    assert {row.mode for row in bad if row.status == STATUS_MISMATCH} == {MODE_PRIVATE}


def test_altered_host_is_not_silently_reverifiable(
    extractor: tldextract.TLDExtract,
) -> None:
    """Changing a recorded host to an uncovered one must report 'unverifiable'."""
    bundle = build_bundle(extractor, AUTHORIZED)
    tampered = copy.deepcopy(bundle)
    record = _row(tampered, "city.cloud.test", MODE_PUBLIC)
    record["host"] = "brand-new.cloud.test"
    report = verify_bundle(tampered, trusted_commitment=_trusted(extractor))
    new_rows = [row for row in report.rows if row.host == "brand-new.cloud.test"]
    assert len(new_rows) == 1
    assert new_rows[0].status == STATUS_UNVERIFIABLE
    assert new_rows[0].reason == attestation.REASON_HOST_NOT_COVERED
    assert not report.ok


def test_removed_exception_material_exposes_the_unsupported_wildcard(
    extractor: tldextract.TLDExtract,
) -> None:
    """Without exception evidence the benign-looking wildcard result is unproven."""
    bundle = build_bundle(extractor, ["city.cloud.test"])
    # The plain host ``city.cloud.test`` is an exception to ``*.cloud.test``.
    honest = _row(bundle, "city.cloud.test", MODE_PUBLIC)["result"]
    assert honest["suffix"] == "cloud.test"
    assert honest["domain"] == "city"

    tampered = copy.deepcopy(bundle)
    proof = tampered["modes"][MODE_PUBLIC]["proofs"]["city.cloud.test"]
    for step in proof["steps"]:
        step.pop("exception", None)

    report = verify_bundle(tampered, trusted_commitment=_trusted(extractor))
    (row,) = [r for r in report.rows if r.mode == MODE_PUBLIC]
    assert row.status == STATUS_UNVERIFIABLE
    assert row.reason == attestation.REASON_MISSING_EXCEPTION
    assert "wildcard" in row.message


def test_wildcard_result_without_any_wildcard_evidence_is_rejected(
    extractor: tldextract.TLDExtract,
) -> None:
    """Dropping the wildcard branch entirely also fails closed."""
    bundle = build_bundle(extractor, ["shop.cloud.test"])
    tampered = copy.deepcopy(bundle)
    proof = tampered["modes"][MODE_PUBLIC]["proofs"]["shop.cloud.test"]
    for step in proof["steps"]:
        step.pop("wildcard", None)

    report = verify_bundle(tampered, trusted_commitment=_trusted(extractor))
    (row,) = [r for r in report.rows if r.mode == MODE_PUBLIC]
    assert row.status == STATUS_UNVERIFIABLE
    assert row.reason == attestation.REASON_MISSING_WILDCARD


def test_truncated_proof_cannot_claim_a_shorter_suffix(
    extractor: tldextract.TLDExtract,
) -> None:
    """A proof that stops early must not be accepted as a shorter match."""
    bundle = build_bundle(extractor, ["shop.tenant.cloud.test"])
    tampered = copy.deepcopy(bundle)
    proof = tampered["modes"][MODE_PUBLIC]["proofs"]["shop.tenant.cloud.test"]
    proof["steps"] = proof["steps"][:2]

    report = verify_bundle(tampered, trusted_commitment=_trusted(extractor))
    (row,) = [r for r in report.rows if r.mode == MODE_PUBLIC]
    assert row.status == STATUS_UNVERIFIABLE
    assert row.reason == attestation.REASON_PROOF_INVALID


def test_wrong_trusted_commitment_blocks_every_row(
    extractor: tldextract.TLDExtract,
) -> None:
    """The bundle cannot vouch for itself; the out-of-band checksum must match."""
    bundle = build_bundle(extractor, AUTHORIZED)
    report = verify_bundle(bundle, trusted_commitment="0" * 64)

    assert not report.ok
    assert not report.commitment_ok
    assert {row.status for row in report.rows} == {STATUS_UNVERIFIABLE}
    assert {row.reason for row in report.rows} == {
        attestation.REASON_COMMITMENT_MISMATCH
    }


def test_commitment_is_content_addressed_not_path_addressed(
    tmp_path: Path,
) -> None:
    """The same effective rules from different files share one rule version."""
    first = tmp_path / "one.dat"
    second = tmp_path / "two.dat"
    first.write_text(RULES, encoding="utf-8")
    second.write_text("// other header\n" + RULES, encoding="utf-8")
    first_extractor = tldextract.TLDExtract(
        cache_dir=None, suffix_list_urls=[first.as_uri()], fallback_to_snapshot=False
    )
    second_extractor = tldextract.TLDExtract(
        cache_dir=None, suffix_list_urls=[second.as_uri()], fallback_to_snapshot=False
    )

    assert _trusted(first_extractor) == _trusted(second_extractor)

    bundle = build_bundle(first_extractor, ["shop.tenant.cloud.test"])
    assert (
        bundle["rules_version"]
        == build_bundle(second_extractor, ["shop.tenant.cloud.test"])["rules_version"]
    )


def test_unauthorized_private_rules_are_not_disclosed(
    extractor: tldextract.TLDExtract,
) -> None:
    """Proofs for authorized hosts must not carry unrelated private rule text."""
    bundle = build_bundle(extractor, ["shop.tenant.cloud.test"])
    text = json.dumps(bundle, ensure_ascii=False)

    assert "secret.other.test" not in text
    assert "*.hosted.test" not in text
    assert "!safe.hosted.test" not in text
    assert "leased.cloud.test" not in text
    assert "shop.tenant.cloud.test" in text
    # The disclosed tenant rule is the only private rule named.
    assert "tenant.cloud.test" in text


def test_unrelated_private_branch_does_not_appear_even_under_private_mode(
    extractor: tldextract.TLDExtract,
) -> None:
    """Private mode must not dump sibling private branches into the evidence."""
    bundle = build_bundle(extractor, ["secret.other.test"], modes=(MODE_PUBLIC,))
    text = json.dumps(bundle, ensure_ascii=False)

    assert "secret.other.test" in text
    assert "tenant.cloud.test" not in text
    assert "hosted.test" not in text


def test_one_uncovered_row_does_not_block_covered_rows(
    extractor: tldextract.TLDExtract,
) -> None:
    """Independently evidenced rows still verify while another row is uncovered."""
    bundle = build_bundle(extractor, AUTHORIZED)
    rows = _rows(bundle)
    rows.append(
        {
            "host": "unknown.cloud.test",
            "mode": MODE_PUBLIC,
            "result": {"suffix": "cloud.test"},
        }
    )

    report = verify_bundle(bundle, trusted_commitment=_trusted(extractor), rows=rows)
    by_host = {(row.host, row.mode): row for row in report.rows}
    assert by_host[("unknown.cloud.test", MODE_PUBLIC)].status == STATUS_UNVERIFIABLE
    for host in AUTHORIZED:
        assert by_host[(host, MODE_PUBLIC)].status == STATUS_VERIFIED
        assert by_host[(host, MODE_PRIVATE)].status == STATUS_VERIFIED


def test_missing_mode_section_is_reported_per_row(
    extractor: tldextract.TLDExtract,
) -> None:
    """A mode the bundle never exported cannot be re-derived."""
    bundle = build_bundle(extractor, ["shop.tenant.cloud.test"], modes=(MODE_PUBLIC,))
    rows = _rows(bundle) + [
        {
            "host": "shop.tenant.cloud.test",
            "mode": MODE_PRIVATE,
            "result": {"suffix": "tenant.cloud.test"},
        }
    ]

    report = verify_bundle(bundle, trusted_commitment=_trusted(extractor), rows=rows)
    (private_row,) = [row for row in report.rows if row.mode == MODE_PRIVATE]
    assert private_row.status == STATUS_UNVERIFIABLE
    assert private_row.reason == attestation.REASON_MODE_NOT_IN_BUNDLE
    assert any(row.status == STATUS_VERIFIED for row in report.rows)


def test_daily_extraction_is_unaffected(tmp_path: Path) -> None:
    """Building evidence must not change the ordinary extraction interface."""
    extractor = tldextract.TLDExtract(
        cache_dir=None,
        suffix_list_urls=[_write_rules(tmp_path)],
        fallback_to_snapshot=False,
    )
    before = extractor("shop.tenant.cloud.test", include_psl_private_domains=True)
    build_bundle(extractor, ["shop.tenant.cloud.test"])
    after = extractor("shop.tenant.cloud.test", include_psl_private_domains=True)
    assert before == after


def test_fixed_punycode_labels_still_verify(tmp_path: Path) -> None:
    """Decoded rule labels are committed by decoded label, as the extractor does."""
    rules = "test\n// ===BEGIN PRIVATE DOMAINS===\nxn--bcher-kva.test\n"
    extractor = tldextract.TLDExtract(
        cache_dir=None,
        suffix_list_urls=[_write_rules(tmp_path, rules)],
        fallback_to_snapshot=False,
        include_psl_private_domains=True,
    )
    host = "shop.xn--bcher-kva.test"
    bundle = build_bundle(extractor, [host], modes=(MODE_PRIVATE,))
    report = verify_bundle(bundle, trusted_commitment=_trusted(extractor))
    assert report.ok


def test_ipv6_hosts_need_no_rule_material(
    extractor: tldextract.TLDExtract,
) -> None:
    """IPv6 literals resolve before rule lookup and verify without any rules."""
    bundle = build_bundle(extractor, ["[2001:db8::1]"], modes=(MODE_PUBLIC,))
    report = verify_bundle(bundle, trusted_commitment=_trusted(extractor))
    (row,) = report.rows
    assert row.status == STATUS_VERIFIED
    assert row.computed is not None
    assert row.computed["ipv6"] == "2001:db8::1"


def test_ipv4_needs_a_proof_that_no_suffix_applies(
    extractor: tldextract.TLDExtract,
) -> None:
    """An IPv4 literal is only ``ipv4`` when the rules prove no suffix matches."""
    bundle = build_bundle(extractor, ["127.0.0.1"], modes=(MODE_PUBLIC,))
    report = verify_bundle(bundle, trusted_commitment=_trusted(extractor))
    (row,) = report.rows
    assert row.status == STATUS_VERIFIED
    assert row.computed is not None
    assert row.computed["ipv4"] == "127.0.0.1"


def test_empty_hosts_are_rejected(extractor: tldextract.TLDExtract) -> None:
    """A bundle must name at least one real host."""
    with pytest.raises(AttestationError):
        build_bundle(extractor, [])


def test_bundle_does_not_record_the_source_url(tmp_path: Path) -> None:
    """No original machine path or source URL travels with the evidence."""
    uri = _write_rules(tmp_path)
    extractor = tldextract.TLDExtract(
        cache_dir=None, suffix_list_urls=[uri], fallback_to_snapshot=False
    )
    text = json.dumps(build_bundle(extractor, ["shop.cloud.test"]))
    assert uri not in text
    assert str(tmp_path) not in text
    assert "file://" not in text


def test_non_adjacent_absence_neighbours_cannot_hide_a_rule() -> None:
    """A forged absence proof must not skip over a real committed rule."""
    node = attestation._Node()
    labels = sorted((f"p{index}" for index in range(3000)), key=attestation._label_key)
    low, hidden, high = labels[0], labels[1], labels[2]
    forced = next(
        f"q{index}"
        for index in range(200_000)
        if attestation._label_key(low)
        < attestation._label_key(f"q{index}")
        < attestation._label_key(hidden)
    )
    for label in (low, hidden, high):
        attestation._insert(node, label, attestation._ROLE_PUBLIC)
    attestation._seal(node)

    keys = [entry[0] for entry in node.entries]
    low_index = keys.index(attestation._label_key(low))
    high_index = keys.index(attestation._label_key(high))
    assert high_index != low_index + 1

    forged = {
        "kind": "absent",
        "key_hash": attestation._label_key(forced),
        "tree_size": len(keys),
        "left": attestation._entry_proof(node, low_index),
        "right": attestation._entry_proof(node, high_index),
    }
    with pytest.raises(AttestationError, match="not adjacent"):
        attestation._verify_map_proof(forged, forced, node.map_root)


def test_proof_model_matches_extractor_on_all_fields(tmp_path: Path) -> None:
    """Every re-derived field must match the extractor for wildcard-heavy rules."""
    rules = (
        "test\ncom\n*.cloud.test\n!city.cloud.test\n*.wild.test\n"
        "// ===BEGIN PRIVATE DOMAINS===\n"
        "cloud.test\ntenant.cloud.test\n*.hosted.test\n!safe.hosted.test\n"
    )
    extractor = tldextract.TLDExtract(
        cache_dir=None,
        suffix_list_urls=[_write_rules(tmp_path, rules)],
        fallback_to_snapshot=False,
    )
    public = ["test", "com", "*.cloud.test", "!city.cloud.test", "*.wild.test"]
    private = [
        "cloud.test",
        "tenant.cloud.test",
        "*.hosted.test",
        "!safe.hosted.test",
    ]
    model = attestation._build_rules(public, private)
    hosts = [
        "city.cloud.test",
        "shop.cloud.test",
        "safe.hosted.test",
        "x.safe.hosted.test",
        "z.hosted.test",
        "a.b.hosted.test",
        "shop.tenant.cloud.test",
        "tenant.cloud.test",
        "plain.test",
        "deep.plain.test",
        "unknown.suffix",
    ]
    fields = (
        "subdomain",
        "domain",
        "suffix",
        "is_private",
        "registry_suffix",
        "top_domain_under_public_suffix",
        "top_domain_under_registry_suffix",
    )
    for mode, flag in ((MODE_PUBLIC, False), (MODE_PRIVATE, True)):
        for host in hosts:
            proof = attestation._proof_for_host(model, host, mode)
            got = attestation._compute_from_proof(proof)
            want = extractor(host, include_psl_private_domains=flag)
            assert tuple(getattr(got, name) for name in fields) == tuple(
                getattr(want, name) for name in fields
            ), host
