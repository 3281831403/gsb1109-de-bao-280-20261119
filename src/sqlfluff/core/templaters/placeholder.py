"""Defines the placeholder template."""

import logging
from collections.abc import Iterator
from typing import Any, Optional

import regex

from sqlfluff.core.config import FluffConfig
from sqlfluff.core.errors import SQLTemplaterError
from sqlfluff.core.formatter import FormatterInterface
from sqlfluff.core.helpers.slice import offset_slice
from sqlfluff.core.templaters.base import (
    RawFileSlice,
    RawTemplater,
    TemplatedFile,
    TemplatedFileSlice,
    large_file_check,
)

# Instantiate the templater logger
templater_logger = logging.getLogger("sqlfluff.templater")

KNOWN_STYLES = {
    # e.g. WHERE bla = :name
    "colon": regex.compile(r"(?<![:\w\x5c]):(?P<param_name>\w+)", regex.UNICODE),
    # e.g. SELECT :"column" FROM :table WHERE bla = :'name'
    "colon_optional_quotes": regex.compile(
        r"(?<![:\w\x5c]):(?P<quotation>['\"]?)(?P<param_name>[\w_]+)\1", regex.UNICODE
    ),
    # e.g. WHERE bla = table:name - use with caution as more prone to false positives
    "colon_nospaces": regex.compile(r"(?<!:):(?P<param_name>\w+)", regex.UNICODE),
    # e.g. WHERE bla = :2
    "numeric_colon": regex.compile(
        r"(?<![:\w\x5c]):(?P<param_name>\d+)", regex.UNICODE
    ),
    # e.g. WHERE bla = %(name)s
    "pyformat": regex.compile(
        r"(?<![:\w\x5c])%\((?P<param_name>[\w_]+)\)s", regex.UNICODE
    ),
    # e.g. WHERE bla = $name or WHERE bla = ${name}
    "dollar": regex.compile(
        r"(?<![:\w\x5c])\${?(?P<param_name>[\w_]+)}?", regex.UNICODE
    ),
    # Databricks notebook widget and dashboard parameters:
    #   ${name}, ${dotted.name} and $name for widgets,
    #   {{ name }} for dashboard parameters.
    # The braced widget form may be empty (`${}`).
    "databricks": regex.compile(
        r"(?<![:\w\x5c])(?:\$\{(?P<param_name>[A-Za-z_][A-Za-z0-9_.]*)?\}"
        r"|\{\{\s*(?P<param_name>[A-Za-z_][A-Za-z0-9_.]*)\s*\}\}"
        r"|\$(?P<param_name>[A-Za-z_][A-Za-z0-9_]*))",
        regex.UNICODE,
    ),
    # e.g. WHERE bla = $name$ (DbUp compatible)
    "dollar_surround": regex.compile(
        r"(?<![:\w\x5c])\$(?P<param_name>[-\w]+)\$", regex.UNICODE
    ),
    # e.g. USE ${flyway:database}.schema_name;
    "flyway_var": regex.compile(r"\${(?P<param_name>\w+[:\w_]+)}", regex.UNICODE),
    # e.g. WHERE bla = ?
    "question_mark": regex.compile(r"(?<![:\w\x5c])\?", regex.UNICODE),
    # e.g. WHERE bla = $3 or WHERE bla = ${3}
    "numeric_dollar": regex.compile(
        r"(?<![:\w\x5c])\${?(?P<param_name>[\d]+)}?", regex.UNICODE
    ),
    # e.g. WHERE bla = %s
    "percent": regex.compile(r"(?<![:\w\x5c])%s", regex.UNICODE),
    # e.g. WHERE bla = &s or WHERE bla = &{s} or USE DATABASE {ENV}_MARKETING
    "ampersand": regex.compile(r"(?<!&)&{?(?P<param_name>[\w]+)}?", regex.UNICODE),
}

# A dollar-quote tag as used by PostgreSQL, e.g. `$$`, `$body$`. PostgreSQL
# requires the tag to be empty or to start with a letter or underscore, so `$1`
# (a positional parameter) is not a dollar quote.
_DOLLAR_QUOTE_TAG_REGEX = regex.compile(r"\$(?:[A-Za-z_]\w*)?\$")


def _iter_protected_spans(
    in_str: str,
    placeholder_spans: list[tuple[int, int]],
) -> Iterator[tuple[int, int]]:
    """Yield spans of the source which cannot contain a bound placeholder.

    Placeholders which appear inside SQL comments or string literals are not
    binding, so they must not be substituted. This scans the source with the
    same lexical rules PostgreSQL uses for the relevant constructs:

    * ``--`` inline comments, running to the end of the line.
    * ``/* ... */`` block comments, including nested blocks.
    * Single quoted strings, with ``''`` as an escaped quote.
    * Double quoted identifiers, with ``""`` as an escaped quote.
    * Dollar quoted strings, e.g. ``$tag$ ... $tag$``.

    ``placeholder_spans`` are the source spans of any placeholder candidates.
    They are treated as opaque while scanning so that punctuation inside a
    placeholder name (e.g. the ``/*`` in ``:batch[region/*west]``, or a quote in
    ``:p[a'b]``) is not mistaken for SQL syntax.
    """
    ordered_spans = sorted(placeholder_spans)
    span_idx = 0
    i = 0
    str_len = len(in_str)

    def skip_placeholder(pos: int) -> Optional[int]:
        """Return the end of a placeholder at ``pos``, if there is one."""
        nonlocal span_idx
        while span_idx < len(ordered_spans) and ordered_spans[span_idx][1] <= pos:
            span_idx += 1
        if span_idx < len(ordered_spans):
            span_start, span_stop = ordered_spans[span_idx]
            if span_start <= pos < span_stop:
                return span_stop
        return None

    while i < str_len:
        placeholder_end = skip_placeholder(i)
        if placeholder_end is not None:
            i = placeholder_end
            continue

        if in_str.startswith("--", i):
            end = in_str.find("\n", i)
            end = str_len if end < 0 else end
            yield (i, end)
            i = end
            continue

        if in_str.startswith("/*", i):
            start = i
            depth = 0
            while i < str_len:
                placeholder_end = skip_placeholder(i)
                if placeholder_end is not None:
                    i = placeholder_end
                elif in_str.startswith("/*", i):
                    depth += 1
                    i += 2
                elif in_str.startswith("*/", i):
                    depth -= 1
                    i += 2
                    if depth == 0:
                        break
                else:
                    i += 1
            yield (start, i)
            continue

        char = in_str[i]
        if char in ("'", '"'):
            start = i
            i += 1
            while i < str_len:
                placeholder_end = skip_placeholder(i)
                if placeholder_end is not None:
                    i = placeholder_end
                elif in_str[i] == char:
                    if i + 1 < str_len and in_str[i + 1] == char:
                        # A doubled quote is an escaped quote.
                        i += 2
                        continue
                    i += 1
                    break
                else:
                    i += 1
            yield (start, i)
            continue

        if char == "$":
            match = _DOLLAR_QUOTE_TAG_REGEX.match(in_str, i)
            if match:
                tag = match.group(0)
                closing = in_str.find(tag, match.end())
                if closing >= 0:
                    start = i
                    i = closing + len(tag)
                    yield (start, i)
                    continue

        i += 1


class PlaceholderTemplater(RawTemplater):
    """A templater for generic placeholders.

    Different libraries and tools use different styles of placeholders in
    order to escape them when running queries.

    In order to perform parsing of those templated queries, it's necessary to
    replace these placeholders with user-provided values, which is the job
    of this templater.

    See https://www.python.org/dev/peps/pep-0249/#paramstyle for the
    specifications for Python, they cover most cases.

    """

    name = "placeholder"

    def __init__(self, override_context: Optional[dict[str, Any]] = None):
        self.default_context = dict(test_value="__test__")
        self.override_context = override_context or {}

    # copy of the Python templater
    def get_context(
        self,
        fname: Optional[str],
        config: Optional[FluffConfig],
    ) -> dict[str, Any]:
        """Get the templating context from the config."""
        live_context = super().get_context(fname, config)
        # None allows a nested config to clear an inherited style or regex.
        param_regex = live_context.get("param_regex")
        param_style = live_context.get("param_style")

        if param_regex is not None and param_style is not None:
            raise ValueError(
                "Either param_style or param_regex must be provided, not both"
            )
        if param_regex is not None:
            live_context["__bind_param_regex"] = regex.compile(param_regex)
            live_context["__respect_sql_context"] = True
        elif param_style is not None:
            if param_style not in KNOWN_STYLES:
                raise ValueError(
                    'Unknown param_style "{}", available are: {}'.format(
                        param_style, list(KNOWN_STYLES.keys())
                    )
                )
            live_context["__bind_param_regex"] = KNOWN_STYLES[param_style]
            # Colon parameters are SQL-level bind placeholders, so a matching
            # token inside a comment or a quoted string is not a binding. Other
            # styles (e.g. dollar or pcformat) are often expanded as plain text
            # by external tools which do not treat SQL strings specially, so
            # keep their historical behaviour of substituting everywhere.
            live_context["__respect_sql_context"] = param_style in (
                "colon",
                "colon_optional_quotes",
                "colon_nospaces",
                "numeric_colon",
            )
        else:
            raise ValueError(
                "No param_regex nor param_style was provided to the placeholder "
                "templater!"
            )

        return live_context

    @large_file_check
    def process(
        self,
        *,
        in_str: str,
        fname: str,
        config: Optional[FluffConfig] = None,
        formatter: Optional[FormatterInterface] = None,
    ) -> tuple[TemplatedFile, list[SQLTemplaterError]]:
        """Process a string and return a TemplatedFile.

        Note that the arguments are enforced as keywords
        because Templaters can have differences in their
        `process` method signature.
        A Templater that only supports reading from a file
        would need the following signature:
            process(*, fname, in_str=None, config=None)
        (arguments are swapped)

        Args:
            in_str (:obj:`str`): The input string.
            fname (:obj:`str`, optional): The filename of this string. This is
                mostly for loading config files at runtime.
            config (:obj:`FluffConfig`): A specific config to use for this
                templating operation. Only necessary for some templaters.
            formatter (:obj:`CallbackFormatter`): Optional object for output.

        """
        context = self.get_context(fname, config)
        template_slices = []
        raw_slices = []
        last_pos_raw, last_pos_templated = 0, 0
        out_str = ""

        regex = context["__bind_param_regex"]
        # Only candidates in actual SQL code are binding. A placeholder-shaped
        # token inside a comment or a quoted string is plain source text and
        # must be left untouched. Work out which source spans are off limits
        # before doing any substitution, so that the source slices stay a
        # contiguous partition of the original file.
        all_matches = list(regex.finditer(in_str))
        protected_spans = (
            list(
                _iter_protected_spans(
                    in_str, [found_param.span() for found_param in all_matches]
                )
            )
            if context.get("__respect_sql_context")
            else []
        )
        protected_idx = 0
        bound_params = []
        for found_param in all_matches:
            offset = found_param.start()
            while (
                protected_idx < len(protected_spans)
                and protected_spans[protected_idx][1] <= offset
            ):
                protected_idx += 1
            if (
                protected_idx < len(protected_spans)
                and protected_spans[protected_idx][0]
                <= offset
                < protected_spans[protected_idx][1]
            ):
                # Inside a comment or quoted literal: not a binding.
                continue
            bound_params.append(found_param)

        # when the param has no name, use a 1-based index
        param_counter = 1
        for found_param in bound_params:
            span = found_param.span()
            # A style may have no named group at all (e.g. `question_mark`),
            # or match one without a name (e.g. an empty Databricks widget
            # `${}`). Both fall back to a 1-based index.
            param_name = found_param.groupdict().get("param_name")
            if param_name is None:
                param_name = str(param_counter)
                param_counter += 1
            last_literal_length = span[0] - last_pos_raw
            if param_name in context:
                replacement = str(context[param_name])
            else:
                replacement = param_name
            if "quotation" in found_param.groupdict():
                quotation = found_param["quotation"]
                replacement = quotation + replacement + quotation
            # add the literal to the slices
            template_slices.append(
                TemplatedFileSlice(
                    slice_type="literal",
                    source_slice=slice(last_pos_raw, span[0], None),
                    templated_slice=offset_slice(
                        last_pos_templated,
                        last_literal_length,
                    ),
                )
            )
            raw_slices.append(
                RawFileSlice(
                    raw=in_str[last_pos_raw : span[0]],
                    slice_type="literal",
                    source_idx=last_pos_raw,
                )
            )
            out_str += in_str[last_pos_raw : span[0]]
            # add the current replaced element
            start_template_pos = last_pos_templated + last_literal_length
            template_slices.append(
                TemplatedFileSlice(
                    slice_type="templated",
                    source_slice=slice(span[0], span[1]),
                    templated_slice=offset_slice(start_template_pos, len(replacement)),
                )
            )
            raw_slices.append(
                RawFileSlice(
                    raw=in_str[span[0] : span[1]],
                    slice_type="templated",
                    source_idx=span[0],
                    # Tagged as semantically literal, allowing lint filtering
                    # to keep violations that only overlap placeholder params.
                    tag="literal",
                )
            )
            out_str += replacement
            # update the indexes
            last_pos_raw = span[1]
            last_pos_templated = start_template_pos + len(replacement)
        # add the last literal, if any
        if len(in_str) > last_pos_raw:
            template_slices.append(
                TemplatedFileSlice(
                    slice_type="literal",
                    source_slice=slice(last_pos_raw, len(in_str)),
                    templated_slice=offset_slice(
                        last_pos_templated,
                        (len(in_str) - last_pos_raw),
                    ),
                )
            )
            raw_slices.append(
                RawFileSlice(
                    raw=in_str[last_pos_raw:],
                    slice_type="literal",
                    source_idx=last_pos_raw,
                )
            )
            out_str += in_str[last_pos_raw:]
        return (
            TemplatedFile(
                # original string
                source_str=in_str,
                # string after all replacements
                templated_str=out_str,
                # filename
                fname=fname,
                # list of TemplatedFileSlice
                sliced_file=template_slices,
                # list of RawFileSlice, same size
                raw_sliced=raw_slices,
            ),
            [],  # violations, always empty
        )
