#!/usr/bin/env bash
# One-command entry point for the independent MVT grid regression.
# Works from any cwd; prefers the repository checkout next to this script.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Make the checkout importable even if the package was not pip-installed.
export PYTHONPATH="${ROOT_DIR}${PYTHONPATH:+:${PYTHONPATH}}"

PYTHON_BIN="${PYTHON:-python3}"

if [[ "${1:-}" == "--pytest" ]]; then
  shift
  exec "${PYTHON_BIN}" -m pytest "${SCRIPT_DIR}" -v "$@"
fi

exec "${PYTHON_BIN}" "${SCRIPT_DIR}/run_regression.py" "$@"
