#!/usr/bin/env bash
# Standalone entry point; can run from any checkout directory.
set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec "${PYTHON:-python3}" "$here/codex_watchdog.py" "$@"
