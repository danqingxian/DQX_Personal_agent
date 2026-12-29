#!/usr/bin/env bash
# Build DQX.app for Apple silicon. The page comes from the server, so nothing else goes in.
# Usage: desktop/build.sh [folder]   (default: desktop/dist)
set -euo pipefail
cd "$(dirname "$0")"
out="${1:-dist}"
[[ "$(uname -sm)" == 'Darwin arm64' ]] || { echo "Build on an Apple silicon Mac." >&2; exit 1; }
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
app="$stage/DQX.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources" "$out"
cp Info.plist "$app/Contents/"
# The app runs the computer program from this checkout (Computer.swift).
plutil -insert DQXRepository -string "$(cd .. && pwd -P)" "$app/Contents/Info.plist"
# A provisioned installation can refer to a local SSH profile. Never put
# credentials, the SSH configuration or a pairing code in the app bundle.
if [[ -n "${DQX_MAC_PROFILE:-}" ]]; then
  test -f "$DQX_MAC_PROFILE"
  plutil -insert DQXLocalProfile -string "$DQX_MAC_PROFILE" "$app/Contents/Info.plist"
fi
swiftc -O -swift-version 5 -target arm64-apple-macos14 -parse-as-library -module-cache-path "$stage/modules" DQX.swift Computer.swift App.swift -o "$app/Contents/MacOS/DQX"
node icon.cjs "$stage/DQX.iconset"
iconutil -c icns "$stage/DQX.iconset" -o "$app/Contents/Resources/DQX.icns"
codesign --force --sign - --timestamp=none "$app"
codesign --verify --strict --deep "$app"
rm -rf "$out/DQX.app"
ditto "$app" "$out/DQX.app"
echo "$out/DQX.app"
