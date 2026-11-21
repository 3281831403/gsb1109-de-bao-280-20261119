"""Tests for lint provenance reporting.

These cover both entry points (file linting and string linting), nested config
precedence, inline directives, rule selection reasons and parameter origins.
They also verify that a report is a snapshot: changing config files after it
is built must not change what the report says.
"""

import pickle
import shutil
from pathlib import Path

import pytest

from sqlfluff.core import FluffConfig, Linter
from sqlfluff.core.config import clear_config_caches

FIXTURE_ROOT = Path("test/fixtures/config/provenance")
ALPHA = FIXTURE_ROOT / "alpha" / "query.sql"
BETA = FIXTURE_ROOT / "beta" / "query.sql"


@pytest.fixture
def scenario_root(tmp_path):
    """Copy the provenance fixture tree so tests can modify it safely."""
    target = tmp_path / "provenance"
    shutil.copytree(FIXTURE_ROOT, target)
    try:
        yield target
    finally:
        clear_config_caches()


@pytest.fixture
def scenario_linter(scenario_root):
    """A linter configured from the scenario root."""
    return Linter(config=FluffConfig.from_path(str(scenario_root)))


def _parameter(report, code, key):
    """Fetch a parameter record from a rule selection."""
    selection = report.rule(code)
    assert selection is not None
    matches = [parameter for parameter in selection.parameters if parameter.key == key]
    assert len(matches) == 1
    return matches[0]


def _source(parameter):
    """Fetch a parameter's winning source, asserting it was recorded."""
    assert parameter.source is not None
    return parameter.source


def test__provenance__file_and_string_entries(scenario_linter):
    """File and string linting report their own config and differ as expected."""
    alpha_source = ALPHA.read_text()

    file_report = scenario_linter.explain_path(str(ALPHA))[0]
    # The inline directive wins over the directory config for the dialect.
    assert file_report.dialect.name == "ansi"
    assert file_report.dialect.source is not None
    assert file_report.dialect.source.kind == "inline"
    assert file_report.dialect.source.path == str(ALPHA)
    assert file_report.dialect.source.line == 1

    # The file route also takes rule selection from the inline directive.
    inline_selection = file_report.rule("RF05")
    assert inline_selection is not None
    assert inline_selection.enabled
    assert any(
        included.reference == "references"
        and included.source is not None
        and included.source.kind == "inline"
        for included in inline_selection.included_by
    )

    # The string route is given the same path and contents. Its config is the
    # caller's config, so it starts from the directory's dialect and rules and
    # then applies the inline directives to the parsing config only. The rule
    # pack is built from the caller config, not the inline-configured parse
    # config, so the dialect and rule selection differ from the file route.
    string_report = scenario_linter.explain_string(alpha_source, fname=str(ALPHA))
    assert string_report.dialect.name == "ansi"
    assert string_report.dialect.source is not None
    assert string_report.dialect.source.kind == "inline"
    string_selection = string_report.rule("RF05")
    assert string_selection is not None
    assert string_selection.enabled
    assert any(
        included.reference == "references"
        and included.source is not None
        and included.source.kind == "file"
        for included in string_selection.included_by
    )


def test__provenance__paths_and_rule_reasons(scenario_linter):
    """Dialect locations, rule group expansion, and parameter keys are reported."""
    report_a = scenario_linter.explain_path(str(ALPHA))[0]
    report_b = scenario_linter.explain_path(str(BETA))[0]

    # Beta inherits the root dialect, and that source is the root `.sqlfluff`.
    assert report_b.dialect.name == "mysql"
    beta_dialect = report_b.dialect.source
    assert beta_dialect is not None
    assert beta_dialect.path.endswith("beta/.sqlfluff")
    assert beta_dialect.key_path == ("core", "dialect")

    # The group selector expands to all reference rules and is the inclusion
    # reason. Both paths select the group from the root config.
    for report in (report_a, report_b):
        selection = report.rule("RF05")
        assert selection is not None
        assert selection.enabled
        assert [item.reference for item in selection.included_by] == ["references"]
        assert set(selection.included_by[0].codes) == {
            "RF01",
            "RF02",
            "RF03",
            "RF04",
            "RF05",
            "RF06",
            "RF07",
        }
        assert selection.excluded_by == ()

    # A rule outside the group is reported as not enabled with no inclusion.
    cp01 = report_a.rule("CP01")
    assert cp01 is not None
    assert not cp01.enabled
    assert cp01.included_by == ()

    # Alpha's specific section sets the same value as the generic section. Both
    # layers are present and the specific section is the final key used.
    alpha_signature = _parameter(report_a, "RF03", "single_table_references")
    assert alpha_signature.value == "qualified"
    assert alpha_signature.inherited is False
    assert len(alpha_signature.layers) == 2
    generic, specific = alpha_signature.layers
    assert generic.inherited is True
    assert generic.source is not None
    assert generic.source.path.endswith("provenance/.sqlfluff")
    assert generic.source.key_path == ("rules", "single_table_references")
    assert specific.inherited is False
    assert specific.source is not None
    assert specific.source.path.endswith("alpha/.sqlfluff")
    assert specific.source.key_path == (
        "rules",
        "references.consistent",
        "single_table_references",
    )

    # Beta inherits the root generic value, then overrides it in its own
    # specific section with a different value. The specific section is last.
    beta_signature = _parameter(report_b, "RF03", "single_table_references")
    assert beta_signature.value == "unqualified"
    assert beta_signature.inherited is False
    assert [layer.inherited for layer in beta_signature.layers] == [True, False]
    assert beta_signature.layers[0].value == "qualified"
    assert beta_signature.source is not None
    assert beta_signature.source.path.endswith("beta/.sqlfluff")


def test__provenance__dual_selectors_and_exclusion():
    """One rule can be selected by two selectors and excluded by one of them."""
    config = FluffConfig.from_string(
        "[sqlfluff]\n"
        "dialect = ansi\n"
        "rules = references,RF05\n"
        "exclude_rules = RF05\n"
        "[sqlfluff:rules]\n"
        "unquoted_identifiers_policy = aliases\n"
    )
    rule_pack = Linter(config=config).get_rulepack(config)
    selection = rule_pack.selection("RF05")
    assert selection is not None
    assert not selection.enabled
    # Both selectors are recorded, and the exclusion is attributed to its
    # reference.
    assert {item.reference for item in selection.included_by} == {
        "references",
        "RF05",
    }
    assert [item.reference for item in selection.excluded_by] == ["RF05"]
    assert "RF05" not in set(rule_pack.codes())


def test__provenance__a_then_b_then_a_file(scenario_linter):
    """A path is linted via file, string, then B and A files again.

    Each report must describe the config used for that entry. In particular
    the string entry's rule pack comes from the caller config while the file
    entry's comes from the file config (after inline directives), which is an
    existing behavioural difference between the two entries.
    """
    alpha_source = ALPHA.read_text()

    file_a_1 = scenario_linter.explain_path(str(ALPHA))[0]
    string_a = scenario_linter.explain_string(alpha_source, fname=str(ALPHA))
    file_b = scenario_linter.explain_path(str(BETA))[0]
    file_a_2 = scenario_linter.explain_path(str(ALPHA))[0]

    # Both dialect reports agree because the inline directive sets it for both
    # entries (the string route processes it too).
    assert file_a_1.dialect == string_a.dialect
    assert file_a_1.dialect.name == "ansi"
    assert file_b.dialect.name == "mysql"
    assert file_a_2.dialect == file_a_1.dialect

    # The file entry's rule pack reflects the inline rule selection, while the
    # string entry's rule pack reflects the caller config.
    assert file_a_1.rule("RF05").included_by[0].source.kind == "inline"
    assert string_a.rule("RF05").included_by[0].source.kind == "file"
    # Repeating the same file entry is stable.
    assert file_a_2.to_dict() == file_a_1.to_dict()

    # B uses its own directory config for both dialect and parameter.
    beta_parameter = _parameter(file_b, "RF03", "single_table_references")
    assert beta_parameter.source is not None
    assert beta_parameter.source.path.endswith("beta/.sqlfluff")


def test__provenance__snapshot_survives_disk_change(scenario_root):
    """A report built before a config update keeps its original provenance."""
    linter = Linter(config=FluffConfig.from_path(str(scenario_root)))
    alpha_config = scenario_root / "alpha" / ".sqlfluff"

    before = linter.explain_path(str(scenario_root / "alpha" / "query.sql"))[0]
    before_parameter = _parameter(before, "RF03", "single_table_references")
    before_source = _source(before_parameter)

    # Update the disk config and clear caches. This must not alter the report
    # already built, but the next lint must see the new value.
    alpha_config.unlink()
    clear_config_caches()

    # The old report still points at the file that was read and still resolves
    # consistently with that run.
    assert before.dialect.name == "ansi"
    assert before_parameter.value == "qualified"
    assert before_source.path.endswith("alpha/.sqlfluff")
    assert before_parameter.layers[-1].source is not None
    assert before_parameter.layers[-1].source.path.endswith("alpha/.sqlfluff")

    after = linter.explain_path(str(scenario_root / "alpha" / "query.sql"))[0]
    after_parameter = _parameter(after, "RF03", "single_table_references")
    # Without alpha's override, the generic root section wins.
    assert after_parameter.value == "qualified"
    assert after_parameter.inherited is True
    assert after_parameter.source is not None
    assert after_parameter.source.path.endswith("provenance/.sqlfluff")
    assert len(after_parameter.layers) == 1


def test__provenance__snapshot_between_config_load_and_rulepack(scenario_root):
    """A config read before a rule pack is built keeps its provenance.

    This is the requested sequence: read A's config, then delete A's override
    and clear the config caches before the rule pack is built. The pack (and
    the report) must still describe the configuration which was read.
    """
    linter = Linter(config=FluffConfig.from_path(str(scenario_root)))
    alpha_path = scenario_root / "alpha" / "query.sql"
    alpha_config_path = scenario_root / "alpha" / ".sqlfluff"

    # This reads A's config (including the inline directives) and parses.
    rendered = linter.render_file(str(alpha_path), linter.config)
    assert rendered.config.get_source("dialect").kind == "inline"

    # Delete the on-disk override and clear the existing config caches before
    # the rule pack is built.
    alpha_config_path.unlink()
    clear_config_caches()

    rule_pack = linter.get_rulepack(config=rendered.config)
    linted_file = linter.lint_rendered(rendered, rule_pack)
    assert linted_file.provenance is not None
    report = linted_file.provenance

    # The dialect and rules still come from the config which was read.
    assert report.dialect.name == "ansi"
    assert report.dialect.source is not None
    assert report.dialect.source.kind == "inline"
    signature = _parameter(report, "RF03", "single_table_references")
    assert signature.inherited is False
    assert signature.source is not None
    assert signature.source.path.endswith("alpha/.sqlfluff")

    # A fresh lint, after the disk update, reports the new source instead.
    after = linter.explain_path(str(alpha_path))[0]
    after_signature = _parameter(after, "RF03", "single_table_references")
    assert after_signature.inherited is True
    assert after_signature.source is not None
    assert after_signature.source.path.endswith("provenance/.sqlfluff")


def test__provenance__report_round_trips(scenario_linter):
    """The report can be pickled and serialised without live rule objects."""
    report = scenario_linter.explain_path(str(ALPHA))[0]
    restored = pickle.loads(pickle.dumps(report))
    assert restored.dialect == report.dialect
    assert restored.rules == report.rules
    assert restored.to_dict() == report.to_dict()


def test__api__explain():
    """The simple API exposes the report for a string."""
    import sqlfluff

    report = sqlfluff.explain("select 1", dialect="ansi", rules=["LT01"])
    assert report["dialect"]["name"] == "ansi"
    assert report["dialect"]["source"]["kind"] == "override"
    assert report["rules"] == ["LT01"]
    assert "LT01" in report["rulepack"]["selections"]
