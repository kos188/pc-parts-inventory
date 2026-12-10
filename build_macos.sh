#!/bin/bash
# Build "PC Parts Inventory.app" on a Mac.
# Needs Python 3 with Tk: the python.org installer works out of the box;
# with Homebrew also run `brew install python-tk`.
# Usage:  bash build_macos.sh
set -euo pipefail
cd "$(dirname "$0")"

python3 -m venv .buildenv
.buildenv/bin/python -m pip install -q --upgrade pip pyinstaller sv-ttk certifi pillow

.buildenv/bin/pyinstaller --noconfirm --windowed --collect-data sv_ttk --add-data "icons:icons" --add-data "server/scan_unraid.sh:server" --icon icon.png \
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

# Zip it the Mac way (keeps the bundle's permissions and symlinks intact).
ditto -c -k --keepParent "dist/PC Parts Inventory.app" "dist/PC-Parts-Inventory-macOS.zip"
echo "Built: dist/PC Parts Inventory.app  and  dist/PC-Parts-Inventory-macOS.zip"
