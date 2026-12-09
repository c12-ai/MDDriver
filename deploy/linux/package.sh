#!/usr/bin/env bash
# Build dist/mddriver-linux(.tar.gz): the offline bundle with every wheel and the Python runtimes.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)
cd -- "$root"
if [[ -x .venv/bin/python ]]; then
    exec .venv/bin/python deploy/linux/package.py "$@"
fi
exec python3 deploy/linux/package.py "$@"
