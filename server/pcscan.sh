#!/bin/bash
# PC Parts Inventory - hardware scan for a Linux machine: a Raspberry Pi, an Unraid or other server, any
# Linux PC, over SSH or at its own terminal. Nothing on the machine is changed.
#
# It reads the hardware (CPU, board, RAM, drives, SD cards, graphics, monitors, HBAs, fast network cards) and
# sends it to your sync server, where PC Parts Inventory picks it up for review (File -> Scan Another
# Computer). Without a sync server it prints the scan, to save as a file and open in the app.
#
# Use it:
#   1. Fill in the settings below (the app's "Save Script..." fills in the server and token for you).
#   2. Copy it to the machine and run it:          bash pcscan.sh
#      or run it there straight from your PC:     ssh user@host 'bash -s' < pcscan.sh
#   On a PC or server, run it as root (sudo bash pcscan.sh) so each RAM stick and the serial numbers can be read.
#
# Settings can also be given as options, which win over the ones below:
#   bash pcscan.sh --url http://192.168.1.20:8765 --token TOKEN --type sbc --name "Living room Pi"
#   bash pcscan.sh --print > scan.txt       (print the scan instead of sending it)

# ---------------------------------------------------------------- settings
SYNC_URL=""      # your sync server: http://IP-or-name:port, e.g. http://192.168.1.20:8765 or http://myserver:8765
SYNC_TOKEN=""    # the sync token (in the app: File -> Sync Settings)
BUILD_TYPE=""    # what kind of machine this is: desktop, laptop, mini-pc, server, nas, sbc (single-board
                 # computer, like a Raspberry Pi) or other. Leave it empty to detect it.
BUILD_NAME=""    # the build's name in the app. Empty: this machine's hostname.
# ---------------------------------------------------------------- end of settings

section() { printf '\n#PCSCAN-SECTION %s\n' "$1"; }
first() { [ -r "$1" ] && tr -d '\0' < "$1" 2>/dev/null; }   # device-tree files end in NUL bytes

collect() {
  echo "#PCSCAN-RAW 1"
  section hostname;       hostname 2>/dev/null || cat /etc/hostname 2>/dev/null
  section build_type;     printf '%s\n' "$BUILD_TYPE"
  section build_name;     printf '%s\n' "$BUILD_NAME"
  section os_release;     cat /etc/os-release 2>/dev/null
  section unraid_version; cat /etc/unraid-version 2>/dev/null
  section cpuinfo;        cat /proc/cpuinfo 2>/dev/null
  section lscpu;          LC_ALL=C lscpu 2>/dev/null
  section meminfo;        cat /proc/meminfo 2>/dev/null
  section device_tree_model;      first /proc/device-tree/model; echo
  section device_tree_compatible; [ -r /proc/device-tree/compatible ] && tr '\0' '\n' < /proc/device-tree/compatible
  section device_tree_serial;     first /proc/device-tree/serial-number; echo
  for k in board_vendor board_name board_serial board_version sys_vendor product_name product_serial \
           bios_version chassis_type; do
    section "dmi.$k";     cat "/sys/class/dmi/id/$k" 2>/dev/null
  done
  section lsblk;          lsblk -J -b -d -o NAME,MODEL,SERIAL,SIZE,ROTA,TRAN,TYPE,VENDOR,REV 2>/dev/null
  section mmc               # SD cards and eMMC: name|type|manfid|oemid|cardname|serial|date
  for d in /sys/block/mmcblk*; do
    [ -e "$d/device/type" ] || continue
    printf '%s|%s|%s|%s|%s|%s|%s\n' "${d##*/}" "$(cat "$d/device/type")" "$(cat "$d/device/manfid" 2>/dev/null)" \
      "$(cat "$d/device/oemid" 2>/dev/null)" "$(cat "$d/device/name" 2>/dev/null)" \
      "$(cat "$d/device/serial" 2>/dev/null)" "$(cat "$d/device/date" 2>/dev/null)"
  done
  section boot;           findmnt -no SOURCE /boot 2>/dev/null || findmnt -no SOURCE / 2>/dev/null
  section lspci;          lspci -mm -nn 2>/dev/null
  section dmidecode;      dmidecode -t 1 -t 2 -t 17 2>/dev/null
  section disks_ini;      cat /var/local/emhttp/disks.ini 2>/dev/null
  section nvidia_smi
  if command -v nvidia-smi >/dev/null 2>&1; then
    nvidia-smi --query-gpu=name,memory.total,serial,pci.bus_id --format=csv,noheader 2>/dev/null
  fi
  section amd_vram          # PCI slot and VRAM bytes, for AMD graphics cards
  for c in /sys/class/drm/card[0-9]; do
    [ -r "$c/device/mem_info_vram_total" ] && echo "$(basename "$(readlink -f "$c/device")") $(cat "$c/device/mem_info_vram_total")"
  done
  section edid              # connected monitors: connector and EDID as hex
  for c in /sys/class/drm/card*-*; do
    [ "$(cat "$c/status" 2>/dev/null)" = connected ] && [ -s "$c/edid" ] || continue
    echo "$(basename "$c" | sed 's/^card[0-9]*-//') $(od -An -v -tx1 "$c/edid" | tr -d ' \n')"
  done
}

main() {
  local print=0
  SYNC_URL="${PCSYNC_URL:-$SYNC_URL}"          # (older apps pass these two as environment variables)
  SYNC_TOKEN="${PCSYNC_TOKEN:-$SYNC_TOKEN}"
  while [ $# -gt 0 ]; do
    case "$1" in
      --url)   SYNC_URL="$2"; shift 2 ;;
      --token) SYNC_TOKEN="$2"; shift 2 ;;
      --type)  BUILD_TYPE="$2"; shift 2 ;;
      --name)  BUILD_NAME="$2"; shift 2 ;;
      --print) print=1; shift ;;
      -h|--help) sed -n '2,18p' "$0" 2>/dev/null | sed 's/^# \{0,1\}//'; return 0 ;;
      *) echo "Unknown option: $1 (see --help)" >&2; return 2 ;;
    esac
  done
  case "$(printf '%s' "$BUILD_TYPE" | tr 'A-Z' 'a-z')" in
    ""|desktop|laptop|mini-pc|server|nas|sbc|other) ;;
    *) echo "BUILD_TYPE must be desktop, laptop, mini-pc, server, nas, sbc or other (not \"$BUILD_TYPE\")." >&2
       return 2 ;;
  esac

  if [ "$(id -u)" != "0" ] && [ ! -e /proc/device-tree/model ]; then
    echo "Note: not running as root, so RAM sticks and some serial numbers can't be read (try sudo)." >&2
  fi

  if [ -z "$SYNC_URL" ] || [ "$print" = 1 ]; then
    collect </dev/null
    return 0
  fi
  case "$SYNC_URL" in http://*|https://*) ;; *) SYNC_URL="http://$SYNC_URL" ;; esac
  if ! command -v curl >/dev/null 2>&1; then
    echo "curl isn't installed, so the scan can't be sent. Install it (sudo apt install curl), or save it" >&2
    echo "to a file instead:  bash pcscan.sh --print > scan.txt" >&2
    return 1
  fi

  out=$(mktemp) || return 1   # (global, so the EXIT trap can still see it)
  trap 'rm -f "$out"' EXIT
  collect > "$out" </dev/null
  if curl -fsS -L --post301 --post302 --post303 \
       -H "Authorization: Bearer ${SYNC_TOKEN}" -H "Content-Type: text/plain; charset=utf-8" \
       --data-binary @"$out" "${SYNC_URL%/}/api/scans" >/dev/null; then
    echo "Scan of $(hostname 2>/dev/null) sent to ${SYNC_URL}. In PC Parts Inventory: File -> Scan Another Computer."
  else
    echo "Couldn't send the scan to ${SYNC_URL}. Check the address and token, or save it to a file instead:" >&2
    echo "  bash pcscan.sh --print > scan.txt" >&2
    return 1
  fi
}

# Everything runs from here, after bash has read the whole script (it's often piped in with curl or ssh).
main "$@"
