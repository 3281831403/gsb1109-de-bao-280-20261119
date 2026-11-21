"""Support for reusing lint results between runs (incremental linting).

The expensive stages of linting a file are rendering it, parsing the rendered
text and running the rules over the parse tree. Each stage depends on a
different set of inputs:

* Rendering depends on the source text, the templating configuration and the
  templates the source actually reaches (macro files, imported templates, and
  the macros defined in them).
* Parsing depends on the rendered text (byte for byte), the dialect and the
  source-to-rendered mapping, because a parse tree carries source positions.
* Running rules depends on the parse tree, the rule configuration and the
  source mapping used to report positions.

Reusing a later stage is only safe when all of its inputs are unchanged. In
particular, byte-identical rendered text is not enough to reuse a whole lint
result: violations are reported in *source* positions, and the same rendered
text can map back to different source lines (for example when a comment that
swallows a newline is added or moved). This module therefore keeps the
identity of a rendered result (its text) separate from the identity of a
source-located result (text, source text, slicing and rule config).

When it cannot prove that a dependency is unchanged, a stage is recomputed.
The templater reports whether its observed dependency set is complete; a
render whose dependencies could not be enumerated is never reused. Each
decision is recorded in a :class:`StageStats`, so a caller can audit what was
actually rendered, parsed and linted, and why anything was recomputed.

This module is imported by the Jinja templater, so it must not import the
templater package at module scope.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import pickle
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:  # pragma: no cover
    from sqlfluff.core.config import FluffConfig
    from sqlfluff.core.linter.common import ParsedString, RenderedFile
    from sqlfluff.core.templaters import TemplatedFile
    from sqlfluff.core.templaters.incremental_support import (
        RecordedDependencyRecorder,
    )

linter_logger: logging.Logger = logging.getLogger("sqlfluff.linter")

# Schema version for persisted entries. Bump this whenever the meaning of a
# cache key or payload changes, so older entries are ignored rather than
# misinterpreted.
CACHE_SCHEMA_VERSION = 1

# The stages recorded in the audit log.
STAGE_RENDER = "render"
STAGE_PARSE = "parse"
STAGE_RULES = "rules"
STAGES = (STAGE_RENDER, STAGE_PARSE, STAGE_RULES)

# Reasons a stage was recomputed rather than reused.
REASON_MISS = "miss"
REASON_DEPENDENCIES_CHANGED = "dependencies_changed"
REASON_DEPENDENCIES_UNPROVEN = "dependencies_unproven"
REASON_RENDERED_TEXT_CHANGED = "rendered_text_changed"
REASON_MAPPING_CHANGED = "source_mapping_changed"
REASON_RULES_CHANGED = "rules_config_changed"
REASON_FIXING = "fixing"
REASON_DISABLED = "disabled"


def digest_text(text: str) -> str:
    """Return a stable digest for text, encoded as UTF-8."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def digest_bytes(data: bytes) -> str:
    """Return a stable digest for bytes."""
    return hashlib.sha256(data).hexdigest()


def text_digest(text: str) -> str:
    """Return the digest of some text (alias kept for templater use)."""
    return digest_text(text)


_TRANSIENT_CONFIG_KEYS = frozenset(
    ("dialect_obj", "templater_obj", "rule_allowlist", "rule_denylist")
)

# Sections which affect rendering. Rule configuration is deliberately
# excluded so that changing a rule does not force a re-render, and the
# ``rules`` config is not consulted at all.
_RENDER_CONFIG_SECTIONS = ("core", "templater")

# Template search path keys are excluded from the render key. They only say
# where to look: what a render actually depends on is the real file each name
# resolved to (and its contents), which is recorded as an observed dependency.
# Including the path strings would turn a retargeted search path into an
# opaque cache miss instead of the auditable "dependencies changed".
_RENDER_CONFIG_IGNORED_KEYS = frozenset(
    ("load_macros_from_path", "exclude_macros_from_path", "loader_search_path")
)


def _normalise_config_value(
    value: Any, *, drop_keys: frozenset[str] = frozenset()
) -> Any:
    """Convert a config value into something stable to serialise as JSON."""
    if isinstance(value, dict):
        return {
            str(key): _normalise_config_value(val, drop_keys=drop_keys)
            for key, val in value.items()
            if key not in _TRANSIENT_CONFIG_KEYS and key not in drop_keys
        }
    if isinstance(value, (list, tuple)):
        return [_normalise_config_value(val, drop_keys=drop_keys) for val in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    # Anything else (plugin objects, callables) can't be compared reliably.
    return f"<{type(value).__name__}>"


def config_digest(
    config: "FluffConfig",
    sections: Iterable[str],
    *,
    drop_keys: frozenset[str] = frozenset(),
) -> str:
    """Return a digest of the requested sections of a config."""
    payload: dict[str, Any] = {}
    for section in sections:
        payload[section] = _normalise_config_value(
            config.get_section(section), drop_keys=drop_keys
        )
    return digest_text(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    )


def render_config_digest(config: "FluffConfig") -> str:
    """Return a digest of the config which affects rendering."""
    return config_digest(
        config,
        _RENDER_CONFIG_SECTIONS,
        drop_keys=_RENDER_CONFIG_IGNORED_KEYS,
    )


def rules_digest(config: "FluffConfig") -> str:
    """Return a digest of everything the rules read from config."""
    return config_digest(config, ("core", "indentation", "layout", "rules"))


@dataclass
class RenderRecord:
    """A render result, reusable when its dependencies still match."""

    rendered: "RenderedFile"
    dependencies: dict[tuple[str, str], Any] = field(default_factory=dict)
    # Whether the templater proved it observed every dependency of the render.
    proven: bool = False
    incomplete_reason: Optional[str] = None
    # The files each template search path resolved to when the render ran.
    search_paths: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass
class ParseRecord:
    """A parse result, reusable when rendered text and mapping match."""

    rendered_digest: str
    mapping_digest: str
    dialect: str
    parsed: "ParsedString"


@dataclass
class RulesRecord:
    """A rule result, reusable when rendered text, mapping and rules match."""

    rendered_digest: str
    source_digest: str
    mapping_digest: str
    rules_digest: str
    linted_file: Any


@dataclass
class StageStats:
    """The work actually done for one file.

    The counts are what the linter really did, not what it managed to cache.
    ``reasons`` explains every recomputation, in stage order.
    """

    rendered: int = 0
    parsed: int = 0
    ruled: int = 0
    variants_parsed: int = 0
    reused_render: bool = False
    reused_parse: bool = False
    reused_rules: bool = False
    reasons: list[str] = field(default_factory=list)

    def record(self, stage: str, reused: bool, reason: Optional[str] = None) -> None:
        """Record that a stage ran or was reused."""
        if stage == STAGE_RENDER:
            self.reused_render = reused
            if not reused:
                self.rendered += 1
        elif stage == STAGE_PARSE:
            self.reused_parse = reused
            if not reused:
                self.parsed += 1
        elif stage == STAGE_RULES:
            self.reused_rules = reused
            if not reused:
                self.ruled += 1
        if not reused and reason and reason not in self.reasons:
            self.reasons.append(reason)

    def merge(self, other: "StageStats") -> None:
        """Add the counts from another file."""
        self.rendered += other.rendered
        self.parsed += other.parsed
        self.ruled += other.ruled
        self.variants_parsed += other.variants_parsed
        # Across several files, a stage was reused if any file reused it (and
        # the counts above still show how much work was actually done).
        self.reused_render = self.reused_render or other.reused_render
        self.reused_parse = self.reused_parse or other.reused_parse
        self.reused_rules = self.reused_rules or other.reused_rules
        for reason in other.reasons:
            if reason not in self.reasons:
                self.reasons.append(reason)

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly representation."""
        return {
            "rendered": self.rendered,
            "parsed": self.parsed,
            "ruled": self.ruled,
            "variants_parsed": self.variants_parsed,
            "reused_render": self.reused_render,
            "reused_parse": self.reused_parse,
            "reused_rules": self.reused_rules,
            "reasons": list(self.reasons),
        }


def combine_stats(stats: Iterable[StageStats]) -> StageStats:
    """Combine the stats for several files."""
    combined = StageStats()
    for item in stats:
        combined.merge(item)
    return combined


def render_key(source_digest: str, config_digest_value: str) -> str:
    """Return the key under which renders for a source are stored."""
    return digest_text(f"{source_digest}:{config_digest_value}")


def rendered_text_digest(rendered: "RenderedFile") -> str:
    """Return a digest identifying the rendered text of every variant."""
    payload = [
        digest_text(variant.templated_str) for variant in rendered.templated_variants
    ]
    return digest_text(json.dumps(payload))


def mapping_digest(templated_file: Optional["TemplatedFile"]) -> str:
    """Return a digest of a source-to-rendered mapping.

    Equal rendered text with different slicing (for example because a comment
    moved some source lines) deliberately produces a different digest.
    """
    if templated_file is None:
        return digest_text("none")
    payload = {
        "source": digest_text(templated_file.source_str),
        "templated": digest_text(templated_file.templated_str),
        "slices": [
            (
                file_slice.slice_type,
                file_slice.source_slice.start,
                file_slice.source_slice.stop,
                file_slice.templated_slice.start,
                file_slice.templated_slice.stop,
            )
            for file_slice in templated_file.sliced_file
        ],
        "raw": [
            (raw_slice.slice_type, raw_slice.source_idx, raw_slice.raw)
            for raw_slice in templated_file.raw_sliced
        ],
    }
    return digest_text(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    )


def _current_search_path_files(
    config: "FluffConfig", path_key: str
) -> tuple[str, ...]:
    """Return the real files a recorded search path currently resolves to."""
    key, _, path = path_key.partition(":")
    value = config.get_section(("templater", "jinja", key))
    if not value:
        return ()
    if isinstance(value, str):
        entries = [part.strip() for part in value.split(",") if part.strip()]
    else:
        entries = [str(part) for part in value]
    if path not in entries:
        # The path is no longer configured.
        return ()
    if os.path.isfile(path):
        return (os.path.realpath(path),)
    files: list[str] = []
    for dirpath, _, names in os.walk(path):
        for name in names:
            files.append(os.path.realpath(os.path.join(dirpath, name)))
    return tuple(files)


class IncrementalLintCache:
    """A cache of stage results, optionally persisted as a pickle file.

    A missing or unreadable cache is treated as empty, and any error while
    loading or saving is logged and ignored, so that incremental linting can
    never make a lint fail.
    """

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path
        self.renders: dict[str, RenderRecord] = {}
        self.parses: dict[tuple[str, str, str], ParseRecord] = {}
        self.rules: dict[tuple[str, str, str, str], RulesRecord] = {}
        self.loaded_from_disk = False
        if path:
            self._load(path)

    def _load(self, path: str) -> None:
        try:
            with open(path, "rb") as handle:
                payload = pickle.load(handle)
        except FileNotFoundError:
            return
        except Exception as err:  # pragma: no cover - defensive
            linter_logger.warning(
                "Unable to read incremental lint cache %s: %s. Starting fresh.",
                path,
                err,
            )
            return
        if not isinstance(payload, dict):
            return  # pragma: no cover - defensive
        if payload.get("schema") != CACHE_SCHEMA_VERSION:
            linter_logger.info(
                "Ignoring incremental lint cache %s with schema %r.",
                path,
                payload.get("schema"),
            )
            return
        self.renders = payload.get("renders", {}) or {}
        self.parses = payload.get("parses", {}) or {}
        self.rules = payload.get("rules", {}) or {}
        self.loaded_from_disk = True

    def save(self) -> None:
        """Persist the cache, ignoring write failures."""
        if not self.path:
            return
        payload = {
            "schema": CACHE_SCHEMA_VERSION,
            "renders": self.renders,
            "parses": self.parses,
            "rules": self.rules,
        }
        directory = os.path.dirname(os.path.abspath(self.path))
        temp_path = f"{self.path}.{os.getpid()}.tmp"
        try:
            os.makedirs(directory, exist_ok=True)
            with open(temp_path, "wb") as handle:
                pickle.dump(payload, handle, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(temp_path, self.path)
        except Exception as err:  # pragma: no cover - defensive
            linter_logger.warning(
                "Unable to write incremental lint cache %s: %s.", self.path, err
            )
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except OSError:
                pass

    def lookup_render(
        self,
        key: str,
        *,
        current_config: Optional["FluffConfig"] = None,
    ) -> tuple[Optional[RenderRecord], Optional[str]]:
        """Find a reusable render, returning the record and any miss reason.

        Reuse requires that every dependency the render used is still
        unchanged. It also requires that the search paths in force now resolve
        to the same real files, which is what catches a retargeted path that
        happens to contain a same-named macro while the old file still exists.
        """
        record = self.renders.get(key)
        if record is None:
            return None, REASON_MISS
        if not record.proven:
            return None, REASON_DEPENDENCIES_UNPROVEN
        if current_config is not None:
            for path_key, resolved in record.search_paths.items():
                now = _current_search_path_files(current_config, path_key)
                if now != resolved:
                    return None, REASON_DEPENDENCIES_CHANGED
        from sqlfluff.core.templaters.incremental_support import (
            dependency_still_matches,
        )

        for dependency in record.dependencies.values():
            if not dependency_still_matches(dependency):
                return None, REASON_DEPENDENCIES_CHANGED
        return record, None

    def store_render(
        self,
        key: str,
        rendered: "RenderedFile",
        recorder: "RecordedDependencyRecorder",
    ) -> None:
        """Remember a render result and the dependencies it actually used."""
        self.renders[key] = RenderRecord(
            rendered=rendered,
            dependencies=dict(recorder.dependencies),
            proven=recorder.dependencies_proven,
            incomplete_reason=recorder.incomplete_reason,
            search_paths=dict(recorder.search_paths),
        )

    def lookup_parse(
        self, rendered: str, mapping: str, dialect: str
    ) -> Optional[ParseRecord]:
        """Find a parse result for a rendered text, mapping and dialect."""
        return self.parses.get((rendered, mapping, dialect))

    def store_parse(
        self, rendered: str, mapping: str, dialect: str, parsed: "ParsedString"
    ) -> None:
        """Remember a parse result."""
        self.parses[(rendered, mapping, dialect)] = ParseRecord(
            rendered_digest=rendered,
            mapping_digest=mapping,
            dialect=dialect,
            parsed=parsed,
        )

    def lookup_rules(
        self,
        rendered: str,
        source: str,
        mapping: str,
        rules: str,
    ) -> Optional[RulesRecord]:
        """Find a rule result for the given identities."""
        return self.rules.get((rendered, source, mapping, rules))

    def store_rules(
        self,
        rendered: str,
        source: str,
        mapping: str,
        rules: str,
        linted_file: Any,
    ) -> None:
        """Remember a rule result."""
        self.rules[(rendered, source, mapping, rules)] = RulesRecord(
            rendered_digest=rendered,
            source_digest=source,
            mapping_digest=mapping,
            rules_digest=rules,
            linted_file=linted_file,
        )
