"""Find the hardware in this computer, for PC Parts Inventory's "Scan This PC".

Uses only what the operating system already has:
  Windows  PowerShell + CIM (Win32_Processor, MSFT_PhysicalDisk, WmiMonitorID, ...)
  macOS    system_profiler and sysctl
  Linux    /proc, /sys (dmi, drm EDID, AMD VRAM), lsblk, lspci, nvidia-smi; dmidecode for RAM sticks
           and serials needs root, so the app can ask for the password with pkexec

scan() returns a plain dict (saved as a .pcscan file):
  {"format": SCAN_FORMAT, "version": 1, "scanned_at": ..., "computer": {...}, "parts": [...], "warnings": [...]}
Each part: category, manufacturer, name, model, serial (one per unit, comma separated), quantity,
extra (values for the app's custom fields, by field key) and other ([label, value] specs with no field).
Nothing here is saved anywhere: the app shows every part for review first.

Collecting (running commands) and parsing (turning their output into parts) are separate, so the
parsers can be tested with sample output on any OS.
"""

import base64
import glob
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from datetime import datetime

SCAN_FORMAT = "pc-parts-inventory-scan"
SCAN_VERSION = 1


class ScanError(Exception):
    pass


# --------------------------------------------------------------------------- text helpers

# Values firmware puts in fields nobody filled in.
_JUNK = re.compile(
    r"^(to be filled by o\.?e\.?m\.?|default string|system (serial|product) (number|name)|base board serial number|"
    r"not (specified|applicable|available)|none|n/?a|unknown|undefined|null|o\.?e\.?m\.?|"
    r"serial ?number|sernum\d*|0x0+|0+|f+|x+|1234567890?|123456789|chassis serial number|"
    r"part ?num\d*|modulepartnumber\d*|dimm_?\d*|sample|\.+|-+|empty)$", re.I)

VENDORS = [  # (pattern, nice name), checked in order
    (r"asustek|^asus", "ASUS"), (r"micro-star|^msi\b", "MSI"), (r"gigabyte|^gbt\b", "Gigabyte"),
    (r"asrock", "ASRock"), (r"^evga", "EVGA"), (r"zotac", "Zotac"), (r"palit", "Palit"), (r"sapphire", "Sapphire"),
    (r"powercolor|tul corp", "PowerColor"), (r"^xfx", "XFX"), (r"^pny", "PNY"), (r"^nvidia", "NVIDIA"),
    (r"advanced micro devices|^amd\b|authenticamd|\bati\b", "AMD"), (r"genuineintel|^intel", "Intel"),
    (r"^apple", "Apple"), (r"^dell", "Dell"), (r"hewlett|^hp\b|^hpe?\b", "HP"), (r"^lenovo", "Lenovo"),
    (r"^acer", "Acer"), (r"samsung", "Samsung"), (r"sk ?hynix|^hynix", "SK hynix"), (r"micron", "Micron"),
    (r"crucial", "Crucial"), (r"kingston|hyperx", "Kingston"), (r"corsair", "Corsair"), (r"g[. ]?skill", "G.Skill"),
    (r"team ?group|^team\b", "TeamGroup"), (r"western digital|^wdc?\b", "Western Digital"), (r"seagate", "Seagate"),
    (r"toshiba|kioxia", "Kioxia/Toshiba"), (r"sandisk", "SanDisk"), (r"^lg\b|goldstar", "LG"), (r"benq", "BenQ"),
    (r"viewsonic", "ViewSonic"), (r"^aoc\b", "AOC"), (r"supermicro", "Supermicro"), (r"biostar", "Biostar"),
    (r"^hgst|hitachi", "HGST"), (r"^sabrent", "Sabrent"), (r"^adata|^xpg\b", "ADATA"), (r"^patriot", "Patriot"), (r"^lexar", "Lexar"),
]

# JEDEC codes some firmware reports instead of a RAM maker's name (Windows, older Macs).
JEDEC = {"80CE": "Samsung", "CE00": "Samsung", "80AD": "SK hynix", "AD00": "SK hynix", "802C": "Micron",
         "2C00": "Micron", "859B": "Crucial", "9B05": "Crucial", "04CD": "G.Skill", "CD04": "G.Skill",
         "029E": "Corsair", "9E02": "Corsair", "0198": "Kingston", "9801": "Kingston", "04EF": "TeamGroup",
         "EF04": "TeamGroup", "0502": "Patriot", "8502": "Patriot", "04CB": "ADATA", "CB04": "ADATA"}
# RAM part number prefixes, for when the maker field is useless.
RAM_PREFIXES = [("CMK", "Corsair"), ("CMW", "Corsair"), ("CMH", "Corsair"), ("CMT", "Corsair"), ("CMSX", "Corsair"),
                ("CMSO", "Corsair"), ("F4-", "G.Skill"), ("F5-", "G.Skill"), ("F3-", "G.Skill"), ("KF", "Kingston"),
                ("KHX", "Kingston"), ("KVR", "Kingston"), ("CT", "Crucial"), ("BL", "Crucial"),
                ("M378", "Samsung"), ("M471", "Samsung"), ("M321", "Samsung"), ("M323", "Samsung"),
                ("M425", "Samsung"), ("HMA", "SK hynix"), ("HMCG", "SK hynix"), ("HMAA", "SK hynix"),
                ("MTA", "Micron"), ("MTC", "Micron"), ("TF", "TeamGroup"), ("TLZ", "TeamGroup"),
                ("TDZ", "TeamGroup"), ("PSD", "Patriot"), ("PVS", "Patriot"), ("AX4", "ADATA"), ("AX5", "ADATA")]
# PCI subsystem vendor ids: the company that made the graphics card (not the chip).
PCI_VENDORS = {"1043": "ASUS", "1462": "MSI", "1458": "Gigabyte", "3842": "EVGA", "19DA": "Zotac", "1569": "Palit",
               "10B0": "Gainward", "10DE": "NVIDIA", "1002": "AMD", "1DA2": "Sapphire", "148C": "PowerColor",
               "1682": "XFX", "196E": "PNY", "1849": "ASRock", "8086": "Intel", "7377": "Colorful",
               "1B4C": "KFA2/Galax", "174B": "Sapphire", "106B": "Apple", "1028": "Dell", "103C": "HP",
               "17AA": "Lenovo", "1025": "Acer"}
PCI_CHIP_VENDORS = {"10DE": "NVIDIA", "1002": "AMD", "8086": "Intel", "1414": "Microsoft", "15AD": "VMware",
                    "80EE": "VirtualBox", "1234": "QEMU", "1AF4": "Red Hat (virtio)"}
# Monitor maker codes from EDID.
MONITOR_VENDORS = {"DEL": "Dell", "SAM": "Samsung", "SEC": "Samsung", "GSM": "LG", "LGD": "LG", "ACR": "Acer",
                   "AUS": "ASUS", "BNQ": "BenQ", "AOC": "AOC", "HWP": "HP", "HPN": "HP", "LEN": "Lenovo",
                   "MSI": "MSI", "VSC": "ViewSonic", "GBT": "Gigabyte", "PHL": "Philips", "APP": "Apple",
                   "SNY": "Sony", "IVM": "iiyama", "NEC": "NEC", "EIZ": "EIZO", "ENC": "EIZO", "HKC": "HKC",
                   "AOR": "Alienware", "XMI": "Xiaomi", "MEG": "Monoprice", "SHP": "Sharp", "BOE": "BOE",
                   "AUO": "AU Optronics", "CMN": "Innolux", "IQU": "Innocn", "KOE": "Koorui", "PNP": ""}

# Drive model number prefixes, for drives whose name doesn't start with the maker.
DRIVE_PREFIXES = [("HUH", "HGST"), ("HUS", "HGST"), ("HDS", "HGST"), ("HDN", "HGST"), ("WUH", "Western Digital"),
                  ("WUS", "Western Digital"), ("CT", "Crucial"), ("SSDPE", "Intel"), ("SSDSC", "Intel"),
                  ("SA400", "Kingston"), ("SNV", "Kingston"), ("SKC", "Kingston"), ("SFYR", "Kingston"),
                  ("TM8", "TeamGroup"), ("T253", "TeamGroup"), ("MTFD", "Micron"), ("HFS", "SK hynix"),
                  ("SHGP", "SK hynix"), ("ZA", "Seagate"), ("DT01", "Toshiba"), ("MG0", "Toshiba"),
                  ("SDSS", "SanDisk"), ("ADATA", "ADATA")]

SMBIOS_MEMORY = {20: "DDR", 21: "DDR2", 24: "DDR3", 26: "DDR4", 29: "LPDDR3", 30: "LPDDR4", 34: "DDR5",
                 35: "LPDDR5"}
WIN_RAM_FORM = {8: "DIMM", 12: "SODIMM"}
WIN_BUS = {7: "USB", 11: "SATA", 17: "NVMe", 3: "ATA", 10: "SAS", 1: "SCSI", 8: "RAID", 12: "SD", 13: "MMC"}
WIN_SKIP_BUS = {14, 15, 16}  # virtual disks, VHDs, Storage Spaces


def clean(text):
    """Tidy a value from firmware: drop ™/®, padding and placeholder text."""
    if text is None:
        return ""
    text = str(text).replace("\x00", " ")
    text = re.sub(r"\((R|TM|tm|r)\)|[®™]", "", text)
    text = re.sub(r"\s+", " ", text).strip().strip(".").strip()
    return "" if _JUNK.match(text) else text


def clean_serial(text):
    s = clean(text).replace(" ", "")
    if re.fullmatch(r"[0-9A-Fa-f]{4}(_[0-9A-Fa-f]{4}){3,}", s):
        return ""  # an NVMe EUI-64 id, not the serial on the label
    return "" if _JUNK.match(s) else s


def vendor(text):
    """'ASUSTeK COMPUTER INC.' -> 'ASUS'; unknown names come back tidied."""
    t = clean(text)
    m = re.fullmatch(r"(?:0x)?([0-9A-Fa-f]{4})(?:[0-9A-Fa-f]{4,})?", t)
    if m and m.group(1).upper() in JEDEC:
        return JEDEC[m.group(1).upper()]
    if re.fullmatch(r"(?:0x)?[0-9A-Fa-f]{4,}", t):
        return ""  # an unknown JEDEC code
    for pattern, nice in VENDORS:
        if re.search(pattern, t, re.I):
            return nice
    t = re.sub(r",?\s+(Inc|Co|Corp|Corporation|Ltd|Limited|Technology|International|Computer)\b\.?.*$", "", t, flags=re.I)
    return t.strip(" ,.")


def known_vendor(text):
    """Like vendor(), but '' for names that aren't a known maker."""
    t = clean(text)
    return next((nice for pattern, nice in VENDORS if re.search(pattern, t, re.I)), "")


def strip_brand(name, brand):
    """'Samsung SSD 990 PRO' -> 'SSD 990 PRO' when the brand is Samsung; also 'TEAM X' when it's TeamGroup."""
    if not brand:
        return name
    if name.lower().startswith(brand.lower() + " "):
        return name[len(brand) + 1:]
    first, _, rest = name.partition(" ")
    if rest and known_vendor(first) == brand:
        return rest
    return name


def split_board_code(product):
    """'MAG X870E TOMAHAWK WIFI (MS-7E59)' -> ('MAG X870E TOMAHAWK WIFI', 'MS-7E59')."""
    product = clean(product)
    m = re.fullmatch(r"(.+?)\s*\(([A-Z]{1,4}-?[0-9A-Z]{3,6})\)", product)
    return (m.group(1), m.group(2)) if m else (product, product)


def num(value):
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def as_list(value):
    """PowerShell's JSON: one item comes back as an object, none as null, and 5.1 sometimes wraps lists."""
    if value is None:
        return []
    if isinstance(value, dict) and isinstance(value.get("value"), list) and set(value) <= {"value", "Count"}:
        return value["value"]
    return value if isinstance(value, list) else [value]


def drive_size(nbytes):
    """Drives are sold in decimal units: 1000204886016 -> '1 TB', 500107862016 -> '500 GB'."""
    n = num(nbytes)
    if not n:
        return ""
    gb = n / 1e9
    if gb >= 1000:
        return f"{round(gb / 1000, 1):g} TB"
    return f"{round(gb):g} GB"


def memory_size(nbytes):
    """RAM and VRAM use binary units: 17179869184 -> '16 GB'."""
    n = num(nbytes)
    if not n:
        return ""
    gib = n / 2 ** 30
    if gib < 1:
        return f"{round(n / 2 ** 20):g} MB"
    return f"{round(gib, 1):g} GB"


def size_text(text):
    """'16 GB', '16GB', '2 TB' -> same, tidied; '' if it isn't a size."""
    m = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([MGT])i?B?\s*", str(text or ""), re.I)
    return f"{float(m.group(1)):g} {m.group(2).upper()}B" if m else ""


def clean_cpu_name(name):
    n = clean(name)
    n = re.sub(r"^\d+(st|nd|rd|th) Gen\s+", "", n, flags=re.I)
    n = re.sub(r"\s+(CPU\s*)?@\s*[\d.]+\s*GHz$", "", n, flags=re.I)
    n = re.sub(r"\s+(with|w/)\s+Radeon.*$", "", n, flags=re.I)
    n = re.sub(r"\s+\d+-Core( Processor)?$", "", n, flags=re.I)
    n = re.sub(r"\s+(Dual|Quad|Six|Eight|Ten|Twelve|Sixteen)-Core( Processor)?$", "", n, flags=re.I)
    n = re.sub(r"\s+Processor$", "", n, flags=re.I)
    return n.strip()


def cpu_socket(text):
    """Only keep socket names that look real ('AM5', 'LGA1700'); boards often say 'CPU 1' or 'U3E1'."""
    t = clean(text).upper().replace(" ", "")
    m = re.fullmatch(r"(?:SOCKET)?(AM[2-9]\+?|LGA\d{3,4}|STR[X]?\d|SP\d|FM\d\+?|TR4)", t)
    if not m:
        return ""
    s = m.group(1)
    return {"STR5": "sTR5", "STRX4": "sTRX4", "TR4": "TR4"}.get(s, s)


def board_chipset(product):
    m = re.search(r"\b([ABHXZQW]\d{2,3}[EMS]?)\b", clean(product).upper())
    return m.group(1) if m else ""


def is_integrated_gpu(name):
    n = name.lower()
    return bool(re.search(r"\b(uhd|iris|hd) graphics|intel\(r\) graphics|^intel graphics|arc graphics$|"
                          r"^(amd )?radeon\(?(tm)?\)? graphics$|radeon \d{3}m|vega \d+ graphics|"
                          r"^apple m\d", n))


def is_virtual_gpu(name):
    return bool(re.search(r"basic (display|render)|remote|virtual|vmware|virtualbox|parsec|citrix|"
                          r"hyper-v|qxl|virtio|indirect display|dummy|spacedesk|luminon|meta virtual", name, re.I))


def group_ram(modules):
    """Identical sticks become one part with a quantity (and one serial per stick when every stick has one)."""
    out, seen = [], {}
    for m in modules:
        key = (m["manufacturer"], m["model"], m["name"], json.dumps(m["extra"], sort_keys=True))
        if key in seen:
            g = seen[key]
            g["quantity"] += 1
            g["_serials"].append(m["serial"])
        else:
            g = dict(m, _serials=[m["serial"]])
            seen[key] = g
            out.append(g)
    for g in out:
        serials = g.pop("_serials")
        g["serial"] = ", ".join(serials) if all(serials) else ""
        if not all(serials) and any(serials):
            g["other"].append(["Serials found", ", ".join(s for s in serials if s)])
    return out


def part(category, name, manufacturer="", model="", serial="", quantity=1, fields=None, other=(), source=""):
    manufacturer = vendor(manufacturer) if manufacturer else ""
    name = strip_brand(clean(name), manufacturer)
    return {"category": category, "manufacturer": manufacturer, "name": name, "model": clean(model),
            "serial": clean_serial(serial), "quantity": quantity,
            "extra": {k: v for k, v in (fields or {}).items() if v not in (None, "")},
            "other": [[label, str(v)] for label, v in other if v not in (None, "")], "source": source}


def ram_name(capacity, ram_type, speed):
    bits = [capacity, ram_type, f"{speed:g}" if speed else ""]
    return " ".join(b for b in bits if b) or "Memory module"


def ram_vendor(maker, part_no):
    v = vendor(maker)
    if not v:
        for prefix, nice in RAM_PREFIXES:
            if clean(part_no).upper().startswith(prefix):
                return nice
    return v


# --------------------------------------------------------------------------- Windows

WIN_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Remove-TypeData System.Array -ErrorAction SilentlyContinue
function Q($class, $props, $ns = 'root/cimv2') { @(Get-CimInstance -Namespace $ns -ClassName $class | Select-Object $props) }
$vram = @(Get-ItemProperty 'HKLM:\SYSTEM\ControlSet001\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}\0*' |
  ForEach-Object { [pscustomobject]@{ DriverDesc = $_.DriverDesc; Bytes = $_.'HardwareInformation.qwMemorySize';
                                     MatchingDeviceId = $_.MatchingDeviceId } })
[pscustomobject]@{
  system   = Q Win32_ComputerSystem Manufacturer, Model, SystemType, PCSystemType
  chassis  = Q Win32_SystemEnclosure ChassisTypes
  os       = Q Win32_OperatingSystem Caption, Version
  bios     = Q Win32_BIOS SerialNumber, SMBIOSBIOSVersion
  cpu      = Q Win32_Processor Name, Manufacturer, NumberOfCores, NumberOfLogicalProcessors, MaxClockSpeed, SocketDesignation
  board    = Q Win32_BaseBoard Manufacturer, Product, SerialNumber, Version
  memory   = Q Win32_PhysicalMemory Manufacturer, PartNumber, SerialNumber, Capacity, Speed, ConfiguredClockSpeed, SMBIOSMemoryType, FormFactor, DeviceLocator
  gpu      = Q Win32_VideoController Name, AdapterCompatibility, AdapterRAM, PNPDeviceID, DriverVersion
  vram     = $vram
  disks    = Q MSFT_PhysicalDisk FriendlyName, Model, SerialNumber, Size, MediaType, BusType, FirmwareVersion root/Microsoft/Windows/Storage
  diskdrives = Q Win32_DiskDrive Model, SerialNumber, Size, InterfaceType, MediaType
  monitors = Q WmiMonitorID ManufacturerName, UserFriendlyName, SerialNumberID, ProductCodeID, YearOfManufacture root/wmi
} | ConvertTo-Json -Depth 5 -Compress
"""


def _run(cmd, timeout=90, **kw):
    flags = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW: no console flashing up
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=flags, **kw)
    except FileNotFoundError:
        raise ScanError(f"{cmd[0]} isn't available on this computer.")
    except subprocess.TimeoutExpired:
        raise ScanError(f"{cmd[0]} took too long to answer.")
    return r.stdout.decode("utf-8", "replace")


def collect_windows():
    encoded = base64.b64encode(WIN_SCRIPT.encode("utf-16-le")).decode()
    out = _run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-EncodedCommand", encoded])
    start = out.find("{")
    try:
        return json.loads(out[start:]) if start >= 0 else {}
    except ValueError:
        raise ScanError("Windows returned hardware details the app couldn't read.")


def _wmi_text(codes):
    """WmiMonitorID stores names as lists of character codes padded with zeros."""
    if isinstance(codes, str):
        return clean(codes)
    return clean("".join(chr(c) for c in as_list(codes) if isinstance(c, int) and c > 0))


def parse_windows(raw):
    parts, computer = [], {}
    system = (as_list(raw.get("system")) or [{}])[0]
    os_info = (as_list(raw.get("os")) or [{}])[0]
    bios = (as_list(raw.get("bios")) or [{}])[0]
    computer = {"os": clean(os_info.get("Caption")), "maker": vendor(system.get("Manufacturer")),
                "model": clean(system.get("Model")), "serial": clean_serial(bios.get("SerialNumber"))}
    chassis = [c for e in as_list(raw.get("chassis")) for c in as_list(e.get("ChassisTypes"))]
    computer["type"] = next((t for t in map(chassis_build_type, chassis) if t), "") or \
        {2: "Laptop", 4: "Server", 5: "Server", 7: "Server"}.get(int(num(system.get("PCSystemType")) or 0), "")

    for c in as_list(raw.get("cpu")):
        brand = vendor(c.get("Manufacturer"))
        mhz = num(c.get("MaxClockSpeed"))
        parts.append(part("CPU", clean_cpu_name(c.get("Name")), brand, fields={
            "cores": int(num(c.get("NumberOfCores")) or 0) or None,
            "threads": int(num(c.get("NumberOfLogicalProcessors")) or 0) or None,
            "base_clock": round(mhz / 1000, 2) if mhz else None,
            "socket": cpu_socket(c.get("SocketDesignation"))}, source="Win32_Processor"))

    modules = []
    for m in as_list(raw.get("memory")):
        ram_type = SMBIOS_MEMORY.get(int(num(m.get("SMBIOSMemoryType")) or 0), "")
        speed = num(m.get("Speed")) or num(m.get("ConfiguredClockSpeed"))
        cap = memory_size(m.get("Capacity"))
        configured = num(m.get("ConfiguredClockSpeed"))
        modules.append(part(
            "RAM", ram_name(cap, ram_type, speed), ram_vendor(m.get("Manufacturer"), m.get("PartNumber")),
            model=m.get("PartNumber"), serial=m.get("SerialNumber"),
            fields={"capacity": cap, "ram_type": ram_type, "ram_speed": speed,
                    "ram_module": WIN_RAM_FORM.get(int(num(m.get("FormFactor")) or 0), "")},
            other=[("Running at", f"{configured:g} MT/s" if configured and configured != speed else "")],
            source="Win32_PhysicalMemory"))
    ram = group_ram(modules)

    for b in as_list(raw.get("board")):
        ram_types = {r["extra"].get("ram_type") for r in ram} - {"", None}
        board_name, board_code = split_board_code(b.get("Product"))
        parts.append(part("Motherboard", board_name, b.get("Manufacturer"), model=board_code,
                          serial=b.get("SerialNumber"),
                          fields={"chipset": board_chipset(b.get("Product")),
                                  "ram_type": ram_types.pop() if len(ram_types) == 1 else "",
                                  "socket": parts[0]["extra"].get("socket", "") if parts and parts[0]["category"] == "CPU" else ""},
                          other=[("Revision", clean(b.get("Version"))), ("BIOS", clean(bios.get("SMBIOSBIOSVersion")))],
                          source="Win32_BaseBoard"))
    parts += ram

    vram = {clean(v.get("DriverDesc")).lower(): num(v.get("Bytes")) for v in as_list(raw.get("vram"))
            if v.get("DriverDesc") and num(v.get("Bytes"))}
    for g in as_list(raw.get("gpu")):
        name = clean(g.get("Name"))
        if not name or is_virtual_gpu(name):
            continue
        pnp = str(g.get("PNPDeviceID") or "").upper()
        chip_vendor = re.search(r"VEN_([0-9A-F]{4})", pnp)
        chip_brand = PCI_CHIP_VENDORS.get(chip_vendor.group(1), "") if chip_vendor else vendor(g.get("AdapterCompatibility"))
        sub = re.search(r"SUBSYS_[0-9A-F]{4}([0-9A-F]{4})", pnp)
        card_brand = PCI_VENDORS.get(sub.group(1), "") if sub else ""
        chip = strip_brand(name, chip_brand or vendor(g.get("AdapterCompatibility")))
        integrated = is_integrated_gpu(name)
        mem = vram.get(name.lower()) or num(g.get("AdapterRAM"))
        # A card's subsystem id names the card maker; for graphics built into the CPU it's the board maker.
        brand = (chip_brand if integrated else card_brand or chip_brand) or g.get("AdapterCompatibility")
        parts.append(part("GPU", chip, brand, fields={
            "chipset": chip, "vram": "" if integrated else memory_size(mem),
            "gpu_form_factor": "Integrated" if integrated else "PCIe"},
            other=[("Driver", clean(g.get("DriverVersion"))),
                   ("Note", "Built into the CPU. Skip it unless you track it separately." if integrated else "")],
            source="Win32_VideoController"))

    disks = as_list(raw.get("disks"))
    if disks:
        for d in disks:
            bus = int(num(d.get("BusType")) or 0)
            if bus in WIN_SKIP_BUS:
                continue
            media = int(num(d.get("MediaType")) or 0)
            model = clean(d.get("Model")) or clean(d.get("FriendlyName"))
            parts.append(storage_part(model, d.get("SerialNumber"), d.get("Size"), WIN_BUS.get(bus, ""),
                                      {3: "hdd", 4: "ssd"}.get(media, ""), d.get("FirmwareVersion"),
                                      "MSFT_PhysicalDisk"))
    else:  # older Windows without the Storage module
        for d in as_list(raw.get("diskdrives")):
            model = clean(d.get("Model"))
            if not model or re.search(r"virtual|vhd|msft", model, re.I):
                continue
            iface = clean(d.get("InterfaceType")).upper()
            parts.append(storage_part(model, d.get("SerialNumber"), d.get("Size"),
                                      {"USB": "USB", "IDE": "SATA", "SCSI": ""}.get(iface, iface), "", "",
                                      "Win32_DiskDrive"))

    for m in as_list(raw.get("monitors")):
        name = _wmi_text(m.get("UserFriendlyName"))
        if not name:
            continue  # built-in laptop screens usually have no name
        code = _wmi_text(m.get("ManufacturerName")).upper()
        parts.append(part("Monitor", name, MONITOR_VENDORS.get(code, code), serial=_wmi_text(m.get("SerialNumberID")),
                          other=[("Made in", m.get("YearOfManufacture") or "")], source="WmiMonitorID"))
    return computer, parts


def storage_part(model, serial, size, bus, media, firmware, source):
    """bus: NVMe / SATA / USB / ...; media: ssd / hdd / '' (unknown)."""
    model = clean(model)
    brand = known_vendor(model.split(" ")[0]) if model else ""
    if not brand and re.match(r"(ST\d)", model):
        brand = "Seagate"
    elif not brand and re.match(r"(WDS|WD\d|WDC)", model):
        brand = "Western Digital"
    elif not brand and re.match(r"(MZ-|MZV|MZ7)", model):
        brand = "Samsung"
    elif not brand:
        brand = next((nice for prefix, nice in DRIVE_PREFIXES if model.upper().startswith(prefix)), "")
    if bus == "USB":
        kind = "USB / External"
    elif bus == "NVMe" or "nvme" in model.lower():
        kind = "NVMe SSD"
    elif media == "hdd":
        kind = "HDD"
    elif media == "ssd" or re.search(r"\bssd\b|solid state", model, re.I):
        kind = "SATA SSD"
    else:
        kind = ""
    form = "M.2 2280" if kind == "NVMe SSD" else ""  # most NVMe drives; easy to change in the review
    cap = drive_size(size)
    return part("Storage", model or f"{cap} drive", brand, model=model, serial=serial,
                fields={"capacity": cap, "storage_type": kind, "storage_form_factor": form},
                other=[("Interface", bus), ("Firmware", clean(firmware))], source=source)


# --------------------------------------------------------------------------- macOS

def collect_macos():
    out = _run(["system_profiler", "-json", "SPHardwareDataType", "SPDisplaysDataType", "SPMemoryDataType",
                "SPNVMeDataType", "SPSerialATADataType", "SPSoftwareDataType"], timeout=120)
    try:
        raw = json.loads(out)
    except ValueError:
        raise ScanError("system_profiler returned details the app couldn't read.")
    raw["sysctl"] = {}
    for key in ("machdep.cpu.brand_string", "hw.physicalcpu", "hw.logicalcpu", "hw.cpufrequency"):
        try:
            raw["sysctl"][key] = _run(["sysctl", "-n", key], timeout=10).strip()
        except ScanError:
            pass
    return raw


def _first(raw, key):
    items = raw.get(key) or []
    return items[0] if items else {}


def _walk_items(node):
    """Every dict nested under _items lists (system_profiler's tree of controllers and devices)."""
    if isinstance(node, list):
        for x in node:
            yield from _walk_items(x)
    elif isinstance(node, dict):
        yield node
        yield from _walk_items(node.get("_items", []))


def parse_macos(raw):
    parts = []
    hw = _first(raw, "SPHardwareDataType")
    sw = _first(raw, "SPSoftwareDataType")
    sysctl = raw.get("sysctl", {})
    computer = {"os": clean(sw.get("os_version")), "maker": "Apple",
                "model": " ".join(x for x in (clean(hw.get("machine_name")), clean(hw.get("machine_model"))) if x),
                "serial": clean_serial(hw.get("serial_number"))}
    computer["type"] = mac_build_type(computer["model"])
    apple_silicon = bool(hw.get("chip_type"))

    if apple_silicon:
        chip = clean(hw.get("chip_type"))
        m = re.match(r"proc (\d+)(?::(\d+):(\d+))?", str(hw.get("number_processors", "")))
        cores = int(m.group(1)) if m else num(sysctl.get("hw.physicalcpu"))
        other = [("Performance / efficiency cores", f"{m.group(2)} / {m.group(3)}" if m and m.group(2) else "")]
        parts.append(part("CPU", chip, "Apple", fields={"cores": cores, "threads": cores},
                          other=other + [("Part of", "Apple silicon (system on a chip)")], source="SPHardwareDataType"))
    else:
        brand_string = sysctl.get("machdep.cpu.brand_string") or hw.get("cpu_type")
        ghz = num(str(hw.get("current_processor_speed", "")).split(" ")[0])
        cores = num(sysctl.get("hw.physicalcpu")) or num(hw.get("number_processors"))
        threads = num(sysctl.get("hw.logicalcpu"))
        brand = vendor(brand_string.split(" ")[0]) if brand_string else ""
        parts.append(part("CPU", clean_cpu_name(brand_string), brand or "Intel",
                          fields={"cores": int(cores) if cores else None, "threads": int(threads) if threads else None,
                                  "base_clock": ghz}, source="SPHardwareDataType"))

    for g in raw.get("SPDisplaysDataType", []):
        name = clean(g.get("sppci_model") or g.get("_name"))
        if not name or is_virtual_gpu(name):
            continue
        builtin = apple_silicon and name.lower().startswith("apple")
        brand = vendor(str(g.get("spdisplays_vendor") or g.get("sppci_vendor") or "").replace("sppci_vendor_", ""))
        integrated = builtin or is_integrated_gpu(name) or "built" in str(g.get("sppci_bus", "")).lower()
        parts.append(part("GPU", name, brand or vendor(name.split(" ")[0]), fields={
            "chipset": strip_brand(name, brand), "gpu_form_factor": "Integrated" if integrated else "PCIe",
            "vram": "" if builtin else size_text(g.get("spdisplays_vram") or g.get("spdisplays_vram_shared"))},
            other=[("GPU cores", g.get("sppci_cores", ""))], source="SPDisplaysDataType"))
        for d in g.get("spdisplays_ndrvs", []):
            if "built-in" in str(d.get("spdisplays_display_type", "")).lower() or \
                    str(d.get("spdisplays_connection_type", "")).lower() == "spdisplays_internal":
                continue
            dname = clean(d.get("_name"))
            if not dname or dname.lower() in ("unknown display", "color lcd"):
                continue
            code = str(d.get("_spdisplays_display-vendor-id", "")).upper()
            parts.append(part("Monitor", dname, vendor(dname.split(" ")[0]) or code,
                              serial=d.get("_spdisplays_display-serial-number") or d.get("spdisplays_display_serial_number", ""),
                              other=[("Resolution", clean(d.get("_spdisplays_resolution") or d.get("spdisplays_resolution"))),
                                     ("Made in", d.get("_spdisplays_display-year", ""))], source="SPDisplaysDataType"))

    mem = raw.get("SPMemoryDataType", [])
    modules = [x for x in _walk_items(mem) if x.get("dimm_size") and "empty" not in str(x.get("dimm_size")).lower()]
    if modules:
        for x in modules:
            speed = num(str(x.get("dimm_speed", "")).split(" ")[0])
            cap = size_text(x.get("dimm_size"))
            ram_type = clean(x.get("dimm_type"))
            parts.append(part("RAM", ram_name(cap, ram_type, speed),
                              ram_vendor(x.get("dimm_manufacturer"), x.get("dimm_part_number")),
                              model=x.get("dimm_part_number"), serial=x.get("dimm_serial_number"),
                              fields={"capacity": cap, "ram_type": ram_type, "ram_speed": speed,
                                      "ram_module": "SODIMM" if "macbook" in computer["model"].lower() or
                                      "mini" in computer["model"].lower() else ""},
                              other=[("Slot", clean(x.get("_name")))], source="SPMemoryDataType"))
        parts[:] = [p for p in parts if p["category"] != "RAM"] + group_ram([p for p in parts if p["category"] == "RAM"])
    else:
        top = mem[0] if mem else {}
        cap = size_text(top.get("SPMemoryDataType") or hw.get("physical_memory"))
        ram_type = clean(top.get("dimm_type"))
        if cap:
            parts.append(part("RAM", ram_name(cap, ram_type, None), vendor(top.get("dimm_manufacturer")),
                              fields={"capacity": cap, "ram_type": ram_type,
                                      "ram_module": "Soldered" if apple_silicon else ""},
                              other=[("Note", "Built into the chip" if apple_silicon else "")], source="SPHardwareDataType"))

    for section, bus in (("SPNVMeDataType", "NVMe"), ("SPSerialATADataType", "SATA")):
        for d in _walk_items(raw.get(section, [])):
            if not d.get("size_in_bytes") or not (d.get("device_model") or d.get("_name")):
                continue
            if "_items" in d and any(i.get("size_in_bytes") for i in d["_items"] if isinstance(i, dict)) \
                    and not d.get("device_serial"):
                continue  # a controller listing its drives, not a drive
            medium = str(d.get("spsata_medium_type", "")).lower()
            p = storage_part(d.get("device_model") or d.get("_name"), d.get("device_serial"), d.get("size_in_bytes"),
                             bus, "ssd" if "solid" in medium else "hdd" if "rotational" in medium else "",
                             d.get("device_revision"), section)
            if p["model"].upper().startswith("APPLE"):
                p["manufacturer"] = "Apple"
                p["extra"].pop("storage_form_factor", None)
                p["other"].append(["Note", "Built into the logic board"])
            parts.append(p)
    return computer, parts


# --------------------------------------------------------------------------- build types

BUILD_TYPES = ["Desktop", "Laptop", "Mini PC", "Server", "NAS", "Single-board computer", "Other"]
# The words pcscan.sh takes (BUILD_TYPE / --type), and a few more ways of saying them.
BUILD_TYPE_WORDS = {"desktop": "Desktop", "pc": "Desktop", "tower": "Desktop", "workstation": "Desktop",
                    "laptop": "Laptop", "notebook": "Laptop", "mini-pc": "Mini PC", "minipc": "Mini PC",
                    "mini": "Mini PC", "server": "Server", "nas": "NAS", "sbc": "Single-board computer",
                    "single-board computer": "Single-board computer", "pi": "Single-board computer",
                    "other": "Other"}


def build_type(text):
    """'sbc' / 'Mini PC' / 'laptop' -> one of BUILD_TYPES; '' if it isn't one."""
    t = clean(text).lower()
    return next((b for b in BUILD_TYPES if b.lower() == t), BUILD_TYPE_WORDS.get(t, ""))


def chassis_build_type(code):
    """SMBIOS chassis type number -> build type ('' if it doesn't say)."""
    c = int(num(code) or 0)
    if c in (8, 9, 10, 14, 30, 31, 32):  # portable, laptop, notebook, sub notebook, tablet, convertible, detachable
        return "Laptop"
    if c in (17, 23, 25, 28, 29):  # main server chassis, rack mount, multi-system, blade
        return "Server"
    if c in (35, 36):  # mini PC, stick PC
        return "Mini PC"
    if c in (3, 4, 5, 6, 7, 13, 15, 16, 24):  # desktop, low profile, pizza box, (mini) tower, all-in-one...
        return "Desktop"
    return ""


def mac_build_type(model):
    m = (model or "").lower()
    return ("Laptop" if "macbook" in m else "Mini PC" if "mac mini" in m else
            "Desktop" if re.search(r"imac|mac pro|mac studio", m) else "")


# --------------------------------------------------------------------------- Linux

def _read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


DMIDECODE_CMD = ["dmidecode", "-t", "1", "-t", "2", "-t", "17"]  # system, board, memory devices


def can_elevate():
    """On a Linux desktop, pkexec can ask for the admin password to read RAM sticks and serial numbers."""
    return (sys.platform.startswith("linux") and hasattr(os, "geteuid") and os.geteuid() != 0
            and bool(shutil.which("pkexec")) and bool(shutil.which("dmidecode"))
            and bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")))


def _lines_ok(cmd, **kw):
    try:
        return _run(cmd, timeout=kw.pop("timeout", 30), stdin=subprocess.DEVNULL, **kw)
    except (ScanError, OSError):
        return ""


def collect_linux(elevate=False):
    """elevate: if not root, ask for the admin password (pkexec) to run dmidecode. Only dmidecode runs as root."""
    raw = {"cpuinfo": _read("/proc/cpuinfo"), "meminfo": _read("/proc/meminfo"),
           "os_release": _read("/etc/os-release"), "dmi": {},
           "device_tree_model": _read("/proc/device-tree/model").replace("\0", ""),
           "device_tree_compatible": _read("/proc/device-tree/compatible").replace("\0", "\n"),
           "device_tree_serial": _read("/proc/device-tree/serial-number").replace("\0", "")}
    for key in ("board_vendor", "board_name", "board_serial", "board_version", "sys_vendor", "product_name",
                "product_serial", "bios_version", "chassis_type"):
        raw["dmi"][key] = _read(f"/sys/class/dmi/id/{key}").strip()
    raw["lsblk"] = _lines_ok(["lsblk", "-J", "-b", "-d", "-o", "NAME,MODEL,SERIAL,SIZE,ROTA,TRAN,TYPE,VENDOR,REV"])
    raw["lspci"] = _lines_ok(["lspci", "-mm", "-nn"])
    raw["lscpu"] = _lines_ok(["lscpu"], env={**os.environ, "LC_ALL": "C"})
    raw["power_supply"] = "\n".join(sorted(os.listdir("/sys/class/power_supply"))) \
        if os.path.isdir("/sys/class/power_supply") else ""
    mmc = []
    for dev in sorted(glob.glob("/sys/block/mmcblk*")):
        kind = _read(f"{dev}/device/type").strip()
        if kind:
            mmc.append("|".join([os.path.basename(dev), kind] + [_read(f"{dev}/device/{k}").strip()
                                                               for k in ("manfid", "oemid", "name", "serial", "date")]))
    raw["mmc"] = "\n".join(mmc)
    raw["dmidecode"] = _lines_ok(DMIDECODE_CMD) if shutil.which("dmidecode") else ""
    if "Memory Device" not in raw["dmidecode"] and elevate and can_elevate():
        raw["dmidecode"] = _lines_ok(["pkexec", *[shutil.which("dmidecode"), *DMIDECODE_CMD[1:]]], timeout=180)
    if shutil.which("nvidia-smi"):
        raw["nvidia_smi"] = _lines_ok(["nvidia-smi", "--query-gpu=name,memory.total,serial,pci.bus_id",
                                       "--format=csv,noheader"])
    raw["amd_vram"], raw["edid"] = {}, []
    for card in sorted(glob.glob("/sys/class/drm/card*")):
        vram = _read(f"{card}/device/mem_info_vram_total").strip()
        if vram.isdigit() and "-" not in os.path.basename(card):
            raw["amd_vram"][os.path.basename(os.path.realpath(f"{card}/device"))] = int(vram)
        if "-" in os.path.basename(card) and _read(f"{card}/status").strip() == "connected":
            try:
                with open(f"{card}/edid", "rb") as f:
                    edid = f.read()
            except OSError:
                continue
            if edid:  # connector name (card1-DP-2) and the monitor's EDID block, as hex
                raw["edid"].append([os.path.basename(card).split("-", 1)[1], edid.hex()])
    return raw


# ---- ARM boards (Raspberry Pi and friends): no DMI, details come from the device tree and /proc/cpuinfo
ARM_CORES = {"0xb76": "ARM1176", "0xc07": "Cortex-A7", "0xc08": "Cortex-A8", "0xc09": "Cortex-A9", "0xc0f": "Cortex-A15",
             "0xd03": "Cortex-A53", "0xd04": "Cortex-A35", "0xd05": "Cortex-A55", "0xd07": "Cortex-A57",
             "0xd08": "Cortex-A72", "0xd09": "Cortex-A73", "0xd0a": "Cortex-A75", "0xd0b": "Cortex-A76",
             "0xd0c": "Neoverse-N1", "0xd0d": "Cortex-A77", "0xd41": "Cortex-A78", "0xd44": "Cortex-X1",
             "0xd46": "Cortex-A510", "0xd47": "Cortex-A710", "0xd48": "Cortex-X2", "0xd4b": "Cortex-A78C"}
SOC_VENDORS = {"brcm": "Broadcom", "rockchip": "Rockchip", "allwinner": "Allwinner", "amlogic": "Amlogic",
               "qcom": "Qualcomm", "nvidia": "NVIDIA", "mediatek": "MediaTek", "fsl": "NXP", "nxp": "NXP",
               "ti": "Texas Instruments", "starfive": "StarFive", "sophgo": "Sophgo", "samsung": "Samsung"}
BOARD_VENDORS = {"raspberrypi": "Raspberry Pi", "radxa": "Radxa", "hardkernel": "Hardkernel", "pine64": "Pine64",
                 "xunlong": "Orange Pi", "friendlyarm": "FriendlyElec", "khadas": "Khadas", "nvidia": "NVIDIA",
                 "libretech": "Libre Computer", "beagle": "BeagleBoard.org", "starfive": "StarFive"}
PI_SOCS = {0: "BCM2835", 1: "BCM2836", 2: "BCM2837", 3: "BCM2711", 4: "BCM2712"}  # from the revision code
PI_RAM = {"BCM2835": "LPDDR2", "BCM2836": "LPDDR2", "BCM2837": "LPDDR2", "BCM2711": "LPDDR4", "BCM2712": "LPDDR4X"}
# SD card and eMMC makers (the card's manfid); the two lists don't share numbers.
SD_MAKERS = {0x01: "Panasonic", 0x02: "Toshiba", 0x03: "SanDisk", 0x1B: "Samsung", 0x1D: "ADATA", 0x27: "Phison",
             0x28: "Lexar", 0x31: "Silicon Power", 0x41: "Kingston", 0x74: "Transcend", 0x76: "Patriot"}
EMMC_MAKERS = {0x11: "Toshiba", 0x13: "Micron", 0x15: "Samsung", 0x45: "SanDisk", 0x70: "Kingston", 0x90: "SK hynix"}


def pi_revision(code):
    """Raspberry Pi revision code (cpuinfo 'Revision: c03130') -> (SoC, RAM in GB) for new-style codes."""
    try:
        rev = int(code, 16)
    except (TypeError, ValueError):
        return "", 0
    if not rev & (1 << 23):
        return "", 0  # old-style code (first Pis): no size in it
    return PI_SOCS.get((rev >> 12) & 0xF, ""), (256 << ((rev >> 20) & 7)) / 1024


def arm_soc(compatible):
    """The device tree's compatible list ('raspberrypi,400', 'brcm,bcm2711') -> (maker, 'BCM2711')."""
    lines = [x.strip() for x in (compatible or "").splitlines() if "," in x]
    if not lines:
        return "", ""
    maker, _, chip = lines[-1].partition(",")  # the last entry is the chip
    return SOC_VENDORS.get(maker, maker.capitalize()), chip.upper()


def arm_cpu(blocks, lscpu, compatible, revision):
    """The CPU part for an ARM board, or None if this isn't one."""
    cores = [b for b in blocks if "processor" in b and ("CPU part" in b or "ARMv" in b.get("model name", ""))]
    if not cores:
        return None
    names = [ARM_CORES.get(b.get("CPU part", "").lower(), "") for b in cores]
    if not all(names):  # fall back to lscpu's names ('Model name: Cortex-A72')
        names = re.findall(r"^Model name:\s*(.+)$", lscpu or "", re.M) or [b.get("model name", "") for b in cores]
    counts = {}
    for n in names:
        counts[n] = counts.get(n, 0) + 1
    summary = " + ".join(f"{c}× {n}" for n, c in counts.items() if n)
    maker, soc = arm_soc(compatible)
    pi_soc, _ = pi_revision(revision)
    if pi_soc:
        maker, soc = "Broadcom", pi_soc
    clock = re.search(r"^CPU max MHz:\s*([\d.]+)", lscpu or "", re.M)
    return part("CPU", soc or next(iter(counts)), maker or "ARM",
                fields={"cores": len(cores), "threads": len(cores),
                        "boost_clock": round(float(clock.group(1)) / 1000, 2) if clock else None},
                other=[("Cores", summary), ("Note", "Built into the board. Skip it unless you track it separately.")],
                source="/proc/cpuinfo")


def mmc_parts(text, sizes):
    """SD cards and eMMC, from pcscan.sh's 'mmc' lines (name|type|manfid|oemid|cardname|serial|date)."""
    parts = []
    for line in (text or "").splitlines():
        cols = (line.split("|") + [""] * 7)[:7]
        name, kind, manfid, _, cardname, serial, made = (c.strip() for c in cols)
        if not name or kind not in ("SD", "MMC"):
            continue
        try:
            maker_id = int(manfid, 16)
        except ValueError:
            maker_id = -1
        maker = (SD_MAKERS if kind == "SD" else EMMC_MAKERS).get(maker_id, "")
        cap = drive_size(sizes.get(name))
        label = "SD card" if kind == "SD" else "eMMC"
        if re.fullmatch(r"(0x)?0*", serial or "", re.I):
            serial = ""  # no serial
        p = part("Storage", f"{cap} {label}".strip(), maker, model=cardname, serial=serial,
                 fields={"capacity": cap, "storage_type": label}, other=[("Made", made)], source="/sys/block")
        p["_device"] = name
        parts.append(p)
    return parts


def linux_build_type(raw, dmi, unraid):
    """Desktop / Laptop / ... from what the scan found ('' if it can't tell)."""
    if clean(raw.get("device_tree_model")) and not clean(dmi.get("board_name")):
        return "Single-board computer"
    chassis = chassis_build_type(dmi.get("chassis_type"))
    if not chassis and re.search(r"^BAT", raw.get("power_supply") or "", re.M):
        return "Laptop"  # no chassis type, but it has a battery
    return chassis or ("NAS" if unraid else "")


def parse_edid(data):
    """A monitor's EDID (bytes): maker code, name and serial. None if it isn't EDID."""
    if len(data) < 128 or data[:8] != b"\x00\xff\xff\xff\xff\xff\xff\x00":
        return None
    maker = (data[8] << 8) | data[9]
    code = "".join(chr(((maker >> shift) & 0x1F) + 64) for shift in (10, 5, 0))
    name = serial = ""
    for i in range(54, 126, 18):  # the four display descriptors
        d = data[i:i + 18]
        if d[:3] == b"\0\0\0":
            text = d[5:18].split(b"\n")[0].decode("ascii", "replace").strip()
            if d[3] == 0xFC:
                name = text
            elif d[3] == 0xFF:
                serial = text
    number = int.from_bytes(data[12:16], "little")
    if not serial and number not in (0, 0x01010101, 0xFFFFFFFF):
        serial = str(number)
    return {"code": code, "name": name, "serial": serial, "year": data[17] + 1990 if 0 < data[17] < 255 else ""}


# Unraid's array/pool slots, from /var/local/emhttp/disks.ini: device name (sdb, nvme0n1) -> (slot, type)
def unraid_slots(text):
    slots, current = {}, {}
    for line in (text or "").splitlines() + ["[end]"]:
        line = line.strip()
        if line.startswith("["):
            if current.get("device") and current.get("name"):
                slots[current["device"]] = (current["name"], current.get("type", ""))
            current = {}
            continue
        key, eq, value = line.partition("=")
        if eq:
            current[key.strip()] = value.strip().strip('"')
    return slots


def unraid_slot_label(name, kind):
    """'parity' -> 'Parity', 'disk3' -> 'Array disk 3', 'cache' -> 'Cache pool', 'flash' -> 'Boot flash'."""
    m = re.fullmatch(r"(parity|disk)(\d*)", name)
    if m:
        return ("Parity" if m.group(1) == "parity" else "Array disk") + (f" {m.group(2)}" if m.group(2) else "")
    if name == "flash" or kind.lower() == "flash":
        return "Boot flash"
    return f"{name[:1].upper()}{name[1:]} pool"  # cache, cache2, nvme_pool...


def disk_of_partition(dev):
    """/dev/sda1 -> sda, /dev/nvme0n1p1 -> nvme0n1."""
    dev = (dev or "").strip().split("/")[-1].split("[")[0]
    m = re.fullmatch(r"(nvme\d+n\d+|mmcblk\d+)(p\d+)?", dev)
    return m.group(1) if m else re.sub(r"\d+$", "", dev)


# Add-in cards worth tracking on a server: HBAs / RAID cards and fast network cards.
SERVER_CARD_CLASS = re.compile(r"Serial Attached SCSI|RAID bus|SCSI storage|Fibre Channel|Ethernet controller|"
                               r"Network controller|Infiniband", re.I)
FAST_NIC = re.compile(r"10-?Gig|10GbE|10GBASE|[2-9]5G|40G|100G|ConnectX|\bX5[1-5]0|\bXL?710|\bX722|\bE810|"
                      r"\b8259[89]|AQC1\d\d|AQtion|Solarflare|SFC9|Chelsio|BCM578[0-9]0|QL4\d|NetXtreme-E|\bT[456]\d{2}", re.I)
NIC_VENDORS = {"15B3": "Mellanox", "1924": "Solarflare", "1425": "Chelsio", "1D6A": "Aquantia", "8086": "Intel",
               "14E4": "Broadcom", "1077": "QLogic", "10EC": "Realtek", "1000": "Broadcom / LSI", "9005": "Adaptec",
               "103C": "HP", "1028": "Dell", "15D9": "Supermicro", "1590": "HPE"}


def parse_server_cards(lspci):
    cards, seen = [], set()
    for line in (lspci or "").splitlines():
        slot = line.split(" ", 1)[0]
        fields = re.findall(r'"([^"]*)"', line)
        if len(fields) < 3 or not SERVER_CARD_CLASS.search(fields[0]):
            continue
        is_nic = re.search(r"Ethernet|Network|Infiniband", fields[0], re.I)
        chip_id = re.search(r"\[([0-9a-f]{4})\]$", fields[1])
        chip_vendor = chip_id.group(1).upper() if chip_id else ""
        name = re.sub(r"\s*\[[0-9a-f]{4}\]$", "", fields[2])
        vendor_name = re.sub(r"\s*\[[0-9a-f]{4}\]$", "", fields[1])
        if is_nic and not FAST_NIC.search(f"{vendor_name} {name}") and chip_vendor not in ("15B3", "1924", "1425"):
            continue  # ordinary 1/2.5 GbE: part of the motherboard
        if not is_nic and chip_vendor in ("1AF4", "15AD", "80EE", "1234"):
            continue  # virtual controllers
        key = (slot.rsplit(".", 1)[0], name)  # a dual-port card shows up once per port
        if key in seen:
            continue
        seen.add(key)
        sub = re.search(r"\[([0-9a-f]{4})\]$", fields[4 if len(fields) > 5 else 3]) if len(fields) >= 5 else None
        maker = NIC_VENDORS.get(sub.group(1).upper(), "") if sub else ""
        brand = NIC_VENDORS.get(chip_vendor) or vendor(vendor_name) or vendor_name
        # The card's own name when lspci knows it ('9207-8i SAS2.1 HBA'), else the chip's.
        card = re.sub(r"\s*\[[0-9a-f]{4}\]$", "", fields[5 if len(fields) > 5 else 4]) if len(fields) >= 5 else ""
        if not card or re.fullmatch(r"Device|Subsystem", card, re.I) or card == name:
            card = name
        kind = "Network card" if is_nic else "Storage controller (HBA / RAID)"
        cards.append(part("Other", card, maker or brand, other=[("Type", kind), ("Chip", f"{brand} {name}"),
                                                              ("PCI slot", slot)], source="lspci"))
    return cards


def parse_linux(raw):
    parts, warnings = [], []
    dmi = dict(raw.get("dmi") or {})
    pretty = re.search(r'^PRETTY_NAME="?([^"\n]+)', raw.get("os_release", ""), re.M)
    unraid = re.search(r'version="?([^"\n]+)', raw.get("unraid_version", ""))
    computer = {"os": f"Unraid {unraid.group(1)}" if unraid else pretty.group(1) if pretty else "Linux",
                "maker": vendor(dmi.get("sys_vendor")),
                "model": clean(dmi.get("product_name")), "serial": clean_serial(dmi.get("product_serial"))}

    blocks = [dict((k.strip(), v.strip()) for k, _, v in (line.partition(":") for line in block.splitlines()) if _)
              for block in raw.get("cpuinfo", "").split("\n\n")]
    board_info = {k: v for b in blocks for k, v in b.items() if k in ("Revision", "Serial", "Model", "Hardware")}
    dt_model = clean(raw.get("device_tree_model")) or board_info.get("Model", "")
    sbc = bool(dt_model) and not clean(dmi.get("board_name"))
    arm = arm_cpu(blocks, raw.get("lscpu"), raw.get("device_tree_compatible"), board_info.get("Revision"))
    if arm:
        parts.append(arm)
    cpus = {}
    for info in blocks if not arm else []:
        if "model name" in info:
            cpus.setdefault(info.get("physical id", "0"), []).append(info)
    for threads in cpus.values():
        info = threads[0]
        cores = num(info.get("cpu cores"))
        parts.append(part("CPU", clean_cpu_name(info["model name"]), info.get("vendor_id", ""),
                          fields={"cores": int(cores) if cores else None, "threads": len(threads)},
                          source="/proc/cpuinfo"))

    for block in raw.get("dmidecode", "").split("\n\n"):  # serials that /sys only shows to root
        serial = re.search(r"^\s*Serial Number:\s*(.+)$", block, re.M)
        if not serial:
            continue
        if "Base Board Information" in block and not clean_serial(dmi.get("board_serial")):
            dmi["board_serial"] = serial.group(1).strip()
        elif "System Information" in block and not computer["serial"]:
            computer["serial"] = clean_serial(serial.group(1))

    if sbc:  # 'Raspberry Pi 400 Rev 1.0' + 'raspberrypi,400'
        compat = [x for x in (raw.get("device_tree_compatible") or "").splitlines() if "," in x]
        prefix = compat[0].split(",")[0] if compat else ""
        maker = BOARD_VENDORS.get(prefix) or ("Raspberry Pi" if dt_model.startswith("Raspberry Pi") else
                                              prefix.capitalize() or dt_model.split(" ")[0])
        rev = re.search(r"\s+Rev\s+(\S+)$", dt_model)
        board = dt_model[:rev.start()] if rev else dt_model
        serial = board_info.get("Serial", "") or clean(raw.get("device_tree_serial"))
        _, soc = arm_soc(raw.get("device_tree_compatible"))
        soc = pi_revision(board_info.get("Revision"))[0] or soc
        computer.update(maker=maker, model=dt_model, serial=clean_serial(serial.lstrip("0")) if serial else "")
        parts.append(part("Motherboard", board, maker, serial=computer["serial"], fields={"chipset": soc},
                          other=[("Revision", rev.group(1) if rev else ""),
                                 ("Revision code", board_info.get("Revision", "")),
                                 ("Note", "The board itself: for a single-board computer, this is the computer.")],
                          source="device tree"))
    if clean(dmi.get("board_name")):
        board_name, board_code = split_board_code(dmi["board_name"])
        parts.append(part("Motherboard", board_name, dmi.get("board_vendor"), model=board_code,
                          serial=dmi.get("board_serial"), fields={"chipset": board_chipset(dmi["board_name"])},
                          other=[("Revision", clean(dmi.get("board_version"))), ("BIOS", clean(dmi.get("bios_version")))],
                          source="/sys/class/dmi"))

    modules = []
    for block in raw.get("dmidecode", "").split("\n\n"):
        if "Memory Device" not in block:
            continue
        info = dict((k.strip(), v.strip()) for k, _, v in (line.partition(":") for line in block.splitlines()) if _)
        cap = size_text(info.get("Size", ""))
        if not cap:
            continue  # empty slot
        speed = num(info.get("Speed", "").split(" ")[0])
        ram_type = clean(info.get("Type"))
        modules.append(part("RAM", ram_name(cap, ram_type, speed), ram_vendor(info.get("Manufacturer"), info.get("Part Number")),
                            model=info.get("Part Number"), serial=info.get("Serial Number"),
                            fields={"capacity": cap, "ram_type": ram_type if ram_type in SMBIOS_MEMORY.values() else "",
                                    "ram_speed": speed, "ram_module": {"DIMM": "DIMM", "SODIMM": "SODIMM"}.get(info.get("Form Factor"), "")},
                            other=[("Slot", clean(info.get("Locator")))], source="dmidecode"))
    pi_soc, pi_gb = pi_revision(board_info.get("Revision"))
    if modules:
        parts += group_ram(modules)
    elif sbc:  # soldered to the board: no sticks to read, root or not
        total = re.search(r"MemTotal:\s+(\d+)\s*kB", raw.get("meminfo", ""))
        gib = pi_gb or (int(total.group(1)) * 1024 / 2 ** 30 if total else 0)
        if gib:
            nice = next((s for s in (0.25, 0.5, 1, 2, 3, 4, 6, 8, 12, 16, 24, 32, 64) if s >= gib * 0.97), round(gib))
            cap = f"{nice:g} GB" if nice >= 1 else f"{int(nice * 1024)} MB"
            parts.append(part("RAM", f"{cap} {PI_RAM.get(pi_soc, '')}".strip(), fields={
                "capacity": cap, "ram_type": PI_RAM.get(pi_soc, ""), "ram_module": "Soldered"},
                other=[("Note", "Soldered to the board. Skip it unless you track it separately.")],
                source="revision code" if pi_gb else "/proc/meminfo"))
    else:
        total = re.search(r"MemTotal:\s+(\d+)\s*kB", raw.get("meminfo", ""))
        if total:
            gib = int(total.group(1)) * 1024 / 2 ** 30
            nice = next((s for s in (2, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128, 192, 256, 512) if s >= gib), round(gib))
            parts.append(part("RAM", f"{nice} GB total", fields={"capacity": f"{nice} GB"},
                              other=[("Note", "Total memory only. Run the scan as root to see each stick.")],
                              source="/proc/meminfo"))
            warnings.append("Only total memory could be read: each RAM stick's details need root (sudo).")

    amd_vram = {slot.split(":", 1)[-1].rsplit(".", 1)[0]: size for slot, size in (raw.get("amd_vram") or {}).items()}
    nvidia = {}  # PCI slot ("01:00") -> (name, VRAM, serial), from nvidia-smi
    for line in raw.get("nvidia_smi", "").splitlines():
        cols = [c.strip() for c in line.split(",")]
        if len(cols) >= 4:
            mib = num(cols[1].split(" ")[0])
            vram = f"{round(mib / 1024)} GB" if mib else ""
            serial = cols[2] if re.fullmatch(r"\d{6,}", cols[2]) else ""
            nvidia[cols[3].lower().split(":", 1)[-1].rsplit(".", 1)[0]] = (cols[0], vram, serial)
    for line in raw.get("lspci", "").splitlines():
        fields = re.findall(r'"([^"]*)"', line)
        if len(fields) < 3 or not re.search(r"VGA|3D controller|Display controller", fields[0]):
            continue
        chip_vendor = re.search(r"\[([0-9a-f]{4})\]$", fields[1])
        brand = PCI_CHIP_VENDORS.get(chip_vendor.group(1).upper(), "") if chip_vendor else vendor(fields[1])
        name = re.sub(r"\s*\[[0-9a-f]{4}\]$", "", fields[2])
        bracket = re.search(r"\[([^\]]+)\]", name)  # 'AD104 [GeForce RTX 4070]' -> 'GeForce RTX 4070'
        chip = bracket.group(1) if bracket else name
        if is_virtual_gpu(f"{brand} {chip}"):
            continue
        card = ""
        if len(fields) >= 5:
            sub = re.search(r"\[([0-9a-f]{4})\]$", fields[4 if len(fields) > 5 else 3])
            card = PCI_VENDORS.get(sub.group(1).upper(), "") if sub else ""
        integrated = brand == "Intel" or is_integrated_gpu(chip)
        slot = line.split(" ", 1)[0].lower().rsplit(".", 1)[0]
        smi = nvidia.get(slot)
        if not smi and slot in amd_vram and not integrated:
            smi = (chip, memory_size(amd_vram[slot]), "")
        if re.search(r"ASPEED|Matrox|G200", f"{fields[1]} {chip}", re.I):
            continue  # server board's remote-management (IPMI) display chip
        gpu = part("GPU", smi[0] if smi else chip, brand if integrated else card or brand,
                   serial=smi[2] if smi else "", fields={
                       "chipset": smi[0] if smi else chip, "gpu_form_factor": "Integrated" if integrated else "PCIe",
                       **({"vram": smi[1]} if smi and smi[1] else {})},
                   other=[("Note", "Built into the CPU. Skip it unless you track it separately." if integrated else "")],
                   source="nvidia-smi" if slot in nvidia else "lspci")
        parts.append(gpu)

    try:
        devices = json.loads(raw.get("lsblk") or "{}").get("blockdevices", [])
    except ValueError:
        devices = []
    slots = unraid_slots(raw.get("disks_ini"))
    boot = disk_of_partition(raw.get("boot", "").strip().splitlines()[0]) if raw.get("boot", "").strip() else ""
    cards = mmc_parts(raw.get("mmc"), {d.get("name"): d.get("size") for d in devices})
    for card in cards:
        if card.pop("_device") == boot:
            card["other"].insert(0, ["Note", "Boot drive"])
    parts += cards
    for d in devices:
        if d.get("type") != "disk" or re.match(r"(loop|ram|zram|sr|fd|nbd|md|dm-|mmcblk)", d.get("name", "")):
            continue
        model = clean(d.get("model")) or clean(d.get("vendor"))
        tran = (d.get("tran") or "").lower()
        if not model or not num(d.get("size")) or re.search(r"virtual|qemu|vbox|vmware|^0x[0-9a-f]+$", model, re.I) \
                or tran == "virtio" or d.get("name", "").startswith("vd"):
            continue
        bus = {"nvme": "NVMe", "sata": "SATA", "usb": "USB", "ata": "SATA", "sas": "SAS"}.get(tran, tran.upper())
        rota = d.get("rota")
        media = "hdd" if rota in (True, "1", 1) else "ssd" if rota in (False, "0", 0) else ""
        drive = storage_part(model, d.get("serial"), d.get("size"), bus, media, d.get("rev"), "lsblk")
        if not drive["manufacturer"] and clean(d.get("vendor")) and clean(d.get("vendor")) != model:
            drive["manufacturer"] = vendor(d.get("vendor"))  # USB sticks: vendor 'SanDisk', model 'Cruzer Fit'
        name = d.get("name", "")
        if name in slots and name != boot:
            drive["other"].insert(0, ["Unraid slot", unraid_slot_label(*slots[name])])
        if name == boot:
            drive["other"].insert(0, ["Note", "Unraid boot flash drive (holds the license)" if unraid
                                      else "Boot drive"])
        parts.append(drive)

    parts += parse_server_cards(raw.get("lspci"))
    computer["type"] = linux_build_type(raw, dmi, unraid)

    for connector, hexdata in raw.get("edid") or []:
        try:
            info = parse_edid(bytes.fromhex(hexdata))
        except ValueError:
            info = None
        if not info or not info["name"]:
            continue  # built-in laptop screens usually have no name
        parts.append(part("Monitor", info["name"], MONITOR_VENDORS.get(info["code"], info["code"]), serial=info["serial"],
                          other=[("Connected to", connector), ("Made in", info["year"])], source="EDID"))
    return computer, parts, warnings


RAW_MAGIC = "#PCSCAN-RAW"


def parse_raw_bundle(text):
    """Split pcscan.sh output into the raw dict parse_linux takes."""
    if not text.lstrip().startswith(RAW_MAGIC):
        raise ValueError("This isn't output from the PC Parts Inventory scan script.")
    raw = {"dmi": {}}
    for chunk in re.split(r"^#PCSCAN-SECTION ", text, flags=re.M)[1:]:
        name, _, body = chunk.partition("\n")
        name, body = name.strip(), body.rstrip("\n")
        if name.startswith("dmi."):
            raw["dmi"][name[4:]] = body.strip()
        elif name == "edid":  # 'HDMI-A-1 00ffffff…' per monitor
            raw["edid"] = [line.split(None, 1) for line in body.splitlines() if len(line.split(None, 1)) == 2]
        elif name == "amd_vram":  # '0000:03:00.0 17163091968' per card
            raw["amd_vram"] = {a: int(b) for a, b in (line.split() for line in body.splitlines()
                                                         if len(line.split()) == 2 and line.split()[1].isdigit())}
        else:
            raw[name] = body
    return raw


def scan_from_raw(text, received_at=""):
    """Turn the scan script's output (from an Unraid server or any Linux box) into a scan dict."""
    raw = parse_raw_bundle(text)
    computer, parts, warnings = parse_linux(raw)
    if not parts:
        raise ValueError("The scan didn't find any hardware.")
    computer["hostname"] = raw.get("hostname", "").strip().splitlines()[0] if raw.get("hostname", "").strip() else ""
    chosen = build_type(raw.get("build_type"))  # set in the script: wins over what was detected
    computer["type"] = chosen or computer.get("type", "")
    computer["build_name"] = clean(raw.get("build_name"))
    return {"format": SCAN_FORMAT, "version": SCAN_VERSION,
            "scanned_at": received_at or datetime.now().isoformat(timespec="seconds"),
            "computer": computer, "parts": parts, "warnings": warnings}


# --------------------------------------------------------------------------- public

def scan(elevate=False):
    """Scan this computer. Raises ScanError if nothing at all could be read.
    elevate: on Linux, ask for the admin password (pkexec) to read RAM sticks and serial numbers."""
    system = platform.system()
    warnings = []
    if system == "Windows":
        computer, parts = parse_windows(collect_windows())
    elif system == "Darwin":
        computer, parts = parse_macos(collect_macos())
    elif system == "Linux":
        computer, parts, warnings = parse_linux(collect_linux(elevate))
    else:
        raise ScanError(f"Scanning isn't supported on {system}.")
    if not parts:
        raise ScanError("No hardware details could be read on this computer.")
    computer["hostname"] = platform.node()
    computer.setdefault("os", system)
    return {"format": SCAN_FORMAT, "version": SCAN_VERSION,
            "scanned_at": datetime.now().isoformat(timespec="seconds"),
            "computer": computer, "parts": parts, "warnings": warnings}


def read_scan_file(path):
    """Load a .pcscan file, or the scan script's text output. Raises ValueError if it's neither."""
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    if text.lstrip().startswith(RAW_MAGIC):
        return scan_from_raw(text)
    try:
        data = json.loads(text)
    except ValueError:
        raise ValueError("This isn't a PC Parts Inventory scan file.") from None
    if not isinstance(data, dict) or data.get("format") != SCAN_FORMAT or not isinstance(data.get("parts"), list):
        raise ValueError("This isn't a PC Parts Inventory scan file.")
    for p in data["parts"]:
        if not isinstance(p, dict):
            raise ValueError("The scan file is damaged.")
        p.setdefault("extra", {})
        p.setdefault("other", [])
    data.setdefault("computer", {})
    data.setdefault("warnings", [])
    return data


def write_scan_file(data, path):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


if __name__ == "__main__":  # python pc_scan.py [out.pcscan] -> scan and print or save
    result = scan()
    if len(sys.argv) > 1:
        write_scan_file(result, sys.argv[1])
        print(f"Saved {len(result['parts'])} parts to {os.path.abspath(sys.argv[1])}")
    else:
        print(json.dumps(result, indent=2, ensure_ascii=False))
