"""Tests for the dependency observation used by incremental linting."""

import pytest
from jinja2 import Environment

from sqlfluff.core import FluffConfig
from sqlfluff.core.templaters.incremental_support import (
    RecordedDependencyRecorder,
    digest_text,
    macro_digests_from_source,
    recording,
)
from sqlfluff.core.templaters.jinja import JinjaTemplater


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_macro_digests_are_per_definition():
    """Changing one macro does not change its sibling's digest."""
    env = Environment()
    before = macro_digests_from_source(
        "{% macro a() %}one{% endmacro %}\n{% macro b() %}two{% endmacro %}\n",
        env,
    )
    after = macro_digests_from_source(
        "{% macro a() %}ONE{% endmacro %}\n{% macro b() %}two{% endmacro %}\n",
        env,
    )
    assert before.keys() == after.keys() == {"a", "b"}
    assert before["a"] != after["a"]
    assert before["b"] == after["b"]


def _config(macro_path):
    return FluffConfig.from_string(
        "[sqlfluff]\n"
        "dialect = ansi\n"
        "templater = jinja\n"
        "[sqlfluff:templater:jinja]\n"
        f"load_macros_from_path = {macro_path}\n"
    )


def test_recorder_captures_the_macro_a_render_actually_calls(tmp_path):
    """A render which never calls a macro records no dependency on it."""
    macros = _write(
        tmp_path / "macros" / "shared.sql",
        "{% macro used(x) %}U{{ x }}{% endmacro %}\n"
        "{% macro unused() %}N{% endmacro %}\n",
    )
    recorders = []
    templater = JinjaTemplater()
    config = _config(macros)

    for source in ("SELECT '{{ used(1) }}'\n", "SELECT '{{ used(1) }}'\n"):
        recorder = RecordedDependencyRecorder()
        with recording(recorder):
            templater.process(
                in_str=source, fname=str(tmp_path / "model.sql"), config=config
            )
        recorders.append(recorder)

    for recorder in recorders:
        assert recorder.dependencies_proven
        keys = set(recorder.dependencies)
        assert (("macro", f"{macros}::used")) in keys
        assert (("macro", f"{macros}::unused")) not in keys


def test_same_macro_name_in_two_files_is_two_identities(tmp_path):
    """The identity is the real file, not the macro name."""
    first = _write(
        tmp_path / "a" / "shared.sql", "{% macro shape() %}A{% endmacro %}\n"
    )
    second = _write(
        tmp_path / "b" / "shared.sql", "{% macro shape() %}B{% endmacro %}\n"
    )
    dependencies = []
    for macro_file in (first, second):
        recorder = RecordedDependencyRecorder()
        with recording(recorder):
            JinjaTemplater().process(
                in_str="SELECT '{{ shape() }}'\n",
                fname=str(tmp_path / "model.sql"),
                config=_config(macro_file),
            )
        dependencies.append(recorder.dependencies)

    def shape_dependency(dependencies):
        return next(
            dep for key, dep in dependencies.items() if key[1].endswith("::shape")
        )

    first_dep = shape_dependency(dependencies[0])
    second_dep = shape_dependency(dependencies[1])
    assert first_dep.path != second_dep.path
    assert first_dep.content != second_dep.content
