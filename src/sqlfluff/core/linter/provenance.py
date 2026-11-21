"""The report describing how a linting run was configured.

The structures here are deliberately built from records captured while config
was loaded and while the rule pack was built. Reading a report therefore never
touches the filesystem: it describes what was actually used for that run, even
if the underlying files have changed since.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from sqlfluff.core.helpers.provenance import ConfigSource
from sqlfluff.core.rules.base import RulePack, RuleSelection

# How the dialect configuration was provided. These are the origins which can
# set a dialect; a value read from a config file and then overridden in-file
# reports the in-file directive (which is the value finally used).
DIALECT_KINDS = ("default", "file", "inline", "override", "provided", "string")


@dataclass(frozen=True)
class DialectProvenance:
    """Where the dialect used for a linting run was read from.

    Attributes:
        name: The dialect name actually used (e.g. ``"ansi"``).
        source: The config source which supplied the dialect value.
    """

    name: Optional[str]
    source: Optional[ConfigSource]

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-friendly representation."""
        return {
            "name": self.name,
            "source": self.source.to_dict() if self.source else None,
        }


@dataclass(frozen=True)
class RulePackProvenance:
    """A picklable snapshot of why a rule pack contains the rules it does.

    This deliberately holds no rule instances. It is built from a live
    :class:`~sqlfluff.core.rules.base.RulePack` at lint time and can safely be
    returned from a worker process and retained after the pack is discarded.

    Attributes:
        rules: The codes of the rules which ran, sorted.
        selections: Provenance for every rule code considered while building
            the pack, including excluded rules.
        allowlist_source: Where the allowlist was read from.
        denylist_source: Where the denylist was read from.
        config_source: The config source most relevant to rule selection. When
            an explicit allowlist is set this is its source; otherwise it is
            the source of the ``rules`` value which selected everything.
    """

    rules: tuple[str, ...]
    selections: dict[str, "RuleSelection"]
    allowlist_source: Optional[ConfigSource] = None
    denylist_source: Optional[ConfigSource] = None
    config_source: Optional[ConfigSource] = None

    @classmethod
    def from_rulepack(cls, rule_pack: "RulePack") -> "RulePackProvenance":
        """Build a lightweight snapshot from a live rule pack."""
        return cls(
            rules=tuple(sorted(rule_pack.codes())),
            selections=dict(rule_pack.selections),
            allowlist_source=rule_pack.allowlist_source,
            denylist_source=rule_pack.denylist_source,
            config_source=(rule_pack.allowlist_source or rule_pack.denylist_source),
        )

    def codes(self) -> tuple[str, ...]:
        """Return the codes of the rules which ran."""
        return self.rules

    def selection(self, code: str) -> Optional["RuleSelection"]:
        """Return the selection record for a rule code."""
        return self.selections.get(code)

    def sources(self) -> tuple[ConfigSource, ...]:
        """Return the config sources which influenced this pack."""
        sources: dict[tuple[str, ...], ConfigSource] = {}
        for source in (
            self.allowlist_source,
            self.denylist_source,
        ):
            if source is not None:
                sources[source.key_path] = source
        for selection in self.selections.values():
            for parameter in selection.parameters:
                if parameter.source is not None:
                    sources[parameter.source.key_path] = parameter.source
            for item in (*selection.included_by, *selection.excluded_by):
                if item.source is not None:
                    sources[item.source.key_path] = item.source
        return tuple(
            sorted(
                sources.values(),
                key=lambda source: (
                    source.path,
                    source.line if source.line is not None else -1,
                    source.key_path,
                ),
            )
        )

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-friendly representation."""
        return {
            "rules": list(self.rules),
            "allowlist_source": (
                self.allowlist_source.to_dict() if self.allowlist_source else None
            ),
            "denylist_source": (
                self.denylist_source.to_dict() if self.denylist_source else None
            ),
            "config_source": (
                self.config_source.to_dict() if self.config_source else None
            ),
            "selections": {
                code: selection.to_dict()
                for code, selection in sorted(self.selections.items())
            },
        }


@dataclass(frozen=True)
class LintProvenance:
    """The provenance of a single linted file.

    Attributes:
        fname: The name of the linted file (or string entry point label).
        dialect: The dialect used, and where it came from.
        rulepack: The rule selection provenance for this run, including which
            rules ran, why, and where their parameters came from.
        config_sources: The config sources relevant to the dialect and rule
            selection. This is a snapshot; it is not re-read from disk.
    """

    fname: str
    dialect: DialectProvenance
    rulepack: RulePackProvenance
    config_sources: dict[tuple[str, ...], ConfigSource] = field(default_factory=dict)

    @property
    def rules(self) -> list[str]:
        """The codes of the rules which ran."""
        return list(self.rulepack.rules)

    def rule(self, code: str) -> Optional["RuleSelection"]:
        """Return the selection record for a rule code."""
        return self.rulepack.selection(code)

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-friendly representation of the whole report."""
        return {
            "fname": self.fname,
            "dialect": self.dialect.to_dict(),
            "rules": self.rules,
            "rulepack": self.rulepack.to_dict(),
            "config_sources": [
                source.to_dict() for _, source in sorted(self.config_sources.items())
            ],
        }

    # Convenience alias, so callers can use either name.
    as_dict = to_dict


__all__ = (
    "DialectProvenance",
    "LintProvenance",
    "RulePackProvenance",
)
