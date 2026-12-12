#!/bin/sh
# Local ad-hoc development build only. Distribution signing and notarization are separate.
set -eu
cd "$(dirname "$0")/.."
swift build -c release
bin=$(swift build -c release --show-bin-path)
app="$PWD/.build/Mika.app"
mkdir -p "$app/Contents/MacOS"
cp Info.plist "$app/Contents/Info.plist"
install -m 755 "$bin/MikaMenu" "$app/Contents/MacOS/MikaMenu"
codesign --force --sign - "$app"
codesign --verify --strict "$app"
printf '%s\n' "$app"
