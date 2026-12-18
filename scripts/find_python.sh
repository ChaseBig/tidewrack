#!/usr/bin/env bash
# Print the path of a Python 3.11+ interpreter, or explain how to get one and exit 1.
set -euo pipefail
for candidate in "${PYTHON:-}" python3.13 python3.12 python3.11 python3 python; do
  [ -z "$candidate" ] && continue
  path=$(command -v "$candidate" 2>/dev/null) || continue
  if "$path" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    echo "$path"
    exit 0
  fi
done
echo "Python 3.11 or newer is required and none was found on PATH." >&2
echo "Install one (macOS: brew install python@3.12; Ubuntu: apt install python3.12 python3.12-venv)," >&2
echo "or point at it explicitly: make setup PYTHON=/path/to/python3.12" >&2
exit 1
