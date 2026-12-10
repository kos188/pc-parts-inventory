#!/bin/bash
# Build "PC Parts Inventory.app" on a Mac.
# Needs Python 3 with Tk. With python.org's installer (universal2) the app runs on both Intel and Apple Silicon
# Macs; with Homebrew's Python (`brew install python-tk` too) it runs only on the kind of Mac that built it.
# Usage:  bash build_macos.sh          (MAC_ARCH=universal2 bash build_macos.sh: stop unless it can be universal)
set -euo pipefail
cd "$(dirname "$0")"

python3 -m venv .buildenv
.buildenv/bin/python -m pip install -q --upgrade pip pyinstaller sv-ttk certifi pillow

# One app for Intel and Apple Silicon Macs when this Python can make one.
platform=$(.buildenv/bin/python -c "import sysconfig; print(sysconfig.get_platform())")
if [[ "$platform" == *universal2 ]]; then
  arch_flag=(--target-arch universal2)
elif [ "${MAC_ARCH:-}" = universal2 ]; then
  echo "This Python ($platform) can't build a universal2 app. Use python.org's installer."; exit 1
else
  arch_flag=()
  echo "Note: building for $(uname -m) Macs only ($platform). python.org's Python makes an app for every Mac."
fi

.buildenv/bin/pyinstaller --noconfirm --windowed --collect-data sv_ttk --add-data "icons:icons" --add-data "server/pcscan.sh:server" --icon icon.png \
  ${arch_flag[@]+"${arch_flag[@]}"} \
  --name "PC Parts Inventory" \
  --osx-bundle-identifier com.example.pcpartsinventory \
  pc_inventory.py

# Gatekeeper only trusts apps signed with a paid Apple Developer ID and notarized.
# Set these (GitHub secrets in CI) to do that; without them the app stays ad-hoc signed.
if [ -n "${MACOS_SIGN_ID:-}" ]; then
  codesign --force --deep --options runtime --timestamp -s "$MACOS_SIGN_ID" "dist/PC Parts Inventory.app"
  ditto -c -k --keepParent "dist/PC Parts Inventory.app" dist/notarize.zip
  xcrun notarytool submit dist/notarize.zip --wait \
    --apple-id "$APPLE_ID" --team-id "$APPLE_TEAM_ID" --password "$APPLE_APP_PASSWORD"
  xcrun stapler staple "dist/PC Parts Inventory.app"
  rm dist/notarize.zip
fi

exe="dist/PC Parts Inventory.app/Contents/MacOS/PC Parts Inventory"
echo "Built for: $(lipo -archs "$exe")"
if [ "${MAC_ARCH:-}" = universal2 ]; then
  lipo -archs "$exe" | grep -q x86_64 && lipo -archs "$exe" | grep -q arm64 || { echo "Not universal!"; exit 1; }
fi

# Zip it the Mac way (keeps the bundle's permissions and symlinks intact).
ditto -c -k --keepParent "dist/PC Parts Inventory.app" "dist/PC-Parts-Inventory-macOS.zip"
echo "Built: dist/PC Parts Inventory.app  and  dist/PC-Parts-Inventory-macOS.zip"
