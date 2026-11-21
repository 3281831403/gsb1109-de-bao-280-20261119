"""Dependency recording helpers used by incremental linting.

The linter owns the cache (see :mod:`sqlfluff.core.linter.incremental`), but
templaters need to report dependencies to it. Importing the linter's cache
module from a templater would create a cycle, so templaters report through a
small duck-typed recorder provided by this module.

Dependencies are *observed* while rendering rather than guessed beforehand.
That is what makes reuse precise: a model which reaches one macro through an
intermediate macro is invalidated when that macro changes, while a sibling
macro it never called (or an independent template directory) leaves it
untouched. Each dependency is keyed by its real source, so replacing a search
path with another directory containing a same-named macro changes the identity
even though the macro name is unchanged.

A recorder also tracks whether its dependency set is *complete*. A render whose
dependencies could not all be attributed (for example a macro whose definition
can't be located) is never reused; the linter recomputes it and can explain
why.
"""

from __future__ import annotations

import hashlib
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional


def digest_bytes(data: bytes) -> str:
    """Return a stable digest for bytes."""
    return hashlib.sha256(data).hexdigest()


def digest_text(text: str) -> str:
    """Return a stable digest for text, encoded as UTF-8."""
    return digest_bytes(text.encode("utf-8"))


@dataclass(frozen=True)
class TemplateDependency:
    """A dependency of a render, keyed by its real source."""

    kind: str
    path: str
    content: str

    @property
    def key(self) -> tuple[str, str]:
        """Return the identity of the dependency."""
        return (self.kind, self.path)


@dataclass
class RecordedDependencyRecorder:
    """Collect the dependencies observed while a template renders."""

    dependencies: dict[tuple[str, str], TemplateDependency] = field(
        default_factory=dict
    )
    complete_set: bool = True
    # Why the set (if it is incomplete) could not be proven.
    incomplete_reason: Optional[str] = None
    # Set when a render reached a macro or template whose source couldn't be
    # attributed. Such a render is never reused.
    # The search paths in force for the render, with the files they resolved
    # to. A lookup recomputes these from the current config and compares them,
    # so a retargeted path is noticed even if the old file is unchanged.
    search_paths: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def add_search_path(self, key: str, resolved: list[str]) -> None:
        """Record the files a search path currently resolves to."""
        self.search_paths[key] = tuple(os.path.realpath(path) for path in resolved)

    def add_file(self, path: str) -> TemplateDependency:
        """Record a whole-file dependency."""
        real_path = os.path.realpath(path)
        with open(real_path, "rb") as handle:
            content = digest_bytes(handle.read())
        dependency = TemplateDependency(kind="file", path=real_path, content=content)
        self.dependencies[dependency.key] = dependency
        return dependency

    def add_macro(self, path: str, name: str, digest: str) -> None:
        """Record one macro definition the render actually used."""
        real_path = os.path.realpath(path)
        dependency = TemplateDependency(
            kind="macro", path=f"{real_path}::{name}", content=digest
        )
        self.dependencies[dependency.key] = dependency

    def mark_unproven(self, reason: str) -> None:
        """Record that some dependency could not be attributed."""
        self.complete_set = False
        if self.incomplete_reason is None:
            self.incomplete_reason = reason

    @property
    def dependencies_proven(self) -> bool:
        """Whether every dependency of the render was recorded."""
        return self.complete_set


# The recorder active for the current render, if any. A ContextVar (rather
# than an attribute on the templater) keeps concurrent renders independent.
_current_recorder: ContextVar[Optional[RecordedDependencyRecorder]] = ContextVar(
    "sqlfluff_dependency_recorder", default=None
)


def current_recorder() -> Optional[RecordedDependencyRecorder]:
    """Return the recorder for the render in progress, if any."""
    return _current_recorder.get()


@contextmanager
def recording(recorder: RecordedDependencyRecorder) -> Iterator[None]:
    """Make ``recorder`` active for the duration of the block."""
    token = _current_recorder.set(recorder)
    try:
        yield
    finally:
        _current_recorder.reset(token)


def dependency_still_matches(dependency: TemplateDependency) -> bool:
    """Return whether a recorded dependency still matches its source."""
    if dependency.kind == "file":
        try:
            with open(dependency.path, "rb") as handle:
                return digest_bytes(handle.read()) == dependency.content
        except OSError:
            return False
    if dependency.kind == "macro":
        # Macro dependencies are keyed as "<real path>::<macro name>" and
        # store a digest of that macro's definition. Re-read the file and
        # re-digest only this macro, so a sibling macro changing does not
        # invalidate the render.
        real_path, _, name = dependency.path.rpartition("::")
        try:
            with open(real_path, encoding="utf-8") as handle:
                template = handle.read()
        except OSError:
            return False
        # Parse with a fresh environment: this check doesn't have the render
        # environment and only needs Jinja's default grammar.
        from jinja2 import Environment

        digests = macro_digests_from_source(template, Environment())
        return digests.get(name) == dependency.content
    # Unknown kinds are treated as changed, so the render is recomputed.
    return False


def macro_digests_from_source(template: str, env: Any) -> dict[str, str]:
    """Return a digest of each macro definition in ``template``.

    Jinja does not record end positions on nodes, so a macro's span runs to the
    start of the next macro (or the end of the file). The digest therefore
    covers the macro's own definition, which is enough to notice a change to it
    without invalidating users of sibling macros.
    """
    import jinja2

    try:
        # Parse only: compiling would also run the macro code, and this is
        # called while loading macros which are about to be compiled anyway.
        syntax_tree = env.parse(template)
    except Exception:
        return {}
    macros = sorted(
        syntax_tree.find_all(jinja2.nodes.Macro),
        key=lambda node: (node.lineno, getattr(node, "name", "")),
    )
    line_starts = [0]
    for match in re.finditer(r"\n", template):
        line_starts.append(match.end())
    digests: dict[str, str] = {}
    for idx, macro in enumerate(macros):
        start_line = max(macro.lineno - 1, 0)
        start = line_starts[min(start_line, len(line_starts) - 1)]
        if idx + 1 < len(macros):
            end_line = max(macros[idx + 1].lineno - 1, 0)
            end = line_starts[min(end_line, len(line_starts) - 1)]
        else:
            end = len(template)
        digests[macro.name] = digest_text(template[start:end])
    return digests


def observe_macro_invocation(
    recorder: RecordedDependencyRecorder, macro: Any
) -> None:
    """Record a macro being invoked, using the file it was defined in.

    Macros loaded from a macro file are tagged with that file's real path when
    the templater loads them (see ``JinjaTemplater._tag_macro_provenance``).
    Macros defined in the model itself or injected from config have no tag and
    are covered by the source or config digest instead.

    The definition digest is *re-read* here rather than taken from the tag: the
    tag is attached to a compiled macro which may be reused from Jinja's
    compile cache across renders, so its digest could describe an older
    version of the file.
    """
    origin = getattr(macro, "_sqlfluff_origin", None)
    name = getattr(macro, "name", None)
    if origin is None or not name:
        return
    real_path = origin[0]
    environment = getattr(macro, "_environment", None)
    try:
        with open(real_path, encoding="utf-8") as handle:
            template = handle.read()
    except OSError:
        recorder.mark_unproven(f"macro source {real_path!r} could not be read")
        return
    digests = macro_digests_from_source(template, environment)
    if name not in digests:
        recorder.mark_unproven(
            f"macro {name!r} not found in its source {real_path!r}"
        )
        return
    recorder.add_macro(real_path, name, digests[name])
