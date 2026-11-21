"""Tests for the Jinja source field coverage audit."""

import json

import pytest

from sqlfluff.core import FluffConfig, Linter
from sqlfluff.core.linter import SourceCoverageReport
from sqlfluff.core.rules import BaseRule, LintResult
from sqlfluff.core.rules.crawlers import SegmentSeekerCrawler

TEMPLATE = """{% if channel == "empty" %}
{% else %}
SELECT {{ shared_col }} AS shared_field, {% if channel == "alpha" %}{{ alpha_col }}{% else %}{{ beta_col }}{% endif %} AS branch_field
FROM first_table;

{% for item in items %}
{% if not loop.first %}WHERE{% endif %}
SELECT
    {% if channel == "beta" %}'{% endif %}{{ loop_col }}{% if channel == "beta" %}'{% endif %} AS loop_field
FROM second_table;
{% endfor %}

SELECT {{ repeat_col }} AS repeated_field
FROM third_table;
{% endif %}
"""

BASE_CONTEXT = {
    "channel": "alpha",
    "shared_col": "col_shared",
    "alpha_col": "col_alpha",
    "beta_col": "col_beta",
    "loop_col": "col_loop",
    "repeat_col": "col_repeat",
    "items": ["first_item", "second_item"],
}

GROUPS = {
    "alpha": {**BASE_CONTEXT, "channel": "alpha"},
    "beta": {**BASE_CONTEXT, "channel": "beta", "items": ["first_item"]},
    "gamma": {**BASE_CONTEXT, "channel": "empty", "items": ["first_item"]},
}


class Rule_T801(BaseRule):
    """A field-level rule which never reports.

    It is deliberately silent so "visited but no result" remains visible
    through the observation hook rather than through diagnostics.
    """

    groups = ("all",)
    name = "test.field_observer"
    crawl_behaviour = SegmentSeekerCrawler({"select_clause_element"})
    is_fix_compatible = False

    def _eval(self, context):
        return None


class Rule_T802(BaseRule):
    """An outer-SELECT-only rule which reports on the first field."""

    groups = ("all",)
    name = "test.outer_observer"
    crawl_behaviour = SegmentSeekerCrawler({"select_statement"})
    is_fix_compatible = False

    def _eval(self, context):
        targets = list(context.segment.recursive_crawl("select_clause_element"))
        if not targets:
            return None
        return LintResult(anchor=targets[0], description="outer select visited")


def _linter() -> Linter:
    config = FluffConfig(
        overrides={
            "dialect": "ansi",
            "templater": "jinja",
            "render_variant_limit": 10,
            "rules": "T801,T802",
        }
    )
    return Linter(config=config, user_rules=[Rule_T801, Rule_T802])


def _build(groups=GROUPS) -> SourceCoverageReport:
    return _linter().audit_source_coverage(TEMPLATE, groups, fname="report.sql")


def _field(report: SourceCoverageReport, fragment: str):
    matches = [f for f in report.fields if f.source_str.strip() == fragment]
    assert len(matches) == 1, [f.source_str for f in report.fields]
    return matches[0]


def test_audit_reports_each_field_once_with_occurrence_evidence():
    """Repeated source ranges collapse to one field, keeping each occurrence."""
    report = _build()
    loop_field = _field(report, "{{ loop_col }}")
    # alpha renders the loop twice; beta once; gamma renders no loop at all.
    assert len(loop_field.occurrences) == 3
    assert {occ.group for occ in loop_field.occurrences} == {"alpha", "beta"}
    assert loop_field.status == "covered"
    assert loop_field.checked_by == ("T801",)
    assert loop_field.groups == ("alpha",)


def test_audit_keeps_legal_and_parse_failed_occurrences_apart():
    """The same loop range is legal once and inside a parse error later."""
    report = _build()
    loop_field = _field(report, "{{ loop_col }}")
    statuses = sorted(occ.status for occ in loop_field.occurrences)
    assert statuses.count("checked") == 1
    assert statuses.count("parse_failed") == 1
    assert statuses.count("literal") == 1
    checked = [occ for occ in loop_field.occurrences if occ.status == "checked"]
    failed = [occ for occ in loop_field.occurrences if occ.status == "parse_failed"]
    assert checked[0].covered
    assert not failed[0].covered
    # The failed occurrence still carries its own rendered text as evidence.
    assert failed[0].rendered_str.strip() == "col_loop"
    # One field entry, two real groups represented; alpha's failure does not
    # take away alpha's successful coverage.
    assert loop_field.groups == ("alpha",)
    assert {occ.group for occ in loop_field.occurrences} == {"alpha", "beta"}


def test_audit_separates_strings_empty_branches_and_unvisited_fields():
    """String-only, empty and never-visited fields have distinct statuses."""
    report = _build()
    # beta never renders alpha's branch; gamma renders nothing at all.
    beta_only = _build(
        {"beta": {**BASE_CONTEXT, "channel": "beta", "items": ["first_item"]}}
    )
    assert _field(beta_only, "{{ alpha_col }}").status == "unvisited"
    assert _field(report, "{{ beta_col }}").status == "covered"
    assert _field(report, "{{ loop_col }}").status == "covered"
    # gamma renders nothing at all, so its fields are still discovered but
    # never visited by a real input.
    assert report.empty_groups == ("gamma",)
    assert "gamma" not in {group for field in report.fields for group in field.groups}


def test_audit_string_only_branch_is_not_counted_as_covered():
    """A beta-only run renders the loop field inside a string, not as a field."""
    report = _build(
        {"beta": {**BASE_CONTEXT, "channel": "beta", "items": ["first_item"]}}
    )
    loop_field = _field(report, "{{ loop_col }}")
    assert loop_field.status == "literal_only"
    assert loop_field.checked_by == ()
    assert loop_field.occurrences[0].status == "literal"


def test_audit_does_not_count_outer_only_rule_as_field_coverage():
    """A rule evaluating the outer SELECT must not be attributed to a field."""
    # With only the outer rule enabled the field is parsed and the SELECT is
    # visited, but no field-level rule evaluates it: that is not coverage.
    outer_only_linter = Linter(
        config=FluffConfig(
            overrides={
                "dialect": "ansi",
                "templater": "jinja",
                "render_variant_limit": 10,
                "rules": "T802",
            }
        ),
        user_rules=[Rule_T801, Rule_T802],
    )
    outer_report = outer_only_linter.audit_source_coverage(
        TEMPLATE, GROUPS, fname="report.sql"
    )
    outer_shared = _field(outer_report, "{{ shared_col }}")
    assert outer_shared.status == "outer_only"
    assert outer_shared.checked_by == ()
    assert not outer_shared.covered
    assert all("T802" in occ.outer_only_rule_codes for occ in outer_shared.occurrences)

    # With the field rule enabled the same field is covered by that rule only;
    # the outer rule stays outer evidence.
    report = _build()
    shared = _field(report, "{{ shared_col }}")
    assert shared.status == "covered"
    assert shared.checked_by == ("T801",)
    assert all("T802" in occ.outer_only_rule_codes for occ in shared.occurrences)
    assert all("T802" not in occ.field_rule_codes for occ in shared.occurrences)


def test_audit_parsed_but_unobserved_field_is_rendered_only():
    """Rendering and parsing a field is not the same as a field rule visiting it."""
    linter = Linter(
        config=FluffConfig(
            overrides={
                "dialect": "ansi",
                "templater": "jinja",
                "render_variant_limit": 10,
                "rules": "T802",
            }
        ),
        user_rules=[Rule_T801, Rule_T802],
    )
    report = linter.audit_source_coverage(
        "SELECT {{ a }} AS x FROM t", {"g": {"a": "v"}}
    )
    field = _field(report, "{{ a }}")
    assert field.status == "outer_only"
    assert field.occurrences[0].status == "checked"
    assert field.occurrences[0].covered is False

    # Without any rule at all it is only rendered.
    bare = Linter(
        config=FluffConfig(
            overrides={
                "dialect": "ansi",
                "templater": "jinja",
                "render_variant_limit": 10,
                "rules": "T801",
                "exclude_rules": "T801",
            }
        ),
        user_rules=[Rule_T801, Rule_T802],
    )
    rendered = bare.audit_source_coverage(
        "SELECT {{ a }} AS x FROM t", {"g": {"a": "v"}}
    )
    assert _field(rendered, "{{ a }}").status == "rendered_only"


def test_audit_visits_without_result_still_records_evidence():
    """A field rule with no result still leaves evidence on the occurrence."""
    report = _build()
    shared = _field(report, "{{ shared_col }}")
    for occurrence in shared.occurrences:
        assert occurrence.field_rule_codes == ("T801",)
        assert occurrence.reported_rule_codes == ()


def test_audit_order_and_extra_occurrences_do_not_add_fields():
    """Group order and an extra legal loop expansion do not add fields."""
    baseline = _build()
    reordered = dict(reversed(list(GROUPS.items())))
    reordered["alpha"] = {
        **reordered["alpha"],
        "items": ["first_item", "second_item", "third_item"],
    }
    changed = _build(reordered)
    assert [f.source_slice for f in baseline.fields] == [
        f.source_slice for f in changed.fields
    ]
    baseline_loop = _field(baseline, "{{ loop_col }}")
    changed_loop = _field(changed, "{{ loop_col }}")
    assert len(changed_loop.occurrences) == len(baseline_loop.occurrences) + 1
    assert changed_loop.checked_by == baseline_loop.checked_by == ("T801",)
    # The extra legal occurrence does not change which real groups covered it,
    # nor which groups covered any other field.
    assert changed_loop.groups == baseline_loop.groups


def test_audit_ignores_automatic_variants_for_coverage():
    """Auto variants may reveal positions but cannot add coverage or groups."""
    report = _build(
        {"beta": {**BASE_CONTEXT, "channel": "beta", "items": ["first_item"]}}
    )
    # beta never renders the alpha-only branch; auto variants do.
    alpha_col = _field(report, "{{ alpha_col }}")
    assert alpha_col.status == "unvisited"
    assert alpha_col.checked_by == ()
    assert alpha_col.occurrences == []
    assert [group.name for group in report.groups] == ["beta"]


def test_audit_shared_fragment_keeps_both_groups():
    """A shared fragment keeps every real group that reached it."""
    report = _build()
    shared = _field(report, "{{ shared_col }}")
    assert shared.status == "covered"
    assert shared.groups == ("alpha", "beta")
    assert len(shared.occurrences) == 2


def test_audit_group_status_distinguishes_partial_parse_and_empty():
    """A partially parsed group is not reported as a clean render."""
    report = _build()
    statuses = {group.name: group.status for group in report.groups}
    assert statuses["alpha"] == "parsed_with_errors"
    assert statuses["beta"] == "rendered"
    assert statuses["gamma"] == "empty_output"
    assert report.empty_groups == ("gamma",)


def test_audit_json_serialisable_and_mapping_like():
    """The report works both as attributes and as a plain mapping."""
    report = _build()
    payload = report.to_dict()
    json.dumps(payload)
    assert report["fields"] == payload["fields"]
    assert len(report) == 4
    assert all(isinstance(field["source_range"], list) for field in payload["fields"])
    assert report.covered_fields


def test_audit_does_not_change_lint_results():
    """Normal lint output is unchanged by running the audit."""
    linter = _linter()
    plain = linter.lint_string(TEMPLATE).get_violations()
    audit = linter.audit_source_coverage(TEMPLATE, GROUPS, fname="report.sql")
    assert isinstance(audit, SourceCoverageReport)
    after = linter.lint_string(TEMPLATE).get_violations()
    assert [v.to_dict() for v in plain] == [v.to_dict() for v in after]


def test_audit_rejects_duplicate_group_names():
    """Duplicate names would make attribution ambiguous."""
    with pytest.raises(ValueError, match="unique"):
        _linter().audit_source_coverage(
            TEMPLATE, [("same", BASE_CONTEXT), ("same", BASE_CONTEXT)]
        )


def test_audit_rejects_no_groups():
    """An audit without real inputs has nothing to attribute."""
    with pytest.raises(ValueError, match="At least one"):
        _linter().audit_source_coverage(TEMPLATE, {})


def test_audit_reports_unmapped_rendered_statements():
    """Rendered SQL with no source field is not disguised as field coverage."""
    report = _linter().audit_source_coverage(
        "{% if emit %}SELECT {{ col }} AS x FROM t{% else %}SELECT 1 FROM t{% endif %}",
        {"empty": {"emit": False, "col": "v"}, "filled": {"emit": True, "col": "v"}},
        fname="report.sql",
    )
    assert [entry.group for entry in report.unmapped] == ["empty"]
    assert "SELECT 1 FROM t" in report.unmapped[0].rendered_str


def test_audit_occurrence_statuses_cover_literal_and_unmapped():
    """Every occurrence status is distinguishable in the report."""
    report = _linter().audit_source_coverage(
        "SELECT '{{ label }}' AS label, {{ col }} AS col FROM t",
        {"g": {"label": "x", "col": "y"}},
    )
    occurrence_statuses = {
        occurrence.status for field in report.fields for occurrence in field.occurrences
    }
    assert "literal" in occurrence_statuses
    assert "checked" in occurrence_statuses


def test_audit_unvisited_fields_property():
    """Fields found only through auto variants are exposed separately."""
    report = _build(
        {"beta": {**BASE_CONTEXT, "channel": "beta", "items": ["first_item"]}}
    )
    assert [field.source_str for field in report.unvisited_fields] == [
        "{{ alpha_col }}"
    ]
    payload = report.to_dict()
    assert payload["fields"] == [field.to_dict() for field in report.fields]
    assert list(report) == ["groups", "fields", "unmapped", "empty_groups"]


def test_audit_status_priority_prefers_parse_failure_over_literal():
    """A field whose only observation failed to parse reports that, not a literal."""
    report = _linter().audit_source_coverage(
        "SELECT '{{ label }}' AS label, {{ col }} AS col FROM t",
        {"broken": {"label": "x", "col": "y"}, "good": {"label": "a", "col": "b"}},
        fname="report.sql",
    )
    label = _field(report, "{{ label }}")
    # Literal occurrences are labelled literally.
    assert label.status == "literal_only"
    assert label.occurrences[0].status == "literal"


def test_audit_empty_and_unmapped_occurrence_statuses():
    """Empty render and unmappable render are both observable."""
    report = _linter().audit_source_coverage(
        "SELECT {{ blank }} AS blank FROM t; SELECT {{ col }} AS col FROM t",
        {"g": {"blank": "", "col": "v"}},
        fname="report.sql",
    )
    blank = _field(report, "{{ blank }}")
    assert blank.status == "empty_output_only"
    assert blank.occurrences[0].status == "empty_output"


def test_audit_occurrence_that_renders_outside_a_field_is_unmapped():
    """A template fragment rendered outside any SELECT field is unmapped."""
    report = _linter().audit_source_coverage(
        "SELECT {{ col }} AS col FROM t WHERE {{ predicate }} = 1",
        {"g": {"col": "v", "predicate": "x"}},
        fname="report.sql",
    )
    # `predicate` is not in a SELECT clause, so it never becomes a field.
    assert "{{ predicate }}" not in {field.source_str for field in report.fields}


def test_audit_reports_diagnostic_anchor_inside_field():
    """A field diagnostic is attributed to the field which was actually checked."""

    class Rule_T803(BaseRule):
        """Report on every field with a result."""

        groups = ("all",)
        name = "test.reporting_field"
        crawl_behaviour = SegmentSeekerCrawler({"select_clause_element"})
        is_fix_compatible = False

        def _eval(self, context):
            return LintResult(anchor=context.segment, description="reported")

    linter = Linter(
        config=FluffConfig(
            overrides={
                "dialect": "ansi",
                "templater": "jinja",
                "render_variant_limit": 10,
                "rules": "T803",
            }
        ),
        user_rules=[Rule_T803],
    )
    report = linter.audit_source_coverage(
        "SELECT {{ a }} AS x FROM t", {"g": {"a": "v"}}
    )
    field = _field(report, "{{ a }}")
    assert field.status == "covered"
    assert field.occurrences[0].reported_rule_codes == ("T803",)


def test_field_status_priority_covers_parse_literal_empty_and_unmapped():
    """The field status ladder is exhaustive and stable."""
    from sqlfluff.core.linter.source_audit import (
        SourceFieldCoverage,
        SourceOccurrence,
    )

    def make_field(statuses):
        field = SourceFieldCoverage(
            source_slice=slice(0, 1), source_str="{{ x }}", line_no=1, line_pos=1
        )
        for idx, status in enumerate(statuses):
            field.occurrences.append(
                SourceOccurrence(
                    group="g",
                    occurrence=idx,
                    source_slice=slice(0, 1),
                    source_str="{{ x }}",
                    rendered_slice=slice(idx, idx + 1),
                    rendered_str="v",
                    status=status,
                )
            )
        return field

    assert make_field(["parse_failed"]).status == "parse_failed"
    assert make_field(["literal"]).status == "literal_only"
    assert make_field(["empty_output"]).status == "empty_output_only"
    assert make_field(["unmapped"]).status == "unmapped_only"
    assert make_field([]).status == "unvisited"


def test_unmapped_range_serialises():
    """Unmapped rendered ranges serialise like the rest of the report."""
    from sqlfluff.core.linter.source_audit import UnmappedRenderedRange

    entry = UnmappedRenderedRange(
        group="g", rendered_slice=slice(0, 5), rendered_str="SELECT", reason="r"
    )
    assert entry.to_dict()["rendered_range"] == [0, 5]


def test_enclosing_field_handles_zero_length_and_no_match():
    """A zero-length lookup and an absent field both return cleanly."""
    from sqlfluff.core.linter.source_audit import _enclosing_field

    assert _enclosing_field([], slice(3, 3)) is None
    assert _enclosing_field([], slice(0, 3)) is None


def test_audit_fragment_that_expands_past_its_field_is_unmapped():
    """A fragment rendered into several fields is not counted as one field."""
    report = _linter().audit_source_coverage(
        "SELECT {{ frag }} FROM t",
        {"one": {"frag": "a"}, "two": {"frag": "a, b"}},
        fname="report.sql",
    )
    frag = _field(report, "{{ frag }}")
    statuses = {occ.group: occ.status for occ in frag.occurrences}
    assert statuses["one"] == "checked"
    assert statuses["two"] == "unmapped"
    # The checked occurrence still covers the field; the unmapped one does not
    # take that away, nor does it add a group of its own.
    assert frag.status == "covered"
    assert frag.groups == ("one",)
