#!/bin/bash
set -euo pipefail
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec "$REPO_DIR/.venv/bin/python" -X utf8 -m super_memory.cli digest --workdir "$REPO_DIR" --only opencode "$@"
