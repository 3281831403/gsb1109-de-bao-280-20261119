# Custom Usage

So far we've covered the stock settings of *SQLFluff*, but there
are many different ways that people style their sql, and if you
or your organisation have different conventions, then many of
these behaviours can be configured. For example, given the
example above, what if we actually think that indents should only
be two spaces, and rather than uppercase keywords, they should
all be lowercase?

To achieve this we create a configuration file named `.sqlfluff`
and place it in the same directory as the current file. In that file
put the following content:

```ini
[sqlfluff]
dialect = ansi

[sqlfluff:indentation]
tab_space_size = 2

[sqlfluff:rules:capitalisation.keywords]
capitalisation_policy = lower
```

Then rerun the same command as before.

```bash
$ sqlfluff fix test.sql --rules LT02,LT12,CP01,ST06,LT09,LT01
```

Then examine the file again, and you'll notice that the
file has been fixed accordingly.

```sql
select
    c as bar,
    a + b as foo
from my_table
```

For a full list of configuration options check out [Default Configuration](../configuration/defaults).
Note that in our example here we've only set a few configuration values
and any other configuration settings remain as per the default config.
To see how these options apply to specific rules check out the
"Configuration" section within each rule's documentation in [Rule Reference](../reference/rules/index).

## Explaining a lint run

When a project has several nested configuration files, it can be hard to tell
which one supplied the value that was actually used. The Python API can report
that for a completed run, without re-reading the filesystem:

```python
import sqlfluff

report = sqlfluff.explain(
    "SELECT 1",
    config_path="path/to/.sqlfluff",
    exclude_rules=["RF02"],
)

print(report["dialect"])
# {"name": "ansi", "source": {"path": ".../.sqlfluff", "kind": "file", ...}}

print(report["rules"])
# The rule codes which ran.

selection = report["rulepack"]["selections"]["RF05"]
print(selection["included_by"])  # Why RF05 was included.
print(selection["excluded_by"])  # Why it was excluded, if it was.
print(selection["parameters"])  # Final parameter values and their sources.
```

For the lower level API, both `Linter.explain_string(...)` and
`Linter.explain_path(...)` return the same provenance. Reports are snapshots:
they describe the configuration which was read for that run, so a report taken
before a configuration file changes still describes the old value, and the
next run reports the new one.

The two entry points follow their existing configuration behaviour. A file
entry processes in-file directives before building its rule pack, so an inline
`-- sqlfluff:rules:...` directive affects which rules run. A string entry
still processes in-file directives for parsing, but builds its rule pack from
the caller's config, so the same directive does not change that run's rule
selection. The report shows the actual selectors for each entry.
