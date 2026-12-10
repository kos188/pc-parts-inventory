#!/bin/bash
# PC Parts Inventory - hardware scan for an Unraid server (or any Linux machine).
#
# Collects what the hardware reports (CPU, board, RAM sticks, drives, graphics, HBAs, fast NICs) and either
# sends it to your sync server for the app to pick up, or prints it so you can save it as a file.
# Nothing is changed on this machine. Run it as root (Unraid's terminal already is) so RAM sticks and
# serial numbers can be read.
#
#   Through the sync server (the app shows this command, File -> Scan Unraid Server):
#     curl -fsSL -H "Authorization: Bearer TOKEN" http://tower:8765/api/scan-script | PCSYNC_URL=http://tower:8765 PCSYNC_TOKEN=TOKEN bash
#   Without one:
#     bash scan_unraid.sh > /boot/pcscan.txt     then in the app: File -> Open Scan File -> pcscan.txt
#     (/boot is the flash drive: \\tower\flash from Windows, if the flash share is on)

section() { printf '\n#PCSCAN-SECTION %s\n' "$1"; }

collect() {
  echo "#PCSCAN-RAW 1"
  section hostname;       hostname 2>/dev/null || cat /etc/hostname 2>/dev/null
  section os_release;     cat /etc/os-release 2>/dev/null
  section unraid_version; cat /etc/unraid-version 2>/dev/null
  section cpuinfo;        cat /proc/cpuinfo 2>/dev/null
  section meminfo;        cat /proc/meminfo 2>/dev/null
  for k in board_vendor board_name board_serial board_version sys_vendor product_name product_serial bios_version; do
    section "dmi.$k";     cat "/sys/class/dmi/id/$k" 2>/dev/null
  done
  section lsblk;          lsblk -J -b -d -o NAME,MODEL,SERIAL,SIZE,ROTA,TRAN,TYPE,VENDOR,REV 2>/dev/null
  section boot;           findmnt -no SOURCE /boot 2>/dev/null
  section lspci;          lspci -mm -nn 2>/dev/null
  section dmidecode;      dmidecode -t memory 2>/dev/null
  section disks_ini;      cat /var/local/emhttp/disks.ini 2>/dev/null
  section nvidia_smi
  if command -v nvidia-smi >/dev/null 2>&1; then
    nvidia-smi --query-gpu=name,memory.total,serial,pci.bus_id --format=csv,noheader 2>/dev/null
  fi
}

main() {
if [ "$(id -u)" != "0" ]; then
  echo "Note: not running as root, so RAM sticks and some serial numbers can't be read." >&2
fi

if [ -z "$PCSYNC_URL" ]; then
  collect </dev/null
  return 0
fi

out=$(mktemp) || return 1
trap 'rm -f "$out"' EXIT
collect > "$out" </dev/null
if curl -fsS -L --post301 --post302 --post303 \
     -H "Authorization: Bearer ${PCSYNC_TOKEN}" -H "Content-Type: text/plain; charset=utf-8" \
     --data-binary @"$out" "${PCSYNC_URL%/}/api/scans" >/dev/null; then
  echo "Scan of $(hostname 2>/dev/null) sent to the sync server. Back in PC Parts Inventory, it opens for review."
else
  echo "Couldn't send the scan to ${PCSYNC_URL}. Check the address and token, or save it to a file instead:" >&2
  echo "  bash scan_unraid.sh > /boot/pcscan.txt" >&2
  return 1
fi
}

# Everything runs from here, after bash has read the whole script (it's often piped in with curl).
main "$@"
