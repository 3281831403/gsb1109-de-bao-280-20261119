# Incremental linting

Re-linting a large project after changing one Jinja macro is slow because every
model is rendered, parsed and linted again. Incremental linting reuses the work
of an earlier run, but only for models whose result could actually change.

```bash
sqlfluff lint --incremental --incremental-cache .sqlfluff-cache models/
```

`--incremental-cache` implies `--incremental`. Without a cache file, results are
only reused within a single invocation (for example between repeated
`lint_paths_incremental()` calls).

If you are using the Python API, enable the cache explicitly:

```python
from sqlfluff.core import Linter

linter = Linter(config=config)
result, stats = linter.lint_paths_incremental(
    ("models/",), cache_path=".sqlfluff-cache"
)
print(stats.rendered, stats.parsed, stats.ruled)
```

## What is reused

Reuse is tracked in three stages, each with its own dependencies:

| Stage | Reused when |
|---|---|
| Rendering | The source, the render-affecting config and every template the file actually used are unchanged. |
| Parsing | The rendered text (byte for byte), the source-to-rendered mapping and the dialect are unchanged. |
| Rules | The parse, the source mapping, the rule configuration and the relevant rule settings are unchanged. |

The distinction between rendered text and source locations matters. A Jinja
comment such as `{#- note -#}` which trims the following newline can leave the
rendered SQL byte-identical while moving it to a different source line. The
rendered text is therefore not enough to reuse a lint result: the source
mapping is part of the identity for the parse and rule stages, so the reported
line numbers always match the current source.

## Template dependencies

Dependencies are observed while rendering rather than guessed beforehand:

- A macro is identified by the real path of the file which defines it, plus a
  digest of that macro's own definition. Editing an unrelated macro in the same
  file does not invalidate a model which never called it.
- A template loaded with `include`, `extends` or `import` is identified by its
  real path and contents.
- The same macro name defined in two independent template directories is two
  different dependencies. Changing which directory is configured (or replacing
  one with the other) changes the identity, so the model is re-rendered from
  the new source rather than reusing the old result.

Only the templates a model reaches contribute to its identity. A model which
uses one macro directory is not re-run when an unrelated directory changes, and
a rule configuration change re-runs the rules without re-rendering or
re-parsing.

## Conservative recomputation

Some dependencies cannot be proven without rendering. Examples are a template
whose name is computed (`{% include name %}`), or a template which does not
resolve to a file. In that case the render is recomputed rather than reused,
which is always safe. The stage counters and their `reasons` explain why:

```
incremental: rendered=1 parsed=1 ruled=1 (reused render=False, parse=False, rules=False) reasons=dependencies_unproven
```

A reusable run reports the actual work done, so a hit in Jinja's macro
compilation cache is never mistaken for a reused lint:

```
incremental: rendered=0 parsed=0 ruled=0 (reused render=True, parse=True, rules=True)
```

Incremental results always match a full run, because a stage is only reused
when every input it depends on is unchanged.
