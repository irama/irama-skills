#!/usr/bin/env bash
# Run pytest under the first interpreter that has it. `python3` on PATH may be a
# Homebrew build with no pytest, so a gate that says `python3 -m pytest` fails before
# any test runs. Use this as the conductor/driver land gate for this repo:
#   bash scripts/test.sh skills/conductor/assets -q
set -euo pipefail
for py in python3 "${PYENV_ROOT:-$HOME/.pyenv}/shims/python3" /usr/bin/python3; do
  if command -v "$py" >/dev/null 2>&1 && "$py" -c 'import pytest' 2>/dev/null; then
    exec "$py" -m pytest "$@"
  fi
done
if command -v uvx >/dev/null 2>&1; then exec uvx pytest "$@"; fi
echo "scripts/test.sh: no Python with pytest found. Run: python3 -m pip install pytest (or install uv)" >&2
exit 1
