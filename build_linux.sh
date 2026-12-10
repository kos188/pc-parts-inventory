#!/bin/bash
# Build the Linux app: one self-contained program file, packed as PC-Parts-Inventory-Linux-<arch>.tar.gz.
# Needs Python 3 with Tk and venv (Debian/Ubuntu: sudo apt install python3-tk python3-venv).
# Build on the oldest Linux you want to support: the program runs on that glibc version and newer.
# Usage:  bash build_linux.sh            (PYTHON=python3.12 bash build_linux.sh to pick a Python)
set -euo pipefail
cd "$(dirname "$0")"

PYTHON="${PYTHON:-python3}"
"$PYTHON" -c "import tkinter" || { echo "This Python has no Tk: install python3-tk"; exit 1; }
"$PYTHON" -m venv .buildenv
.buildenv/bin/python -m pip install -q --upgrade pip pyinstaller sv-ttk certifi

.buildenv/bin/pyinstaller --noconfirm --onefile --windowed --collect-data sv_ttk \
  --add-data "icons:icons" --add-data "server/scan_unraid.sh:server" \
  --name PC-Parts-Inventory pc_inventory.py

case "$(uname -m)" in
  x86_64|amd64) arch=x86_64 ;;
  aarch64|arm64) arch=arm64 ;;
  *) arch="$(uname -m)" ;;
esac
tar -C dist -czf "dist/PC-Parts-Inventory-Linux-$arch.tar.gz" PC-Parts-Inventory
echo "Built: dist/PC-Parts-Inventory  and  dist/PC-Parts-Inventory-Linux-$arch.tar.gz"
