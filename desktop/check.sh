#!/usr/bin/env bash
# Run the Mac window against the page's offline mock, or against a running server:
#   desktop/check.sh [http://localhost:8788]   (scripts/dev.py, token in DQX_CHECK_TOKEN, default dev)
# Opens a window for a moment.
set -euo pipefail
cd "$(dirname "$0")"
stage="$(mktemp -d)"
page=
trap '[[ -z "$page" ]] || kill "$page" 2>/dev/null || true; rm -rf "$stage"' EXIT
swiftc -swift-version 5 -target arm64-apple-macos14 -parse-as-library -module-cache-path "$stage/modules" DQX.swift Computer.swift Check.swift -o "$stage/check"
if [[ $# -gt 0 ]]; then
  DQX_CHECK_TOKEN="${DQX_CHECK_TOKEN:-dev}" "$stage/check" -server "$1"
  exit
fi
port="${DQX_CHECK_PORT:-5197}"
(cd ../web && VITE_MOCK=1 exec node node_modules/vite/bin/vite.js --port "$port" --strictPort) >"$stage/page.log" 2>&1 &
page=$!
for _ in $(seq 50); do curl -fs "http://localhost:$port/" >/dev/null && break; sleep 0.2; done
kill -0 "$page" || { cat "$stage/page.log" >&2; exit 1; }
"$stage/check" -server "http://localhost:$port"
