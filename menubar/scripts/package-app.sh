#!/bin/sh
# Ad-hoc signing is for local builds. Developer ID and notarization are separate.
set -eu
case "$#:$*" in
  0:|1:--dmg) ;;
  *) echo "Usage: $0 [--dmg]" >&2; exit 2 ;;
esac

cd "$(dirname "$0")/.."
swift build -c release
bin=$(swift build -c release --show-bin-path)
out="$PWD/.build"
stage=$(mktemp -d "$out/package.XXXXXX")
trap 'rm -rf "$stage"' EXIT
trap 'exit 1' HUP INT TERM
app="$stage/volume/Mika.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources" "$stage/AppIcon.iconset"
plutil -lint Info.plist
cp Info.plist "$app/Contents/Info.plist"
install -m 755 "$bin/MikaMenu" "$app/Contents/MacOS/MikaMenu"
swift scripts/render-icon.swift "$stage/AppIcon.iconset"
iconutil -c icns "$stage/AppIcon.iconset" -o "$app/Contents/Resources/AppIcon.icns"
codesign --force --sign - "$app"
codesign --verify --strict --verbose "$app"

if [ "$#" -eq 1 ]; then
  version=$(plutil -extract CFBundleShortVersionString raw Info.plist)
  name="Mika-$version.dmg"
  ln -s /Applications "$stage/volume/Applications"
  hdiutil create -volname "Mika $version" -srcfolder "$stage/volume" \
    -fs HFS+ -format UDZO "$stage/$name"
  hdiutil verify "$stage/$name"
  mv -f "$stage/$name" "$out/$name"
  printf '%s\n' "$out/$name"
fi

cp "$stage/AppIcon.iconset/icon_512x512@2x.png" "$out/AppIcon.png"
if [ -d "$out/Mika.app" ]; then mv "$out/Mika.app" "$stage/previous.app"; fi
mv "$app" "$out/Mika.app"
printf '%s\n' "$out/Mika.app"
