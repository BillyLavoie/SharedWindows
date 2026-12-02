#!/bin/bash
# Builds and signs build/SharedWindowsAgent.app. A stable signing identity keeps the
# Screen Recording / Accessibility grants across rebuilds (ad-hoc signing would drop them).
set -euo pipefail
cd "$(dirname "$0")"
IDENTITY="${SIGN_IDENTITY:-8461D51D720985742BFB7C7B5B19FC6E7C7608B7}"
swift build -c release
.build/release/SharedWindowsAgent --selftest
APP=build/SharedWindowsAgent.app
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS"
cp .build/release/SharedWindowsAgent "$APP/Contents/MacOS/"
cp Info.plist "$APP/Contents/"
codesign --force --sign "$IDENTITY" "$APP"
echo "built $APP"
