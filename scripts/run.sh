#!/bin/sh
# Runs ticket_tracker.py with the first working Python 3 interpreter.
# The probe uses -c, so the hook's JSON on stdin is left for the real run.
dir=$(cd "$(dirname "$0")" && pwd)
for py in python3 python py; do
  if "$py" -c "import sys, sqlite3; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >/dev/null 2>&1; then
    exec "$py" "$dir/ticket_tracker.py" "$@"
  fi
done
echo "ticket-tracker: Python 3.8+ not found" >&2
exit 1
