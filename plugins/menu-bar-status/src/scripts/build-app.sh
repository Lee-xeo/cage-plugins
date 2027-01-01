#!/bin/bash
# Builds dist/CageBar.app for this Mac's architecture. Set UNIVERSAL=1 for a
# binary that runs on both Apple silicon and Intel.
set -euo pipefail

cd "$(dirname "$0")/.."
VERSION="${VERSION:-0.1.2}"
APP="dist/CageBar.app"
STAGE=".build/stage"
mkdir -p "$STAGE"

# Each architecture is built on its own and joined with lipo: a single
# two-architecture build needs full Xcode, and this works without it.
build() {
    swift build -c release "$@"
    cp "$(swift build -c release "$@" --show-bin-path)/CageBar" "$STAGE/CageBar${2:+-$2}"
}
if [ "${UNIVERSAL:-0}" = "1" ]; then
    build --arch arm64
    build --arch x86_64
    lipo -create "$STAGE/CageBar-arm64" "$STAGE/CageBar-x86_64" -output "$STAGE/CageBar"
else
    build
fi
BIN="$STAGE/CageBar"

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BIN" "$APP/Contents/MacOS/CageBar"
cp Resources/MenuBarIcon*.png "$APP/Contents/Resources/"

cat > "$APP/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key><string>CageBar</string>
    <key>CFBundleDisplayName</key><string>CageBar</string>
    <key>CFBundleIdentifier</key><string>io.github.cagebar</string>
    <key>CFBundleExecutable</key><string>CageBar</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleShortVersionString</key><string>${VERSION}</string>
    <key>CFBundleVersion</key><string>${VERSION}</string>
    <key>LSMinimumSystemVersion</key><string>13.0</string>
    <key>LSUIElement</key><true/>
    <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
EOF

codesign --force --sign - "$APP"
echo "Built $APP"
