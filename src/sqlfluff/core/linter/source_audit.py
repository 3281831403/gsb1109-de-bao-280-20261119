"""Audit which source fields of a Jinja SQL template were actually checked.

The audit answers a narrower question than a normal lint run:

* Only the **first render** of each named real input group counts as input.
  SQLFluff's automatically generated coverage variants are used solely to find
  source fields which the real inputs never visit; they never contribute rule
  coverage or group attribution.
* A field is identified by its **template expression fragment** (e.g.
  ``{{ channel_col }}``), not by the rendered text or the enclosing SELECT
  element. That keeps a fragment which is rendered several times (a loop) or
  in several branches mapped to one source range.
* Coverage requires a field-level rule to have *actually evaluated* a segment
  inside that field. A rule which only evaluates the enclosing SELECT, or a
  rule which reports on a field without evaluating it, does not count.
* Rendered-but-unparsable, rendered-inside-a-string, empty output, unmappable
  rendering and never-visited fields remain separately visible.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional, Union

from sqlfluff.core.linter.common import ParsedVariant, RenderedFile
from sqlfluff.core.rules import RulePack
from sqlfluff.core.templaters import JinjaTemplater
from sqlfluff.core.templaters.base import RawFileSlice, TemplatedFile

if TYPE_CHECKING:  # pragma: no cover
    from sqlfluff.core.config import FluffConfig
    from sqlfluff.core.linter.linter import Linter
    from sqlfluff.core.parser import BaseSegment

    RuleEvaluation = tuple[str, BaseSegment, tuple[Optional[BaseSegment], ...]]


# Occurrence statuses. Each describes one rendered occurrence of one field.
OCCURRENCE_CHECKED = "checked"
OCCURRENCE_PARSE_FAILED = "parse_failed"
OCCURRENCE_LITERAL = "literal"
OCCURRENCE_EMPTY = "empty_output"
OCCURRENCE_UNMAPPED = "unmapped"

# Field statuses. `covered` means at least one occurrence was actually
# evaluated by a field-level rule; the others explain why not.
FIELD_COVERED = "covered"
FIELD_RENDERED = "rendered_only"
FIELD_OUTER_ONLY = "outer_only"
FIELD_PARSE_FAILED = "parse_failed"
FIELD_LITERAL = "literal_only"
FIELD_EMPTY = "empty_output_only"
FIELD_UNMAPPED = "unmapped_only"
FIELD_UNVISITED = "unvisited"

# Group statuses.
GROUP_RENDERED = "rendered"
GROUP_PARSE_PARTIAL = "parsed_with_errors"
GROUP_EMPTY = "empty_output"
GROUP_PARSE_FAILED = "parse_failed"


def _slice_dict(value: slice) -> dict[str, int]:
    """Serialise a slice as a plain start/stop mapping."""
    return {"start": value.start, "stop": value.stop}


def _slice_pair(value: slice) -> tuple[int, int]:
    """Return a slice as a plain tuple."""
    return (value.start, value.stop)


def _overlaps(left: slice, right: slice) -> bool:
    """Whether two half-open slices share at least one position."""
    return left.start < right.stop and right.start < left.stop


@dataclass
class SourceOccurrence:
    """One rendered occurrence of a source field.

    A loop may produce several occurrences from the same source range. Each
    keeps its own rendered range and parse/rule evidence, so a legal
    occurrence and a failed one from the same source range stay distinct.
    """

    group: str
    occurrence: int
    source_slice: slice
    source_str: str
    rendered_slice: slice
    rendered_str: str
    status: str
    field_rule_codes: tuple[str, ...] = ()
    outer_only_rule_codes: tuple[str, ...] = ()
    reported_rule_codes: tuple[str, ...] = ()
    outer_reported_rule_codes: tuple[str, ...] = ()

    @property
    def covered(self) -> bool:
        """Whether a field-level rule actually evaluated this occurrence."""
        return bool(self.field_rule_codes)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation."""
        return {
            "group": self.group,
            "occurrence": self.occurrence,
            "source_slice": _slice_dict(self.source_slice),
            "source_range": list(_slice_pair(self.source_slice)),
            "source": self.source_str,
            "rendered_slice": _slice_dict(self.rendered_slice),
            "rendered_range": list(_slice_pair(self.rendered_slice)),
            "rendered": self.rendered_str,
            "status": self.status,
            "field_rule_codes": list(self.field_rule_codes),
            "outer_only_rule_codes": list(self.outer_only_rule_codes),
            "reported_rule_codes": list(self.reported_rule_codes),
            "outer_reported_rule_codes": list(self.outer_reported_rule_codes),
            "covered": self.covered,
        }


@dataclass
class SourceFieldCoverage:
    """Aggregated coverage for one unique source field range."""

    source_slice: slice
    source_str: str
    line_no: int
    line_pos: int
    occurrences: list[SourceOccurrence] = field(default_factory=list)

    @property
    def checked_by(self) -> tuple[str, ...]:
        """Rule codes which evaluated at least one occurrence of the field."""
        return tuple(
            sorted({code for occ in self.occurrences for code in occ.field_rule_codes})
        )

    @property
    def groups(self) -> tuple[str, ...]:
        """Real input groups which produced a checked occurrence."""
        seen: list[str] = []
        for occ in self.occurrences:
            if occ.covered and occ.group not in seen:
                seen.append(occ.group)
        return tuple(seen)

    @property
    def status(self) -> str:
        """Summarise the strongest evidence available for the field."""
        statuses = {occ.status for occ in self.occurrences}
        if OCCURRENCE_CHECKED in statuses:
            # Parsed as a SELECT field. Whether a *field* rule reached it is
            # separate, so a rendered-only field is not reported as covered.
            if self.checked_by:
                return FIELD_COVERED
            if any(occ.outer_only_rule_codes for occ in self.occurrences):
                return FIELD_OUTER_ONLY
            return FIELD_RENDERED
        if OCCURRENCE_PARSE_FAILED in statuses:
            return FIELD_PARSE_FAILED
        if OCCURRENCE_LITERAL in statuses:
            return FIELD_LITERAL
        if OCCURRENCE_EMPTY in statuses:
            return FIELD_EMPTY
        if OCCURRENCE_UNMAPPED in statuses:
            return FIELD_UNMAPPED
        return FIELD_UNVISITED

    @property
    def covered(self) -> bool:
        """Whether the field was checked by at least one real occurrence."""
        return self.status == FIELD_COVERED

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation."""
        return {
            "source_slice": _slice_dict(self.source_slice),
            "source_range": list(_slice_pair(self.source_slice)),
            "source": self.source_str,
            "line_no": self.line_no,
            "line_pos": self.line_pos,
            "status": self.status,
            "covered": self.covered,
            "checked_by": list(self.checked_by),
            "groups": list(self.groups),
            "occurrences": [occ.to_dict() for occ in self.occurrences],
        }


@dataclass(frozen=True)
class SourceAuditGroup:
    """Per-group rendering and parse summary."""

    name: str
    status: str
    rendered: str
    templated_violations: tuple[str, ...] = ()
    parsing_violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation."""
        return {
            "name": self.name,
            "status": self.status,
            "rendered": self.rendered,
            "templated_violations": list(self.templated_violations),
            "parsing_violations": list(self.parsing_violations),
        }


@dataclass(frozen=True)
class UnmappedRenderedRange:
    """Rendered SQL which could not be attributed to a source field."""

    group: str
    rendered_slice: slice
    rendered_str: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation."""
        return {
            "group": self.group,
            "rendered_slice": _slice_dict(self.rendered_slice),
            "rendered_range": list(_slice_pair(self.rendered_slice)),
            "rendered": self.rendered_str,
            "reason": self.reason,
        }


class SourceCoverageReport(Mapping[str, Any]):
    """The audit report.

    Attribute-addressable (``report.fields``) and a read-only mapping
    (``report["fields"]``). ``to_dict()`` produces a fully JSON-serialisable
    structure for standalone audit tools.
    """

    def __init__(
        self,
        groups: Sequence[SourceAuditGroup],
        fields: Sequence[SourceFieldCoverage],
        unmapped: Sequence[UnmappedRenderedRange] = (),
    ) -> None:
        self.groups = tuple(groups)
        # Stable ordering makes reports diffable regardless of input order.
        self.fields = tuple(
            sorted(fields, key=lambda f: (f.source_slice.start, f.source_slice.stop))
        )
        self.unmapped = tuple(unmapped)

    @property
    def empty_groups(self) -> tuple[str, ...]:
        """Names of groups whose real render produced no SQL."""
        return tuple(g.name for g in self.groups if g.status == GROUP_EMPTY)

    @property
    def unvisited_fields(self) -> tuple[SourceFieldCoverage, ...]:
        """Fields present in the template but not reached by any real input."""
        return tuple(f for f in self.fields if f.status == FIELD_UNVISITED)

    @property
    def covered_fields(self) -> tuple[SourceFieldCoverage, ...]:
        """Fields checked by at least one real occurrence."""
        return tuple(f for f in self.fields if f.status == FIELD_COVERED)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation."""
        return {
            "groups": [group.to_dict() for group in self.groups],
            "fields": [field.to_dict() for field in self.fields],
            "unmapped": [item.to_dict() for item in self.unmapped],
            "empty_groups": list(self.empty_groups),
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(("groups", "fields", "unmapped", "empty_groups"))

    def __len__(self) -> int:
        return 4


@dataclass
class _ParsedGroup:
    """Internal per-group state used while building the report."""

    group: SourceAuditGroup
    templated_file: TemplatedFile
    tree: Optional["BaseSegment"]
    field_segments: list["BaseSegment"]
    unparsable_segments: list["BaseSegment"]
    literal_segments: list["BaseSegment"]
    evaluations: list["RuleEvaluation"]
    violations: list[Any]
    # Source ranges of fields discovered in this group's own real render.
    mapped_fields: set[tuple[int, int]] = field(default_factory=set)


def _field_segments(tree: Optional["BaseSegment"]) -> list["BaseSegment"]:
    """Return parsed SELECT fields from a tree."""
    if tree is None:  # pragma: no cover - only for a totally failed parse
        return []
    return list(tree.recursive_crawl("select_clause_element"))


def _literal_segments(tree: Optional["BaseSegment"]) -> list["BaseSegment"]:
    """Return quoted literals from a tree."""
    if tree is None:  # pragma: no cover
        return []
    return list(tree.recursive_crawl("quoted_literal"))


def _unparsable_segments(tree: Optional["BaseSegment"]) -> list["BaseSegment"]:
    """Return unparsable regions from a tree."""
    if tree is None:  # pragma: no cover
        return []
    return list(tree.recursive_crawl("unparsable"))


def _segment_templated_slice(segment: "BaseSegment") -> Optional[slice]:
    """Return a segment's templated slice, if it has a position."""
    marker = segment.pos_marker
    return marker.templated_slice if marker else None


def _segment_source_slice(segment: "BaseSegment") -> Optional[slice]:
    """Return a segment's source slice, if it has a position."""
    marker = segment.pos_marker
    return marker.source_slice if marker else None


def _contains(outer: "BaseSegment", inner: "BaseSegment") -> bool:
    """Whether ``inner`` is ``outer`` itself or one of its descendants."""
    return inner is outer or bool(outer.path_to(inner))


def _rendered_inside_literal(
    rendered_slice: slice, literal_segments: list["BaseSegment"]
) -> bool:
    """Whether a rendered fragment lies inside a quoted SQL string."""
    return any(
        _overlaps(rendered_slice, literal_slice)
        for seg in literal_segments
        if (literal_slice := _segment_templated_slice(seg)) is not None
    )


def _templated_fragments(templated_file: TemplatedFile) -> list[RawFileSlice]:
    """Return the raw template expression fragments which can be fields.

    Control tags (``{% ... %}``), comments and literal text are excluded; only
    value substitutions (``{{ ... }}``) become field candidates.
    """
    return [
        raw
        for raw in templated_file.raw_sliced
        if raw.slice_type == "templated" and raw.tag is None
    ]


def _candidate_ranges_from_tree(
    tree: Optional["BaseSegment"],
    templated_file: TemplatedFile,
) -> set[tuple[int, int]]:
    """Collect field fragment source ranges from a parsed tree.

    A fragment is a field candidate when it lies inside a SELECT clause but
    not inside an alias expression. The SELECT clause's *source* range spans
    every branch of a conditional expression, so fragments in a branch which
    this particular real input did not render are still discovered (and then
    reported as unvisited). Alias templates are excluded because an alias name
    is not a report field.
    """
    if tree is None:  # pragma: no cover
        return set()
    select_ranges = []
    for clause in tree.recursive_crawl("select_clause"):
        source_slice = _segment_source_slice(clause)
        if source_slice is not None:
            select_ranges.append(source_slice)
    alias_ranges = []
    for alias in tree.recursive_crawl("alias_expression"):
        source_slice = _segment_source_slice(alias)
        if source_slice is not None:
            alias_ranges.append(source_slice)
    ranges: set[tuple[int, int]] = set()
    for fragment in _templated_fragments(templated_file):
        fragment_slice = fragment.source_slice()
        if not any(_overlaps(fragment_slice, clause) for clause in select_ranges):
            continue
        if any(_overlaps(fragment_slice, alias) for alias in alias_ranges):
            continue
        ranges.add(_slice_pair(fragment_slice))
    return ranges


def _enclosing_field(
    field_segments: list["BaseSegment"], rendered_slice: slice
) -> Optional["BaseSegment"]:
    """Find the parsed SELECT field which contains a rendered position."""
    candidates = []
    for segment in field_segments:
        segment_templated = _segment_templated_slice(segment)
        if segment_templated is None:  # pragma: no cover
            continue
        if (
            segment_templated.start <= rendered_slice.start
            and rendered_slice.stop <= segment_templated.stop
        ):
            candidates.append(segment)
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda seg: (
            (_segment_templated_slice(seg) or slice(0, 0)).stop
            - (_segment_templated_slice(seg) or slice(0, 0)).start
        ),
    )


def _occurrences_for_field(
    source_slice: slice,
    *,
    source_str: str,
    templated_file: TemplatedFile,
    group: str,
    field_segments: list["BaseSegment"],
    unparsable_segments: list["BaseSegment"],
    literal_segments: list["BaseSegment"],
) -> list[SourceOccurrence]:
    """Build one occurrence per rendering of a template field fragment."""
    occurrences: list[SourceOccurrence] = []
    for idx, entry in enumerate(templated_file.sliced_file):
        if _slice_pair(entry.source_slice) != _slice_pair(source_slice):
            continue
        rendered_slice = entry.templated_slice
        rendered_str = templated_file.templated_str[rendered_slice]
        inside_literal = _rendered_inside_literal(rendered_slice, literal_segments)
        if rendered_slice.start == rendered_slice.stop:
            # An empty render is its own evidence even when it sits where a
            # field would otherwise be. It cannot be checked as a field.
            status = OCCURRENCE_EMPTY
        elif inside_literal:
            status = OCCURRENCE_LITERAL
        elif any(
            _overlaps(rendered_slice, unparsable_slice)
            for seg in unparsable_segments
            if (unparsable_slice := _segment_templated_slice(seg)) is not None
        ):
            status = OCCURRENCE_PARSE_FAILED
        elif _enclosing_field(field_segments, rendered_slice) is not None:
            status = OCCURRENCE_CHECKED
        else:
            status = OCCURRENCE_UNMAPPED
        occurrences.append(
            SourceOccurrence(
                group=group,
                occurrence=len(occurrences),
                source_slice=source_slice,
                source_str=source_str,
                rendered_slice=rendered_slice,
                rendered_str=rendered_str,
                status=status,
            )
        )
    return occurrences


def _attribute_rule_evidence(
    occurrences: list[SourceOccurrence],
    field_segments: list["BaseSegment"],
    evaluations: list["RuleEvaluation"],
    violations: list[Any],
) -> None:
    """Attach field/outer rule evidence to checked occurrences in place."""
    for occurrence in occurrences:
        if occurrence.status != OCCURRENCE_CHECKED:
            continue
        segment = _enclosing_field(field_segments, occurrence.rendered_slice)
        if segment is None:  # pragma: no cover - status would not be checked
            continue

        field_rules: set[str] = set()
        outer_rules: set[str] = set()
        for code, evaluated, _anchors in evaluations:
            if _contains(segment, evaluated):
                field_rules.add(code)
            elif _contains(evaluated, segment):
                outer_rules.add(code)

        reported: set[str] = set()
        outer_reported: set[str] = set()
        for violation in violations:
            error_segment = getattr(violation, "segment", None)
            error_code = getattr(getattr(violation, "rule", None), "code", None)
            if error_segment is None or error_code is None:  # pragma: no cover
                continue
            # A diagnostic whose anchor is elsewhere in the same SELECT must
            # not be attributed to this field. Only an anchor inside the field
            # is evidence about the field itself.
            if not _contains(segment, error_segment):
                continue
            if error_code in field_rules:
                reported.add(error_code)
            else:
                # A rule which reports on a field it did not evaluate is kept
                # visible, but never counts as field coverage.
                outer_reported.add(error_code)

        occurrence.field_rule_codes = tuple(sorted(field_rules))
        occurrence.outer_only_rule_codes = tuple(sorted(outer_rules - field_rules))
        occurrence.reported_rule_codes = tuple(sorted(reported))
        occurrence.outer_reported_rule_codes = tuple(sorted(outer_reported))


def _occurrence_sort_key(
    occurrence: SourceOccurrence,
) -> tuple[int, int, str, int]:
    """Stable ordering for occurrence evidence."""
    return (
        occurrence.source_slice.start,
        occurrence.source_slice.stop,
        occurrence.group,
        occurrence.occurrence,
    )


class SourceAuditor:
    """Build a :class:`SourceCoverageReport` for a Jinja SQL template."""

    def __init__(
        self,
        linter: "Linter",
        config: "FluffConfig",
        rule_pack: RulePack,
    ) -> None:
        self.linter = linter
        self.config = config
        self.rule_pack = rule_pack

    def _parse_templated(
        self,
        templated_file: TemplatedFile,
        templater_violations: list[Any],
        fname: str,
        source_str: str,
    ) -> ParsedVariant:
        """Lex and parse exactly one templated file (never extra variants)."""
        rendered = RenderedFile(
            [templated_file],
            templater_violations,
            self.config,
            {},
            fname,
            "utf8",
            source_str,
        )
        parsed = self.linter.parse_rendered(rendered)
        return parsed.parsed_variants[0]

    def _render_group(
        self, in_str: str, fname: str, context: Mapping[str, Any]
    ) -> tuple[TemplatedFile, list[Any]]:
        """Render one named input group using the Jinja templater."""
        templater = JinjaTemplater(override_context=dict(context))
        return templater.process(in_str=in_str, fname=fname, config=self.config)

    def _auto_variant_candidates(
        self, in_str: str, fname: str, context: Mapping[str, Any]
    ) -> set[tuple[int, int]]:
        """Discover field ranges from automatic coverage variants only.

        These variants never contribute coverage; they only reveal source
        ranges which the real inputs may leave unvisited.
        """
        templater = JinjaTemplater(override_context=dict(context))
        candidates: set[tuple[int, int]] = set()
        for variant, _violations in templater.process_with_variants(
            in_str=in_str, fname=fname, config=self.config
        ):
            parsed = self._parse_templated(variant, [], fname, in_str)
            candidates |= _candidate_ranges_from_tree(parsed.tree, variant)
        return candidates

    def _lint_group(
        self, tree: "BaseSegment", templated_file: TemplatedFile, fname: str
    ) -> tuple[list[Any], list["RuleEvaluation"]]:
        """Run the configured rules, capturing actual evaluation anchors."""
        evaluations: list["RuleEvaluation"] = []

        def observer(
            code: str,
            evaluated: "BaseSegment",
            anchors: tuple[Optional["BaseSegment"], ...],
        ) -> None:
            evaluations.append((code, evaluated, anchors))

        _, violations, _, _ = self.linter.lint_fix_parsed(
            tree,
            self.config,
            self.rule_pack,
            fix=False,
            fname=fname,
            templated_file=templated_file,
            evaluation_observer=observer,
        )
        return violations, evaluations

    def build(
        self,
        in_str: str,
        groups: Union[
            Mapping[str, Mapping[str, Any]],
            Sequence[tuple[str, Mapping[str, Any]]],
        ],
        fname: str = "<string>",
    ) -> SourceCoverageReport:
        """Build the audit report for the given named input groups."""
        group_items = (
            list(groups.items()) if isinstance(groups, Mapping) else list(groups)
        )
        if not group_items:
            raise ValueError("At least one named input group is required for an audit.")
        names = [name for name, _ in group_items]
        if len(set(names)) != len(names):
            raise ValueError("Input group names must be unique.")

        group_reports: list[SourceAuditGroup] = []
        parsed_groups: list[_ParsedGroup] = []
        candidates: set[tuple[int, int]] = set()
        line_positions: dict[tuple[int, int], tuple[int, int]] = {}

        for name, context in group_items:
            templated_file, templater_violations = self._render_group(
                in_str, fname, context
            )
            rendered = templated_file.templated_str

            if not rendered.strip():
                # An empty render is separate from both successful inspection
                # and a parse failure. Any templater diagnostics are kept
                # alongside it so the reason remains visible.
                group_reports.append(
                    SourceAuditGroup(
                        name=name,
                        status=GROUP_EMPTY,
                        rendered=rendered,
                        templated_violations=tuple(
                            str(v) for v in templater_violations
                        ),
                    )
                )
                parsed_groups.append(
                    _ParsedGroup(
                        group=group_reports[-1],
                        templated_file=templated_file,
                        tree=None,
                        field_segments=[],
                        unparsable_segments=[],
                        literal_segments=[],
                        evaluations=[],
                        violations=[],
                    )
                )
                # Auto variants still reveal template fields so an empty branch
                # does not silently hide them.
                candidates |= self._auto_variant_candidates(in_str, fname, context)
                continue

            parsed = self._parse_templated(
                templated_file, templater_violations, fname, in_str
            )
            tree = parsed.tree
            field_segments = _field_segments(tree)
            unparsable_segments = _unparsable_segments(tree)
            literal_segments = _literal_segments(tree)
            if tree is None:  # pragma: no cover - parsed variant normally has one
                group_status = GROUP_PARSE_FAILED
            elif parsed.parsing_violations:
                # A partially parsed group keeps its usable tree; report the
                # partial failure distinctly rather than as a clean render.
                group_status = GROUP_PARSE_PARTIAL
            else:
                group_status = GROUP_RENDERED
            group_reports.append(
                SourceAuditGroup(
                    name=name,
                    status=group_status,
                    rendered=rendered,
                    templated_violations=tuple(str(v) for v in templater_violations),
                    parsing_violations=tuple(str(v) for v in parsed.parsing_violations),
                )
            )
            group_fields = _candidate_ranges_from_tree(tree, templated_file)
            candidates |= group_fields
            if tree is not None:
                violations, evaluations = self._lint_group(tree, templated_file, fname)
            else:  # pragma: no cover - a parsed variant normally carries a tree
                violations, evaluations = [], []
            parsed_groups.append(
                _ParsedGroup(
                    group=group_reports[-1],
                    templated_file=templated_file,
                    tree=tree,
                    field_segments=field_segments,
                    unparsable_segments=unparsable_segments,
                    literal_segments=literal_segments,
                    evaluations=evaluations,
                    violations=violations,
                    mapped_fields=group_fields,
                )
            )
            candidates |= self._auto_variant_candidates(in_str, fname, context)

        for start, stop in candidates:
            line_positions[(start, stop)] = self._line_pos_for_source(in_str, start)

        fields: dict[tuple[int, int], SourceFieldCoverage] = {
            key: SourceFieldCoverage(
                source_slice=slice(key[0], key[1]),
                source_str=in_str[key[0] : key[1]],
                line_no=line_positions[key][0],
                line_pos=line_positions[key][1],
            )
            for key in candidates
        }

        unmapped: list[UnmappedRenderedRange] = []
        for parsed_group in parsed_groups:
            if parsed_group.group.status == GROUP_EMPTY:
                continue
            for key, field_coverage in fields.items():
                occurrences = _occurrences_for_field(
                    field_coverage.source_slice,
                    source_str=field_coverage.source_str,
                    templated_file=parsed_group.templated_file,
                    group=parsed_group.group.name,
                    field_segments=parsed_group.field_segments,
                    unparsable_segments=parsed_group.unparsable_segments,
                    literal_segments=parsed_group.literal_segments,
                )
                if not occurrences:
                    continue
                _attribute_rule_evidence(
                    occurrences,
                    parsed_group.field_segments,
                    parsed_group.evaluations,
                    parsed_group.violations,
                )
                field_coverage.occurrences.extend(occurrences)
            unmapped.extend(self._unmapped_ranges(parsed_group))

        for field_coverage in fields.values():
            field_coverage.occurrences.sort(key=_occurrence_sort_key)

        return SourceCoverageReport(group_reports, list(fields.values()), unmapped)

    @staticmethod
    def _line_pos_for_source(source_str: str, start: int) -> tuple[int, int]:
        """Compute a 1-based line and position for a source offset."""
        line_no = source_str.count("\n", 0, start) + 1
        last_newline = source_str.rfind("\n", 0, start)
        return line_no, start - last_newline

    @staticmethod
    def _unmapped_ranges(
        parsed_group: _ParsedGroup,
    ) -> list[UnmappedRenderedRange]:
        """Find rendered statements which contain no mapped field at all."""
        if parsed_group.tree is None:  # pragma: no cover
            return []
        templated_file = parsed_group.templated_file
        # Only fields which came from a template fragment and rendered in this
        # group count as mapped. A fixed literal field (e.g. ``SELECT 1``) is
        # rendered SQL, not a mapped source field.
        field_ranges = [
            entry.templated_slice
            for entry in templated_file.sliced_file
            if _slice_pair(entry.source_slice) in parsed_group.mapped_fields
            and entry.templated_slice.start != entry.templated_slice.stop
        ]
        unmapped: list[UnmappedRenderedRange] = []
        for statement in parsed_group.tree.recursive_crawl("statement"):
            rendered_slice = _segment_templated_slice(statement)
            if (
                rendered_slice is None or rendered_slice.start == rendered_slice.stop
            ):  # pragma: no cover - a statement normally has rendered SQL
                continue
            if any(
                _overlaps(rendered_slice, field_range) for field_range in field_ranges
            ):
                continue
            unmapped.append(
                UnmappedRenderedRange(
                    group=parsed_group.group.name,
                    rendered_slice=rendered_slice,
                    rendered_str=templated_file.templated_str[rendered_slice],
                    reason="rendered statement contains no mapped source field",
                )
            )
        return unmapped


def audit_source_coverage(
    linter: "Linter",
    in_str: str,
    groups: Union[
        Mapping[str, Mapping[str, Any]],
        Sequence[tuple[str, Mapping[str, Any]]],
    ],
    fname: str = "<string>",
    config: Optional["FluffConfig"] = None,
) -> SourceCoverageReport:
    """Audit source field coverage for a Jinja SQL template.

    Args:
        linter: The linter whose configured (and user-supplied) rules should be
            observed. Only rules in the linter's effective rule pack are run.
        in_str: The raw Jinja SQL template.
        groups: Named real input contexts, as a mapping of name to context or a
            sequence of ``(name, context)`` pairs. Order does not affect
            attribution.
        fname: A filename used for diagnostics.
        config: An optional config override used for rendering, parsing and
            rule selection.

    Returns:
        :class:`SourceCoverageReport`: one entry per unique source field range,
        with per-occurrence evidence for every real render.
    """
    cfg = (config or linter.config).copy()
    # The audit is about whether a rule *reached* a field, not about which
    # findings a user chose to ignore. Keep findings anchored in templated
    # areas observable so a visit/report is not hidden by the normal lint
    # convenience filter. Normal lint behaviour is untouched.
    cfg.set_value(["ignore_templated_areas"], False)
    rule_pack = linter.get_rulepack(config=cfg)
    auditor = SourceAuditor(linter, cfg, rule_pack)
    return auditor.build(in_str, groups, fname=fname)
