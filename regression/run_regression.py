#!/usr/bin/env python3
"""Standalone entry point for the MVT independent grid regression.

Examples
--------
Run everything and write the machine-readable report next to the harness
artifacts directory::

    python3 regression/run_regression.py

Run only cases whose id contains ``twin``::

    python3 regression/run_regression.py --filter twin

Write the JSON report to a custom path and also print the full text report::

    python3 regression/run_regression.py --json-out /tmp/mvt-report.json

The process exits ``0`` when no FAIL-class finding was produced and ``1``
otherwise, so it can gate a release pipeline directly.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

# Ensure the repository root (parent of this package) is importable regardless
# of the current working directory, so `import mapbox_vector_tile` resolves to
# the checkout under test and `import regression.*` works when run as a script.
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for path in (str(ROOT),):
    if path not in sys.path:
        sys.path.insert(0, path)

from regression.engine import run_all  # noqa: E402
from regression.report import build_report, render_text, write_json  # noqa: E402


def default_json_path() -> Path:
    artifacts = ROOT / "artifacts"
    if artifacts.is_dir() and os.access(artifacts, os.W_OK):
        return artifacts / "mvt-grid-regression-report.json"
    return Path.cwd() / "mvt-grid-regression-report.json"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="run_regression.py",
        description="Independent MVT absolute-grid / axis / degeneracy regression.",
    )
    parser.add_argument("--filter", dest="filter_substr", default=None,
                        help="run only case ids containing this substring")
    parser.add_argument("--json-out", default=str(default_json_path()),
                        help="path for the JSON report (default: artifacts/mvt-grid-regression-report.json)")
    parser.add_argument("--no-text", action="store_true", help="do not print the text report to stdout")
    parser.add_argument("--quiet", action="store_true", help="print only the summary line")
    parser.add_argument(
        "--mutation-selftest",
        action="store_true",
        help="additionally inject the known fault mutants and require every one to be detected",
    )
    args = parser.parse_args(argv)

    started = time.perf_counter()
    results = run_all(filter_substr=args.filter_substr)
    elapsed = time.perf_counter() - started
    report = build_report(results)
    report["elapsed_seconds"] = round(elapsed, 2)

    mutation_section = None
    mutation_escaped: list[str] = []
    if args.mutation_selftest:
        from regression.mutation import render_mutation_matrix, run_mutation_battery

        battery = run_mutation_battery()
        mutation_section = render_mutation_matrix(battery)
        mutation_escaped = [item["mutant"] for item in battery if not item["detected"]]
        report["mutation_selftest"] = battery

    json_path = Path(args.json_out)
    try:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        write_json(report, str(json_path))
        json_note = f"JSON report: {json_path}"
    except OSError as exc:
        json_note = f"WARNING: could not write JSON report to {json_path}: {exc}"
        print(json_note, file=sys.stderr)

    text = render_text(report)
    if not args.no_text:
        print(text)
    if mutation_section is not None:
        print(mutation_section)
    if args.quiet:
        print(
            f"cases={report['summary']['cases']} passed={report['summary']['passed']} "
            f"failed={report['summary']['failed']} errored={report['summary']['errored']} "
            f"exit={report['summary']['exit_code']} in {elapsed:.1f}s"
        )
    print(json_note)
    exit_code = int(report["summary"]["exit_code"])
    if mutation_escaped:
        print(f"MUTATION SELF-CHECK FAILED, escaped mutants: {mutation_escaped}", file=sys.stderr)
        exit_code = 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
