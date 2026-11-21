# Source Coverage Audit

Normal lint output answers "what did SQLFluff report?". It does not answer
"which fields of the source template did a rule actually inspect, for the
inputs we really use?". The source coverage audit answers the second question
and keeps it separate from the first, so the lint CLI output is unchanged.

```python
from sqlfluff.core import FluffConfig, Linter

linter = Linter(
    config=FluffConfig(
        overrides={"dialect": "ansi", "templater": "jinja", "rules": "T801"}
    ),
    user_rules=[MyFieldRule],
)
report = linter.audit_source_coverage(
    template_sql,
    {
        "search": {"channel": "search", "metrics": ["clicks", "spend"]},
        "display": {"channel": "display", "metrics": ["clicks"]},
        "silent": {"channel": "none"},
    },
    fname="ads_report.sql",
)
```

Each named group is a **real** set of template inputs. Only the first render
of each group is treated as real input. SQLFluff's automatically generated
coverage variants are used only to discover source fields which the real
inputs never reach; they never add coverage or groups.

## Report shape

`report.to_dict()` is JSON-serialisable for standalone audit tools, and the
report also behaves like a read-only mapping (`report["fields"]`).

```json
{
  "groups": [{"name": "search", "status": "rendered", "rendered": "..."}],
  "fields": [
    {
      "source": "{{ metric }}",
      "source_range": [424, 436],
      "line_no": 14,
      "line_pos": 8,
      "status": "covered",
      "checked_by": ["T801"],
      "groups": ["search"],
      "occurrences": [
        {
          "group": "search",
          "occurrence": 0,
          "source_range": [424, 436],
          "rendered_range": [186, 192],
          "rendered": "clicks",
          "status": "checked",
          "field_rule_codes": ["T801"],
          "outer_only_rule_codes": ["T802"],
          "reported_rule_codes": [],
          "outer_reported_rule_codes": ["T802"]
        }
      ]
    }
  ],
  "unmapped": [],
  "empty_groups": []
}
```

Fields are keyed by their template expression fragment, so the same fragment
rendered several times (a loop) or in several branches is **one** field entry
with several occurrences. Occurrences are never merged: a legal rendering and
one which sits inside a parse error remain separately visible.

## Statuses

A field is `covered` only when a rule whose crawler enters the field itself
actually evaluated a segment within it. Reporting is not required: a field
rule which returns no result still leaves `field_rule_codes` evidence on the
occurrence. A rule which only evaluates the enclosing `SELECT` is recorded in
`outer_only_rule_codes` and never counts as field coverage.

Group statuses are `rendered`, `parsed_with_errors` (a usable tree plus parse
diagnostics), `empty_output` and `parse_failed`.

Occurrence statuses:

| Status | Meaning |
| --- | --- |
| `checked` | Rendered inside a parsed SELECT field. |
| `parse_failed` | Rendered, but inside an `unparsable` region. |
| `literal` | Rendered inside a quoted SQL string, not as a field. |
| `empty_output` | Rendered to nothing. |
| `unmapped` | Rendered text which cannot be attributed to a source field. |

Field statuses combine occurrence evidence in this order: `covered`,
`outer_only`, `rendered_only`, `parse_failed`, `literal_only`,
`empty_output_only`, `unmapped_only`, and finally `unvisited` for fields only
discovered through automatic variants. `report.empty_groups`,
`report.unvisited_fields` and `report.covered_fields` expose the distinctions
directly.

## Invariants

- Adding a legal loop expansion adds an occurrence but not a field.
- Reordering groups or swapping the order of two SQL statements does not
  change field identity, `checked_by`, or group attribution.
- Template control tags and alias text are not fields.
- A field found only by an automatic variant stays `unvisited` for the real
  inputs.
