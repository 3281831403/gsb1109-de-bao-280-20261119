"""Source coverage audit API."""

from collections.abc import Mapping, Sequence
from typing import Any, Optional, Union

from sqlfluff.core import FluffConfig, Linter
from sqlfluff.core.linter.source_audit import (
    SourceCoverageReport,
    audit_source_coverage,
)


def audit(
    sql: str,
    groups: Union[
        Mapping[str, Mapping[str, Any]],
        Sequence[tuple[str, Mapping[str, Any]]],
    ],
    dialect: Optional[str] = None,
    rules: Optional[list[str]] = None,
    exclude_rules: Optional[list[str]] = None,
    user_rules: Optional[list[type[Any]]] = None,
    config: Optional[FluffConfig] = None,
    config_path: Optional[str] = None,
    fname: str = "<string input>",
) -> SourceCoverageReport:
    """Report which template fields real input groups actually had checked.

    Args:
        sql: The raw Jinja SQL template.
        groups: Named real input contexts, as a mapping of name to context or a
            sequence of ``(name, context)`` pairs.
        dialect: The SQL dialect. Defaults to ``ansi`` when no config is given.
        rules: Rule references to run and observe.
        exclude_rules: Rule references to exclude.
        user_rules: Rule classes to register (e.g. audit test rules).
        config: An optional config object, taking precedence over ``dialect``,
            ``rules`` and ``exclude_rules``.
        config_path: An optional path to a ``.sqlfluff`` config.
        fname: A filename used for diagnostics.

    Returns:
        A :class:`SourceCoverageReport`. Normal ``lint``/``fix`` output is
        unaffected.
    """
    # Build a config just like the simple API does, so audit and lint resolve
    # the same templater and dialect settings.
    from sqlfluff.api.simple import get_simple_config

    if config is not None:
        cfg = config
    else:
        cfg = get_simple_config(
            dialect=dialect,
            rules=rules,
            exclude_rules=exclude_rules,
            config_path=config_path,
        )

    linter = Linter(config=cfg, user_rules=user_rules)
    return audit_source_coverage(linter, sql, groups, fname=fname, config=cfg)


__all__ = ("audit",)
