#!/bin/bash
# Build "PC Parts Inventory.app" on a Mac.
# Needs Python 3 with Tk: the python.org installer works out of the box;
# with Homebrew also run `brew install python-tk`.
# Usage:  bash build_macos.sh
set -euo pipefail
cd "$(dirname "$0")"

python3 -m venv .buildenv
.buildenv/bin/python -m pip install -q --upgrade pip pyinstaller sv-ttk certifi

.buildenv/bin/pyinstaller --noconfirm --windowed --collect-data sv_ttk \
  --name "PC Parts Inventory" \
  --osx-bundle-identifier com.example.pcpartsinventory \
  pc_inventory.py

# Zip it the Mac way (keeps the bundle's permissions and symlinks intact).
ditto -c -k --keepParent "dist/PC Parts Inventory.app" "dist/PC-Parts-Inventory-macOS.zip"
echo "Built: dist/PC Parts Inventory.app  and  dist/PC-Parts-Inventory-macOS.zip"
