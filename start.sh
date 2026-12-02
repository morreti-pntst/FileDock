#!/bin/sh
set -eu

cd -- "$(dirname -- "$0")"
if ! python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 10))' 2>/dev/null; then
    echo 'FileDock requires Python 3.10 or newer.' >&2
    exit 1
fi
exec python3 -B server.py "$@"
