"""Helpers for recording the origin of configuration values.

These types live in the helpers layer so that both the configuration and rule
layers can describe sources without importing each other. The config layer
builds the source maps; the rule layer reads them to explain rule selection.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Optional

# Stable labels for sources which are not real files.
DEFAULT_PATH = "<default>"
OVERRIDE_PATH = "<override>"
PROVIDED_PATH = "<provided config>"
STRING_PATH = "<config string>"
RUNTIME_PATH = "<runtime>"
UNKNOWN_PATH = "<unknown>"


@dataclass(frozen=True)
class ConfigSource:
    """The origin of a single configuration value.

    Args:
        path: The file path, or one of the well known labels such as
            ``"<default>"`` or ``"<override>"``.
        section: The config section path, excluding the final key. For example
            ``("rules", "references.consistent")``.
        key: The final key in the config section.
        line: For in-file directives, the 1-based source line.
        kind: One of ``file``, ``inline``, ``override``, ``default``,
            ``provided``, ``string``, ``runtime`` or ``unknown``.
    """

    path: str
    section: tuple[str, ...] = ()
    key: str = ""
    line: Optional[int] = None
    kind: str = "file"

    @property
    def key_path(self) -> tuple[str, ...]:
        """Return the full section and key path."""
        return self.section + (self.key,) if self.key else self.section

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-friendly representation."""
        return {
            "path": self.path,
            "section": list(self.section),
            "key": self.key,
            "line": self.line,
            "kind": self.kind,
        }

    def __str__(self) -> str:
        location = self.path
        if self.line is not None:
            location = f"{location}:{self.line}"
        if self.key:
            return f"{location} [{'.'.join(self.key_path)}]"
        return location


def source_for_key(
    key_path: tuple[str, ...],
    path: str,
    kind: str = "file",
    line: Optional[int] = None,
) -> ConfigSource:
    """Build a :class:`ConfigSource` for a full key path."""
    assert key_path, "A config source requires a key path."
    return ConfigSource(
        path=path,
        section=key_path[:-1],
        key=key_path[-1],
        line=line,
        kind=kind,
    )


def sources_from_mapping(
    config: Mapping[str, object],
    path: str,
    kind: str,
) -> dict[tuple[str, ...], ConfigSource]:
    """Build source records for every leaf value in a nested config dict."""
    sources: dict[tuple[str, ...], ConfigSource] = {}
    for key_path, _ in iter_leaf_records(config):
        sources[key_path] = source_for_key(key_path, path, kind)
    return sources


def iter_leaf_records(
    config: Mapping[str, object], prefix: tuple[str, ...] = ()
) -> Iterable[tuple[tuple[str, ...], object]]:
    """Iterate leaf records of a nested config mapping.

    Dicts are treated as sections. Lists and scalars are values.

    Args:
        config: The mapping to walk.
        prefix: The key path of the mapping, used during recursion.
    """
    for key, value in config.items():
        key_path = prefix + (key,)
        if isinstance(value, dict):
            # Nested config sections are traversed; empty sections carry no
            # value and so produce no record.
            yield from iter_leaf_records(value, key_path)
        else:
            yield key_path, value


def merge_sources(
    *sources: Mapping[tuple[str, ...], ConfigSource],
) -> dict[tuple[str, ...], ConfigSource]:
    """Merge source maps in precedence order (later values win)."""
    merged: dict[tuple[str, ...], ConfigSource] = {}
    for source_map in sources:
        merged.update(source_map)
    return merged


def sources_to_records(
    sources: Mapping[tuple[str, ...], ConfigSource],
    kinds: Optional[Iterable[str]] = None,
) -> tuple[ConfigSource, ...]:
    """Return sources as a deterministically ordered tuple.

    Args:
        sources: A mapping of key paths to sources.
        kinds: If provided, only include sources with one of these kinds.
    """
    kind_set = set(kinds) if kinds is not None else None
    selected = [
        source
        for source in sources.values()
        if kind_set is None or source.kind in kind_set
    ]
    return tuple(
        sorted(
            selected,
            key=lambda source: (
                source.path,
                source.line if source.line is not None else -1,
                source.key_path,
            ),
        )
    )


__all__ = (
    "ConfigSource",
    "DEFAULT_PATH",
    "OVERRIDE_PATH",
    "PROVIDED_PATH",
    "STRING_PATH",
    "RUNTIME_PATH",
    "UNKNOWN_PATH",
    "iter_leaf_records",
    "merge_sources",
    "source_for_key",
    "sources_from_mapping",
    "sources_to_records",
)
