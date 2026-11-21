"""Tests for incremental linting (reusing render, parse and rule results).

The scenarios here mirror the kind of change that makes incremental linting
subtle: two template directories defining a same-named macro, a model which
reaches one of them through an intermediate template, and a source-only edit
which leaves the rendered bytes identical while moving source positions.
"""

import pytest

from sqlfluff.core import FluffConfig, Linter
from sqlfluff.core.config import clear_config_caches
from sqlfluff.core.linter import incremental


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class Project:
    """A small project with two independent macro directories.

    Model A and model B live in their own directories, each with its own
    ``.sqlfluff`` pointing at a different macro directory. Both directories
    define a macro with the same name.
    """

    def __init__(self, root):
        self.root = root
        self.macros_a = root / "macros_a"
        self.macros_b = root / "macros_b"
        self.macros_a_alternate = root / "macros_a_alternate"

        _write(
            self.macros_a / "shared.sql",
            "{% macro shape(x) %}A{{ x }}A{% endmacro %}\n"
            "{% macro unused_a() %}unused-a{% endmacro %}\n",
        )
        _write(
            self.macros_b / "shared.sql",
            "{% macro shape(x) %}B{{ x }}B{% endmacro %}\n",
        )
        _write(
            self.macros_a_alternate / "shared.sql",
            "{% macro shape(x) %}ALT{{ x }}ALT{% endmacro %}\n",
        )

        _write(
            root / ".sqlfluff",
            "[sqlfluff]\ndialect = ansi\ntemplater = jinja\n",
        )
        self.model_a = _write(
            root / "model_a" / "model.sql",
            "SELECT '{{ shape(1) }}' AS a\n",
        )
        _write(
            root / "model_a" / ".sqlfluff",
            "[sqlfluff:templater:jinja]\n"
            f"load_macros_from_path = {self.macros_a}\n",
        )
        self.model_b = _write(
            root / "model_b" / "model.sql",
            "SELECT '{{ shape(2) }}' AS b\n",
        )
        _write(
            root / "model_b" / ".sqlfluff",
            "[sqlfluff:templater:jinja]\n"
            f"load_macros_from_path = {self.macros_b}\n",
        )
        self.model_c = _write(
            root / "model_c" / "model.sql",
            "SELECT  1 AS c\n",
        )
        _write(
            root / "model_c" / ".sqlfluff",
            "[sqlfluff:templater:jinja]\n",
        )

    def config(self):
        clear_config_caches()
        return FluffConfig.from_root(
            extra_config_path=str(self.root / ".sqlfluff"),
        )

    def set_model_a_macros(self, path):
        _write(
            self.root / "model_a" / ".sqlfluff",
            "[sqlfluff:templater:jinja]\n" f"load_macros_from_path = {path}\n",
        )
        clear_config_caches()


def _lint(linter, path):
    linted_file, stats = linter.lint_file_incremental(str(path), linter.config)
    return linted_file, stats


@pytest.fixture
def project(tmp_path):
    clear_config_caches()
    return Project(tmp_path)


def test_repeat_run_reuses_every_stage(project):
    """Running twice without a change does no rendering, parsing or ruling."""
    linter = Linter(config=project.config())
    linter.enable_incremental_lint()

    first, first_stats = _lint(linter, project.model_a)
    assert (first_stats.rendered, first_stats.parsed, first_stats.ruled) == (1, 1, 1)

    second, second_stats = _lint(linter, project.model_a)
    assert (second_stats.rendered, second_stats.parsed, second_stats.ruled) == (0, 0, 0)
    assert second_stats.reused_render
    assert second_stats.reused_parse
    assert second_stats.reused_rules
    # The reused result is the full lint result, not merely a cached macro
    # compilation: the violations carry the same source positions.
    assert second.check_tuples() == first.check_tuples()
    assert second.templated_file.templated_str == first.templated_file.templated_str


def test_changing_a_macro_invalidates_only_the_model_using_it(project):
    """A's macro changes: A re-renders, B's independent template does not."""
    linter = Linter(config=project.config())
    linter.enable_incremental_lint()
    first_a, _ = _lint(linter, project.model_a)
    first_b, _ = _lint(linter, project.model_b)
    assert "A1A" in first_a.templated_file.templated_str
    assert "B2B" in first_b.templated_file.templated_str

    _write(
        project.macros_a / "shared.sql",
        "{% macro shape(x) %}AA{{ x }}AA{% endmacro %}\n"
        "{% macro unused_a() %}unused-a{% endmacro %}\n",
    )
    clear_config_caches()

    second_a, stats_a = _lint(linter, project.model_a)
    assert stats_a.rendered == 1
    assert incremental.REASON_DEPENDENCIES_CHANGED in stats_a.reasons
    assert "AA1AA" in second_a.templated_file.templated_str
    _, stats_b = _lint(linter, project.model_b)
    assert stats_b.rendered == 0
    assert stats_b.reused_render


def test_changing_an_unused_macro_does_not_invalidate_a(project):
    """Editing a sibling macro A never reached leaves A's render reusable."""
    linter = Linter(config=project.config())
    linter.enable_incremental_lint()
    _lint(linter, project.model_a)

    _write(
        project.macros_a / "shared.sql",
        "{% macro shape(x) %}A{{ x }}A{% endmacro %}\n"
        "{% macro unused_a() %}changed-but-unused{% endmacro %}\n",
    )
    clear_config_caches()
    _, stats = _lint(linter, project.model_a)
    assert stats.rendered == 0
    assert stats.reused_rules


def test_retargeting_the_search_path_uses_the_new_real_source(project):
    """Retargeted paths resolve to a different file with the same macro name."""
    linter = Linter(config=project.config())
    linter.enable_incremental_lint()
    first, _ = _lint(linter, project.model_a)
    assert "A1A" in first.templated_file.templated_str

    # Point model A at another directory whose macro has the same name. The
    # model source is unchanged, but the macro now comes from a new real file.
    project.set_model_a_macros(project.macros_a_alternate)
    second, stats = _lint(linter, project.model_a)
    assert stats.rendered == 1
    assert incremental.REASON_DEPENDENCIES_CHANGED in stats.reasons
    assert "ALT1ALT" in second.templated_file.templated_str

    # The retargeted identity is stable, so a repeat is reusable.
    _, repeat_stats = _lint(linter, project.model_a)
    assert repeat_stats.rendered == 0

    # Switching back must use the original render, not the alternate one.
    project.set_model_a_macros(project.macros_a)
    back, back_stats = _lint(linter, project.model_a)
    assert "A1A" in back.templated_file.templated_str
    assert back_stats.rendered == 1
    assert incremental.REASON_DEPENDENCIES_CHANGED in back_stats.reasons


def test_changing_rules_config_only_reruns_rules(project):
    """A rule config change re-runs rules, not rendering or parsing."""
    _write(project.model_c, "select  1 AS c\n")
    linter = Linter(config=project.config())
    linter.enable_incremental_lint()
    _lint(linter, project.model_c)

    # Same source and templates, different rule configuration. The default
    # capitalisation policy is "consistent", which is satisfied by the single
    # lowercase keyword above; "upper" makes it a violation.
    _write(
        project.root / "model_c" / ".sqlfluff",
        "[sqlfluff:templater:jinja]\n"
        "[sqlfluff:rules:capitalisation.keywords]\n"
        "capitalisation_policy = upper\n",
    )
    changed = project.config()
    linter.config = changed
    primed, primed_stats = _lint(linter, project.model_c)
    # The render and parse came from the cache because the source and
    # templates are unchanged; only the rules reran.
    assert primed_stats.rendered == 0
    assert primed_stats.parsed == 0
    assert primed_stats.ruled == 1
    assert "CP01" in [check[0] for check in primed.check_tuples()]

    reused, stats = _lint(linter, project.model_c)
    assert stats.rendered == 0
    assert stats.parsed == 0
    assert stats.ruled == 0
    assert reused.check_tuples() == primed.check_tuples()
    assert reused.templated_file.templated_str == primed.templated_file.templated_str


def test_source_position_change_rules_out_whole_result_reuse(project):
    """Identical rendered bytes but a moved source line must not reuse lines."""
    linter = Linter(config=project.config())
    linter.enable_incremental_lint()
    first, _ = _lint(linter, project.model_c)
    templated_before = first.templated_file.templated_str
    lines_before = first.check_tuples()

    # Prepend a Jinja comment which trims the newline that follows it. The
    # rendered bytes are unchanged, but the SQL now starts on source line 2.
    _write(
        project.model_c,
        "{#- note -#}\nSELECT  1 AS c\n",
    )
    clear_config_caches()
    _, stats = _lint(linter, project.model_c)
    second, reused_stats = _lint(linter, project.model_c)
    assert second.templated_file.templated_str.encode() == templated_before.encode()
    # The first run after the edit had to render and re-lint. The second run
    # reused that new result, whose positions are the moved ones.
    assert stats.rendered == 1
    assert stats.ruled == 1
    assert reused_stats.reused_rules
    assert [t[1] for t in second.check_tuples()] != [t[1] for t in lines_before]
    assert second.check_tuples() == [
        (code, line + 1, pos) for code, line, pos in lines_before
    ]


def test_incremental_result_matches_full_lint(project):
    """Every incremental result matches an independent full lint."""
    linter = Linter(config=project.config())
    linter.enable_incremental_lint()
    for model in (project.model_a, project.model_b, project.model_c):
        _lint(linter, model)

    # Prime again so the second pass is fully reused, then compare every file
    # against a linter with no cache (a full run).
    for model in (project.model_a, project.model_b, project.model_c):
        incremental_file, _ = _lint(linter, model)
        full_file = Linter(config=project.config()).lint_string(
            model.read_text(),
            fname=str(model),
            config=project.config().make_child_from_path(str(model)),
        )
        assert incremental_file.check_tuples() == full_file.check_tuples()
        assert (
            incremental_file.templated_file.templated_str
            == full_file.templated_file.templated_str
        )


def test_cache_persists_between_processes(project):
    """A saved cache lets a fresh linter reuse the earlier results."""
    cache_path = project.root / ".sqlfluff-incremental-cache"
    first_linter = Linter(config=project.config())
    first_linter.enable_incremental_lint(str(cache_path))
    first, first_stats = _lint(first_linter, project.model_a)
    first_linter.incremental_cache.save()
    assert cache_path.exists()

    # A brand new linter, as a later process would create, loads the cache.
    second_linter = Linter(config=project.config())
    second_linter.enable_incremental_lint(str(cache_path))
    second, second_stats = _lint(second_linter, project.model_a)
    assert second_stats.rendered == 0
    assert second_stats.parsed == 0
    assert second_stats.ruled == 0
    assert second.check_tuples() == first.check_tuples()


def test_computed_import_target_is_recomputed_and_explained(project):
    """A dependency which can't be proven is recomputed, with a reason."""
    _write(
        project.model_c,
        "{% set name = 'shared.sql' %}\n"
        "{% include name %}\n"
        "SELECT 1 AS c\n",
    )
    _write(
        project.root / "model_c" / ".sqlfluff",
        "[sqlfluff:templater:jinja]\n"
        f"loader_search_path = {project.macros_a}\n",
    )
    linter = Linter(config=project.config())
    linter.enable_incremental_lint()
    _lint(linter, project.model_c)
    _, stats = _lint(linter, project.model_c)
    assert stats.rendered == 1
    assert incremental.REASON_DEPENDENCIES_UNPROVEN in stats.reasons


def test_independent_model_is_not_rerun_when_other_template_changes(project):
    """B shares no template with A, so A's template change leaves B reused."""
    linter = Linter(config=project.config())
    linter.enable_incremental_lint()
    _lint(linter, project.model_a)
    _lint(linter, project.model_b)

    _write(
        project.macros_a / "shared.sql",
        "{% macro shape(x) %}changed{{ x }}{% endmacro %}\n",
    )
    clear_config_caches()
    _, stats_a = _lint(linter, project.model_a)
    _, stats_b = _lint(linter, project.model_b)
    assert stats_a.rendered == 1
    assert stats_b.rendered == 0
    assert stats_b.parsed == 0
    assert stats_b.ruled == 0
