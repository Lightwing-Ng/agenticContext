#!/usr/bin/env bash

# Code version: v1.0.2-codex.0

# Launch the stdio iPhone MCP server (macOS only). Standard output is the JSON-RPC
# channel, so this script writes diagnostics to standard error only.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$ROOT_DIR/scripts/resolve_python.sh"

# Loading the stdio module runs the app package's Pillow guard first.
if ! PYTHON_BIN="$(resolve_python_bin iphone_mcp)"; then
	echo "Python 3.14 or newer with Pillow not found: ${AGENTIC_CONTEXT_PYTHON:-${CACHELIKES_PYTHON:-host python3}}" >&2
	echo "Set AGENTIC_CONTEXT_PYTHON to a prepared interpreter that can import PIL." >&2
	exit 1
fi

cd "$ROOT_DIR"
exec "$PYTHON_BIN" -m app.core.iphone.mcp_server "$@"
