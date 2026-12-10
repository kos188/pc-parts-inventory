"""PC Parts Inventory - a hobbyist desktop app for tracking PC hardware and the builds it goes into.

Run:  python pc_inventory.py
Data is stored in inventory.db (SQLite). No third-party packages needed (tkinter + sqlite3).
Builds can be saved to / opened from .pcbuild files (plain JSON) to share or archive a whole PC.
Builds can also sync between computers through the companion server in server/ (File -> Sync Settings).
"""

import csv
import json
import os
import queue
import re
import shlex
import shutil
import sqlite3
import sys
import threading
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import pc_listing
import pc_scan

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")

if IS_LINUX and getattr(sys, "frozen", False):
    # The packaged app points LD_LIBRARY_PATH at its own bundled libraries. Undo that for the system tools it
    # starts (lsblk, lspci, pkexec, gsettings, the web browser), which need the system's libraries.
    if "LD_LIBRARY_PATH_ORIG" in os.environ:
        os.environ["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH_ORIG"]
    else:
        os.environ.pop("LD_LIBRARY_PATH", None)

APP_VERSION = "1.6.0"  # bump this, then push a matching tag (v1.1.0) to publish a release
UPDATE_REPO = "kos188/pc-parts-inventory"


def _data_dir():
    """Where inventory.db lives.

    - Running as a script: next to the script.
    - Packaged Windows exe: next to the exe (portable - carry it on a USB stick).
    - Packaged macOS .app: ~/Library/Application Support (app bundles aren't writable).
    - Packaged Linux app: ~/.local/share/pc-parts-inventory (or $XDG_DATA_HOME), so the program itself
      can live anywhere, ~/.local/bin included.
    """
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parent
    if IS_MAC:
        d = Path.home() / "Library" / "Application Support" / "PC Parts Inventory"
        d.mkdir(parents=True, exist_ok=True)
        return d
    if IS_LINUX:
        d = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "pc-parts-inventory"
        d.mkdir(parents=True, exist_ok=True)
        return d
    return Path(sys.executable).resolve().parent


DB_PATH = _data_dir() / "inventory.db"
BUILD_FILE_FORMAT = "pc-parts-inventory-build"

CATEGORIES = [
    "CPU", "GPU", "Motherboard", "RAM", "Storage", "PSU", "Case",
    "CPU Cooler", "Case Fan", "Monitor", "Peripheral", "Cable/Adapter", "Other",
]
# Parts every working PC needs (GPU is optional because of integrated graphics).
CORE_PARTS = ["CPU", "CPU Cooler", "Motherboard", "RAM", "Storage", "PSU", "Case"]
# What kind of machine a build is, and the parts it needs to be complete. A laptop's or mini PC's board, cooler,
# case and power are the machine itself; a single-board computer (a Raspberry Pi) is its board.
BUILD_TYPES = pc_scan.BUILD_TYPES
BUILD_CORE_PARTS = {"Desktop": CORE_PARTS, "Server": CORE_PARTS, "NAS": CORE_PARTS,
                    "Laptop": ["CPU", "RAM", "Storage"], "Mini PC": ["CPU", "RAM", "Storage"],
                    "Single-board computer": ["Motherboard", "Storage", "PSU"], "Other": []}


def build_kind(value):
    """A build's type, tidied: one of BUILD_TYPES (builds from before types existed are desktops)."""
    return pc_scan.build_type(value) or "Desktop"
CONDITIONS = ["New", "Like New", "Used", "Refurbished", "Faulty"]
STATUSES = ["In Stock", "Installed", "Reserved", "For Sale", "Sold", "RMA"]

# What the search box can look in (custom fields are added as "field:<key>").
SEARCH_COLUMNS = [("name", "Name"), ("manufacturer", "Brand"), ("model", "Model / Part #"), ("serial", "Serial #"),
                  ("category", "Category"), ("location", "Location"), ("build", "Build"),
                  ("specs", "Other specs"), ("notes", "Notes")]

# Build filter choices (besides individual build names)
F_ALL = "All parts"
F_NONE = "Not in a build"
F_ANY = "In any build"

# Free-text extras pre-filled in the Specs box (the common specs are proper fields now, see DEFAULT_FIELDS).
SPEC_TEMPLATES = {
    "CPU": "TDP: \n",
    "GPU": "Length (mm): \nPower connectors: \n",
    "Motherboard": "M.2 slots: \n",
    "RAM": "Timings: \nModules: \n",
    "Storage": "Interface: \nHealth: \n",
    "PSU": "Efficiency: \nModular: \nATX 3.x / 12VHPWR: \n",
    "Case": "Max GPU length: \nMax cooler height: \nColor: \n",
    "CPU Cooler": "Size: \nSocket support: \nHeight (mm): \n",
    "Case Fan": "Size: \nRGB: \nConnector: \n",
}

# ---- custom fields
# Each part can have extra fields depending on its category. You can add/edit/remove them
# (Parts → Custom Fields…); these are the ones a new inventory starts with.
FIELD_TYPES = {"text": "Text", "number": "Number", "choice": "Choice list", "size": "Size (MB / GB / TB)"}
SIZE_UNITS = ["MB", "GB", "TB"]
DEFAULT_FIELDS = [
    {"key": "socket", "label": "Socket", "type": "choice", "categories": ["CPU", "Motherboard", "CPU Cooler"],
     "options": ["AM4", "AM5", "LGA1151", "LGA1200", "LGA1700", "LGA1851", "sTR5", "SP5"]},
    {"key": "cores", "label": "Cores", "type": "number", "unit": "", "categories": ["CPU"]},
    {"key": "threads", "label": "Threads", "type": "number", "unit": "", "categories": ["CPU"]},
    {"key": "base_clock", "label": "Base clock", "type": "number", "unit": "GHz", "categories": ["CPU"]},
    {"key": "boost_clock", "label": "Boost clock", "type": "number", "unit": "GHz", "categories": ["CPU"]},
    {"key": "gpu_form_factor", "label": "Form factor", "type": "choice", "categories": ["GPU"],
     "options": ["PCIe", "MXM", "Integrated", "External (eGPU)"]},
    {"key": "chipset", "label": "Chipset", "type": "text", "categories": ["GPU", "Motherboard"]},
    {"key": "vram", "label": "VRAM", "type": "size", "categories": ["GPU"]},
    {"key": "ram_module", "label": "Module type", "type": "choice", "categories": ["RAM"],
     "options": ["DIMM", "SODIMM", "CAMM2", "Soldered"]},
    {"key": "ram_type", "label": "Memory type", "type": "choice", "categories": ["RAM", "Motherboard"],
     "options": ["DDR3", "DDR4", "DDR5", "LPDDR4X", "LPDDR5", "LPDDR5X"]},
    {"key": "capacity", "label": "Capacity", "type": "size", "categories": ["RAM", "Storage"]},
    {"key": "ram_speed", "label": "Speed", "type": "number", "unit": "MT/s", "categories": ["RAM"]},
    {"key": "storage_type", "label": "Drive type", "type": "choice", "categories": ["Storage"],
     "options": ["NVMe SSD", "SATA SSD", "HDD", "SSHD", "USB / External", "SD card", "eMMC"]},
    {"key": "storage_form_factor", "label": "Form factor", "type": "choice", "categories": ["Storage"],
     "options": ["M.2 2280", "M.2 2242", "M.2 2230", "2.5\"", "3.5\"", "U.2", "mSATA"]},
    {"key": "board_form_factor", "label": "Form factor", "type": "choice", "categories": ["Motherboard", "Case"],
     "options": ["E-ATX", "ATX", "Micro-ATX", "Mini-ITX", "Mini-DTX"]},
    {"key": "wattage", "label": "Wattage", "type": "number", "unit": "W", "categories": ["PSU"]},
    {"key": "psu_form_factor", "label": "Form factor", "type": "choice", "categories": ["PSU"],
     "options": ["ATX", "SFX", "SFX-L", "TFX", "Flex ATX"]},
    {"key": "cooler_type", "label": "Cooler type", "type": "choice", "categories": ["CPU Cooler"],
     "options": ["Air", "AIO liquid", "Custom loop", "Low profile"]},
]
# Old "Label: value" lines from the specs templates that move into fields when the database is upgraded.
SPEC_MIGRATION = {
    "CPU": {"Socket": "socket"},
    "GPU": {"Chipset": "chipset", "VRAM": "vram"},
    "Motherboard": {"Socket": "socket", "Chipset": "chipset", "Form factor": "board_form_factor"},
    "RAM": {"Type (DDR4/DDR5)": "ram_type", "Capacity": "capacity", "Speed": "ram_speed"},
    "Storage": {"Type (NVMe/SATA SSD/HDD)": "storage_type", "Capacity": "capacity"},
    "PSU": {"Wattage": "wattage"},
    "Case": {"Form factor": "board_form_factor"},
    "CPU Cooler": {"Type (Air/AIO)": "cooler_type"},
}
OLD_TEMPLATE_LABELS = {"Cores/Threads", "Base/Boost clock", "RAM type/slots", "Capacity", "Speed", "VRAM",
                       "Chipset", "Socket", "Form factor", "Wattage", "Type (DDR4/DDR5)",
                       "Type (NVMe/SATA SSD/HDD)", "Type (Air/AIO)"}


def _num_text(v):
    return f"{v:g}" if isinstance(v, float) else str(v)


def parse_size(text):
    """'2tb', '2 TB', '512' (GB), '1.5 T' -> '2 TB' / '512 GB' / '1.5 TB'. None if it isn't a size."""
    m = re.fullmatch(r"\s*([0-9]+(?:[.,][0-9]+)?)\s*([mgt])?i?b?\s*", str(text), re.I)
    if not m:
        return None
    num = float(m.group(1).replace(",", "."))
    unit = (m.group(2) or "g").upper() + "B"
    return f"{num:g} {unit}"


def size_in_gb(text):
    s = parse_size(text)
    if not s:
        return None
    num, unit = s.split()
    return float(num) * {"MB": 1 / 1024, "GB": 1, "TB": 1024}[unit]


def normalize_field(fdef, raw):
    """Clean up a typed value. Returns (value, error); an empty value is ('', None)."""
    raw = str(raw if raw is not None else "").strip()
    if not raw:
        return "", None
    kind = fdef.get("type")
    if kind == "number":
        unit = fdef.get("unit") or ""
        text = raw[: -len(unit)].strip() if unit and raw.lower().endswith(unit.lower()) else raw
        try:
            num = float(text.replace(",", ""))
        except ValueError:
            return None, f"{fdef['label']} must be a number" + (f" (in {unit})" if unit else "") + "."
        return (int(num) if num.is_integer() else num), None
    if kind == "size":
        value = parse_size(raw)
        if value is None:
            return None, f"{fdef['label']} must be a size like 512 GB or 2 TB."
        return value, None
    return raw, None


def format_field(fdef, value, with_label=False):
    """How a field value reads in the table summary and the details panel."""
    if value in (None, ""):
        return ""
    text = _num_text(value)
    if fdef.get("type") == "number":
        unit = fdef.get("unit") or ""
        if unit:
            text = f"{text} {unit}"
        elif not with_label:
            text = f"{text} {fdef['label'].lower()}"
    return text


def part_extra(row):
    """The custom field values of a part row/dict."""
    raw = row["extra"] if hasattr(row, "keys") and "extra" in row.keys() else None
    if raw is None and isinstance(row, dict):
        raw = row.get("extra")
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def clean_fields(defs):
    """Validate a list of field definitions (from settings, a build file or the server)."""
    out, keys = [], set()
    for d in defs if isinstance(defs, list) else []:
        if not isinstance(d, dict) or not d.get("key") or not d.get("label") or d["key"] in keys:
            continue
        keys.add(d["key"])
        out.append({"key": str(d["key"]), "label": str(d["label"]),
                    "type": d.get("type") if d.get("type") in FIELD_TYPES else "text",
                    "unit": str(d.get("unit") or ""),
                    "options": [str(o) for o in d.get("options") or [] if str(o).strip()],
                    "categories": [str(c) for c in d.get("categories") or []]})
    return out

# (key, header label, width, anchor)
MAIN_COLUMNS = [
    ("id", "ID", 45, "e"),
    ("category", "Category", 95, "w"),
    ("manufacturer", "Brand", 100, "w"),
    ("name", "Name / Model", 220, "w"),
    ("summary", "Key Specs", 200, "w"),
    ("quantity", "Qty", 45, "e"),
    ("build_name", "Build", 130, "w"),
    ("status", "Status", 80, "w"),
    ("condition", "Condition", 85, "w"),
    ("location", "Location", 100, "w"),
    ("price", "Unit Price", 80, "e"),
    ("purchase_date", "Purchased", 90, "w"),
]
BUILD_COLUMNS = [
    ("category", "Category", 100, "w"),
    ("manufacturer", "Brand", 100, "w"),
    ("name", "Name", 230, "w"),
    ("summary", "Key Specs", 200, "w"),
    ("model", "Model / Part #", 120, "w"),
    ("quantity", "Qty", 45, "e"),
    ("condition", "Condition", 85, "w"),
    ("price", "Unit Price", 85, "e"),
    ("line_total", "Total", 90, "e"),
]

FIELDS = [
    "category", "manufacturer", "name", "model", "serial", "quantity", "condition",
    "status", "location", "price", "purchase_date", "warranty_until", "specs", "notes",
]


# --------------------------------------------------------------------------- helpers

def _to_int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _to_float(value):
    if value in (None, ""):
        return None
    try:
        return round(float(str(value).replace("$", "").replace(",", "")), 2)
    except (TypeError, ValueError):
        return None


def split_serials(text):
    """One serial per unit: 'A1, B2;C3' -> ['A1', 'B2', 'C3']."""
    return [x.strip() for x in re.split(r"[,;\n]", text or "") if x.strip()]


def _valid_date(text):
    if not text:
        return True
    try:
        date.fromisoformat(text)
        return True
    except ValueError:
        return False


def money(v):
    return f"${v:,.2f}" if v is not None else ""


def cat_order(row):
    return (CATEGORIES.index(row["category"]) if row["category"] in CATEGORIES else len(CATEGORIES),
            (row["manufacturer"] or "").lower(), (row["name"] or "").lower())


def clean_part(row):
    """Normalise a part dict coming from a CSV or .pcbuild file."""
    data = {k: str(row.get(k) if row.get(k) is not None else "").strip() for k in FIELDS}
    extra = row.get("extra")
    data["extra"] = {str(k): v for k, v in extra.items() if isinstance(v, (str, int, float)) and v != ""} \
        if isinstance(extra, dict) else {}
    data["category"] = data["category"] or "Other"
    data["quantity"] = _to_int(data["quantity"], 1)
    data["price"] = _to_float(data["price"])
    data["condition"] = data["condition"] or "New"
    data["status"] = data["status"] or "In Stock"
    return data


def new_uid():
    return str(uuid.uuid4())


# ---- Scan This PC: every scanned part becomes a list of rows you check, edit or untick before adding it.
SCAN_BASIC = [("manufacturer", "Brand"), ("name", "Name"), ("model", "Model / Part #"),
              ("serial", "Serial # (one per unit)"), ("quantity", "Quantity")]
SCAN_REQUIRED = {"name", "quantity"}  # rows that can't be unticked


def scan_rows(scanned, all_fields):
    """The review rows for one scanned part: dicts with key, label, value and use (ticked)."""
    labels = {f["key"]: f["label"] for f in all_fields}
    rows = [{"key": k, "label": label, "value": _num_text(scanned.get(k) if scanned.get(k) is not None else ""),
             "use": True} for k, label in SCAN_BASIC]
    rows += [{"key": f"extra:{k}", "label": labels.get(k, k.replace("_", " ").capitalize()), "value": _num_text(v),
              "use": True} for k, v in (scanned.get("extra") or {}).items() if v not in (None, "")]
    if "price" in scanned:  # listings: the store's price, unticked (it may not be what you paid)
        rows.insert(4, {"key": "price", "label": "Price paid (each)", "value": str(scanned["price"] or ""),
                        "use": False})
    for i, entry in enumerate(scanned.get("other") or []):
        if isinstance(entry, (list, tuple)) and len(entry) >= 2 and str(entry[1]).strip():
            rows.append({"key": f"other:{i}", "label": str(entry[0]), "value": str(entry[1]),
                         "use": bool(entry[2]) if len(entry) > 2 else True})
    return rows


def scan_row_is_field(row, category_fields):
    """True if the row fills one of the category's fields; False if it would go into Other specs."""
    return row["key"].startswith("extra:") and row["key"][6:] in {f["key"] for f in category_fields}


def reviewed_part(category, rows, all_fields, category_fields):
    """Turn reviewed rows into part data for Inventory.save. Returns (data, error)."""
    data = {k: "" for k in FIELDS}
    data["price"] = None
    data["category"] = category if category in CATEGORIES else "Other"
    defs = {f["key"]: f for f in all_fields}
    extra, specs = {}, []
    for row in rows:
        key, value = row["key"], str(row["value"]).strip()
        if not (row["use"] or key in SCAN_REQUIRED) or not value:
            continue
        if key == "price":
            price = _to_float(value)
            if price is None:
                return None, "Price must be a number."
            data["price"] = price
        elif not key.startswith(("extra:", "other:")):
            data[key] = value
        elif scan_row_is_field(row, category_fields):
            clean, err = normalize_field(defs[key[6:]], value)
            if err:
                return None, err
            if clean != "":
                extra[key[6:]] = clean
        else:
            specs.append(f"{row['label']}: {value}")
    if not data["name"]:
        return None, "Please enter a name."
    if not str(data["quantity"] or "1").isdigit() or int(data["quantity"] or 1) < 1:
        return None, "Quantity must be a whole number."
    data["quantity"] = int(data["quantity"] or 1)
    serials = split_serials(data["serial"])
    if serials and len(serials) != data["quantity"]:
        return None, (f"Quantity is {data['quantity']} but {len(serials)} serial number(s) given.\n"
                      "Enter one serial per unit, separated by commas, or untick Serial #.")
    data["serial"] = ", ".join(serials)
    data["extra"] = extra
    data["specs"] = "\n".join(specs)
    return data, None


def sync_status(status, build_id):
    """Putting a part in a build marks it Installed; taking it out puts it back In Stock."""
    if build_id and status == "In Stock":
        return "Installed"
    if not build_id and status == "Installed":
        return "In Stock"
    return status


# --------------------------------------------------------------------------- data

class Inventory:
    PART_SELECT = ("SELECT p.*, b.name AS build_name FROM parts p "
                   "LEFT JOIN builds b ON b.id = p.build_id")

    def __init__(self, path=DB_PATH):
        self.path = path
        self.on_change = None  # called after local edits that need syncing
        self.conn = sqlite3.connect(path, timeout=15)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """CREATE TABLE IF NOT EXISTS parts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL,
                manufacturer TEXT DEFAULT '',
                name TEXT NOT NULL,
                model TEXT DEFAULT '',
                serial TEXT DEFAULT '',
                quantity INTEGER NOT NULL DEFAULT 1,
                condition TEXT DEFAULT 'New',
                status TEXT DEFAULT 'In Stock',
                location TEXT DEFAULT '',
                price REAL,
                purchase_date TEXT DEFAULT '',
                warranty_until TEXT DEFAULT '',
                specs TEXT DEFAULT '',
                notes TEXT DEFAULT '',
                updated_at TEXT,
                build_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS builds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                description TEXT DEFAULT '',
                notes TEXT DEFAULT '',
                created_at TEXT
            );
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
            -- synced builds deleted here, waiting to be deleted on the server too
            CREATE TABLE IF NOT EXISTS sync_deleted (uid TEXT PRIMARY KEY, rev INTEGER);"""
        )
        # Upgrade databases made by older versions of the app.
        def add_cols(table, cols):
            have = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for name, decl in cols:
                if name not in have:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        add_cols("parts", [("build_id", "INTEGER"), ("uid", "TEXT"), ("extra", "TEXT NOT NULL DEFAULT '{}'")])
        # uid: same build/part on every computer; sync_rev: server revision last synced;
        # dirty: count of local changes not yet sent to the server.
        add_cols("builds", [("uid", "TEXT"), ("updated_at", "TEXT"), ("sync_rev", "INTEGER"),
                            ("dirty", "INTEGER NOT NULL DEFAULT 1"), ("kind", "TEXT NOT NULL DEFAULT ''")])
        for table in ("parts", "builds"):
            for (rowid,) in self.conn.execute(f"SELECT id FROM {table} WHERE uid IS NULL").fetchall():
                self.conn.execute(f"UPDATE {table} SET uid = ? WHERE id = ?", (new_uid(), rowid))
        self.conn.execute("UPDATE builds SET updated_at = COALESCE(created_at, ?) WHERE updated_at IS NULL",
                          (self._now(),))
        self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS builds_uid ON builds(uid)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS parts_uid ON parts(uid)")
        self.conn.commit()
        self._fields_cache = None
        if self.conn.execute("SELECT 1 FROM settings WHERE key = 'custom_fields'").fetchone() is None:
            # First run with custom fields: start with the defaults (not "changed", so a server copy wins).
            self.set_setting("custom_fields", json.dumps(DEFAULT_FIELDS))
            self._migrate_specs()

    def _migrate_specs(self):
        """Move 'Socket: AM5'-style lines from the old specs templates into the new fields."""
        defs = {f["key"]: f for f in self.fields()}
        for r in self.conn.execute("SELECT id, category, specs, extra FROM parts").fetchall():
            mapping = SPEC_MIGRATION.get(r["category"], {})
            extra, kept, changed = part_extra(r), [], False
            for line in (r["specs"] or "").splitlines():
                label, sep, value = line.partition(":")
                label, value = label.strip(), value.strip()
                if sep and label in mapping and mapping[label] in defs:
                    if not value:
                        changed = True  # empty template line: drop it
                        continue
                    clean, err = normalize_field(defs[mapping[label]], value)
                    if not err and mapping[label] not in extra:
                        extra[mapping[label]] = clean
                        changed = True
                        continue
                elif sep and not value and label in OLD_TEMPLATE_LABELS:
                    changed = True
                    continue
                kept.append(line)
            if changed:
                self.conn.execute("UPDATE parts SET specs = ?, extra = ? WHERE id = ?",
                                  ("\n".join(kept).strip(), json.dumps(extra), r["id"]))
        self.conn.commit()

    # ---- custom fields
    def fields(self):
        # Re-read every time (a sync on another connection may have changed them); parse only on change.
        raw = self.setting("custom_fields", "[]")
        if self._fields_cache is None or self._fields_cache[0] != raw:
            try:
                parsed = clean_fields(json.loads(raw))
            except ValueError:
                parsed = []
            self._fields_cache = (raw, parsed)
        return self._fields_cache[1]

    def fields_for(self, category):
        return [f for f in self.fields() if not f["categories"] or category in f["categories"]]

    def set_fields(self, defs, changed=True, updated_at=None):
        """Save field definitions. changed=False when they came from the sync server."""
        self.set_setting("custom_fields", json.dumps(clean_fields(defs)))
        self._fields_cache = None
        if changed:
            self.set_setting("fields_dirty", _to_int(self.setting("fields_dirty", "0")) + 1)
            self.set_setting("fields_updated_at", updated_at or self._utcnow())
            if self.on_change:
                self.on_change()

    def merge_fields(self, defs):
        """Add field definitions we don't have yet (from a build file or synced build)."""
        have = {f["key"] for f in self.fields()}
        new = [f for f in clean_fields(defs) if f["key"] not in have]
        if new:
            self.set_fields([*self.fields(), *new])

    def used_fields(self, rows):
        keys = {k for r in rows for k in part_extra(r)}
        return [f for f in self.fields() if f["key"] in keys]

    def field_values(self, key, category=None):
        """Values used so far for one field (for suggestions while typing)."""
        sql, args = "SELECT extra FROM parts WHERE extra LIKE ?", [f'%"{key}"%']
        if category:
            sql += " AND category = ?"
            args.append(category)
        seen = {}
        for (raw,) in self.conn.execute(sql, args):
            v = part_extra({"extra": raw}).get(key)
            if v not in (None, ""):
                seen[_num_text(v).lower()] = _num_text(v)
        return sorted(seen.values(), key=str.lower)
    # ---- settings
    def setting(self, key, default=""):
        r = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return r[0] if r else default

    def set_setting(self, key, value):
        self.conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, str(value)))
        self.conn.commit()

    # ---- change tracking for sync
    def _touch(self, *build_ids):
        """Mark builds as changed locally so the next sync sends them."""
        ids = {i for i in build_ids if i}
        for i in ids:
            self.conn.execute("UPDATE builds SET dirty = dirty + 1, updated_at = ? WHERE id = ?",
                              (self._utcnow(), i))
        if ids and self.on_change:
            self.on_change()

    def has_unsynced(self):
        return bool(self.conn.execute("SELECT 1 FROM builds WHERE dirty > 0 OR sync_rev IS NULL").fetchone()
                    or self.conn.execute("SELECT 1 FROM sync_deleted").fetchone()
                    or _to_int(self.setting("fields_dirty", "0")) > 0)

    @staticmethod
    def _now():
        return datetime.now().isoformat(timespec="seconds")

    @staticmethod
    def _utcnow():
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    # ---- parts
    def search_in(self):
        """The fields the search box looks in (None = everything). Set with set_search_in."""
        try:
            keys = json.loads(self.setting("search_in", "null"))
        except ValueError:
            return None
        return set(keys) if isinstance(keys, list) and keys else None

    def set_search_in(self, keys):
        self.set_setting("search_in", json.dumps(sorted(keys) if keys else None))

    def search_texts(self, row, keys=None, defs=None):
        """The pieces of text a part can be found by, limited to the chosen fields."""
        out = []
        for key, _ in SEARCH_COLUMNS:
            if keys is None or key in keys:
                v = row["build_name"] if key == "build" else row[key]
                if v not in (None, ""):
                    out.append(str(v))
        if defs is None:
            defs = {f["key"]: f for f in self.fields()}
        for k, v in part_extra(row).items():
            if keys is None or f"field:{k}" in keys:
                out.append(_num_text(v))
                if k in defs:
                    out.append(format_field(defs[k], v))
        return out

    def search(self, text="", category="All", status="All", build=F_ALL, search_in="saved"):
        """Parts matching the filters. Every word of text must appear in one of the searched fields."""
        if search_in == "saved":
            search_in = self.search_in()
        sql = self.PART_SELECT + " WHERE 1=1"
        args = []
        if category != "All":
            sql += " AND p.category = ?"
            args.append(category)
        if status != "All":
            sql += " AND p.status = ?"
            args.append(status)
        if build == F_NONE:
            sql += " AND p.build_id IS NULL"
        elif build == F_ANY:
            sql += " AND p.build_id IS NOT NULL"
        elif build != F_ALL:
            sql += " AND b.name = ?"
            args.append(build)
        rows = self.conn.execute(sql + " ORDER BY p.category, p.manufacturer, p.name", args).fetchall()
        words = text.casefold().split()
        if words:
            defs = {f["key"]: f for f in self.fields()}

            def hit(r):
                hay = "\n".join(self.search_texts(r, search_in, defs)).casefold()
                return all(w in hay for w in words)
            rows = [r for r in rows if hit(r)]
        return rows

    def get(self, part_id):
        return self.conn.execute(self.PART_SELECT + " WHERE p.id = ?", (part_id,)).fetchone()

    def save(self, data, part_id=None):
        row = {k: data.get(k, "") for k in FIELDS}
        row["build_id"] = data.get("build_id") or None
        row["status"] = sync_status(row["status"], row["build_id"])
        row["updated_at"] = self._now()
        if "extra" in data or part_id is None:  # editing without "extra" keeps the part's field values
            row["extra"] = json.dumps({k: v for k, v in part_extra(data).items() if v not in (None, "")})
        old_build = None
        if part_id is None:
            row["uid"] = new_uid()
            cols = ", ".join(row)
            marks = ", ".join("?" * len(row))
            cur = self.conn.execute(f"INSERT INTO parts ({cols}) VALUES ({marks})", list(row.values()))
            part_id = cur.lastrowid
        else:
            old = self.get(part_id)
            old_build = old["build_id"] if old else None
            sets = ", ".join(f"{k} = ?" for k in row)
            self.conn.execute(f"UPDATE parts SET {sets} WHERE id = ?", [*row.values(), part_id])
        self._touch(old_build, row["build_id"])
        self.conn.commit()
        return part_id

    def delete(self, ids):
        builds = [r["build_id"] for r in map(self.get, ids) if r]
        self.conn.executemany("DELETE FROM parts WHERE id = ?", [(i,) for i in ids])
        self._touch(*builds)
        self.conn.commit()

    def assign(self, ids, build_id):
        """Put parts into a build (or take them out with build_id=None)."""
        touched = {build_id}
        for i in ids:
            r = self.get(i)
            if r is None:
                continue
            touched.add(r["build_id"])
            self.conn.execute("UPDATE parts SET build_id = ?, status = ?, updated_at = ? WHERE id = ?",
                              (build_id, sync_status(r["status"], build_id), self._now(), i))
        self._touch(*touched)
        self.conn.commit()

    def find_serials(self, serials):
        """Parts that already have any of these serial numbers: {serial: part row}."""
        wanted = {s.casefold(): s for s in serials if s}
        found = {}
        if not wanted:
            return found
        for r in self.conn.execute(self.PART_SELECT + " WHERE p.serial != ''").fetchall():
            for s in split_serials(r["serial"]):
                if s.casefold() in wanted:
                    found[wanted[s.casefold()]] = r
        return found

    def add_scanned(self, parts, build_name="", condition="Used", location="", notes="", build_id=None, kind=""):
        """Save reviewed parts from a scan or listing, in a new build (build_name, of type kind), an existing
        one (build_id) or neither. Returns (build_id or None, part ids)."""
        if build_id is None and build_name.strip():
            build_id = self.create_build(self.unique_build_name(build_name), notes=notes, kind=kind)
        ids = []
        for p in parts:
            note = "\n".join(x for x in (p.get("notes", ""), notes) if x)
            ids.append(self.save({**p, "price": _to_float(p.get("price")), "condition": condition,
                                  "location": location, "notes": note,
                                  "status": "Installed" if build_id else "In Stock", "build_id": build_id}))
        if build_id is not None:
            self._touch(build_id)
        return build_id, ids

    def find_models(self, model):
        """Parts with this model / part number (case doesn't matter)."""
        if not str(model or "").strip():
            return []
        return self.conn.execute(self.PART_SELECT + " WHERE p.model = ? COLLATE NOCASE",
                                 (str(model).strip(),)).fetchall()

    def known_values(self, column, category=None):
        """Values already used in a column (for suggestions while typing)."""
        sql, args = f"SELECT DISTINCT {column} FROM parts WHERE {column} != ''", []
        if category:
            sql += " AND category = ?"
            args.append(category)
        rows = self.conn.execute(sql + f" ORDER BY {column} COLLATE NOCASE", args)
        return [r[0] for r in rows]

    # ---- builds
    def builds(self):
        return self.conn.execute(
            """SELECT b.*, COUNT(p.id) AS part_count,
                      COALESCE(SUM(p.price * p.quantity), 0) AS total
               FROM builds b LEFT JOIN parts p ON p.build_id = b.id
               GROUP BY b.id ORDER BY b.name COLLATE NOCASE""").fetchall()

    def get_build(self, build_id):
        return self.conn.execute("SELECT * FROM builds WHERE id = ?", (build_id,)).fetchone()

    def build_by_uid(self, uid):
        return self.conn.execute("SELECT * FROM builds WHERE uid = ?", (uid,)).fetchone()

    def build_by_name(self, name):
        return self.conn.execute("SELECT * FROM builds WHERE name = ?", (name,)).fetchone()

    def build_parts(self, build_id):
        rows = self.conn.execute(self.PART_SELECT + " WHERE p.build_id = ?", (build_id,)).fetchall()
        return sorted(rows, key=cat_order)

    def create_build(self, name, description="", notes="", kind=""):
        """Raises sqlite3.IntegrityError if the name is taken."""
        cur = self.conn.execute(
            "INSERT INTO builds (name, description, notes, kind, created_at, uid, updated_at, dirty) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
            (name, description, notes, build_kind(kind), self._now(), new_uid(), self._utcnow()))
        self._touch(cur.lastrowid)
        self.conn.commit()
        return cur.lastrowid

    def update_build(self, build_id, name, description, notes, kind=None):
        """kind=None keeps the build's type."""
        if kind is not None:
            self.conn.execute("UPDATE builds SET kind = ? WHERE id = ?", (build_kind(kind), build_id))
        self.conn.execute("UPDATE builds SET name = ?, description = ?, notes = ? WHERE id = ?",
                          (name, description, notes, build_id))
        self._touch(build_id)
        self.conn.commit()

    def delete_build(self, build_id, sync=True):
        """Deletes the build only; its parts stay in the inventory, unassigned.

        sync=False is used when the server told us it was deleted (nothing to send back)."""
        b = self.get_build(build_id)
        if b is None:
            return
        ids = [r["id"] for r in self.build_parts(build_id)]
        self.conn.executemany("UPDATE parts SET build_id = NULL, status = ?, updated_at = ? WHERE id = ?",
                              [(sync_status(r["status"], None), self._now(), r["id"])
                               for r in map(self.get, ids)])
        self.conn.execute("DELETE FROM builds WHERE id = ?", (build_id,))
        if sync and b["sync_rev"] is not None:
            self.conn.execute("INSERT OR REPLACE INTO sync_deleted (uid, rev) VALUES (?, ?)",
                              (b["uid"], b["sync_rev"]))
            if self.on_change:
                self.on_change()
        self.conn.commit()

    def unique_build_name(self, name):
        name = name.strip() or "Imported build"
        candidate, n = name, 2
        while self.build_by_name(candidate):
            candidate, n = f"{name} ({n})", n + 1
        return candidate

    # ---- build files (.pcbuild = JSON)
    def export_build(self, build_id, path):
        b = self.get_build(build_id)
        data = {
            "format": BUILD_FILE_FORMAT,
            "version": 1,
            "exported": self._now(),
            "name": b["name"],
            "type": build_kind(b["kind"]),
            "description": b["description"] or "",
            "notes": b["notes"] or "",
            "parts": [{**{k: r[k] for k in FIELDS}, "extra": part_extra(r)} for r in self.build_parts(build_id)],
            "fields": self.used_fields(self.build_parts(build_id)),
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

    @staticmethod
    def read_build_file(path):
        """Returns the build dict, or raises ValueError if it isn't a valid build file."""
        try:
            with open(path, encoding="utf-8-sig") as f:
                data = json.load(f)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
            raise ValueError(f"Couldn't read the file:\n{e}") from e
        if (not isinstance(data, dict) or data.get("format") != BUILD_FILE_FORMAT
                or not isinstance(data.get("parts"), list)):
            raise ValueError("This isn't a PC Parts Inventory build file.")
        data["parts"] = [clean_part(p) for p in data["parts"] if isinstance(p, dict) and p.get("name")]
        return data

    def import_build(self, data):
        self.merge_fields(data.get("fields"))
        build_id = self.create_build(self.unique_build_name(str(data.get("name", ""))),
                                     str(data.get("description") or ""), str(data.get("notes") or ""),
                                     kind=str(data.get("type") or ""))
        for part in data["parts"]:
            self.save({**part, "build_id": build_id})
        return build_id

    # ---- sync (see SyncClient)
    def sync_doc(self, build_id):
        b = self.get_build(build_id)
        return {
            "format": BUILD_FILE_FORMAT, "version": 1, "name": b["name"], "type": build_kind(b["kind"]),
            "description": b["description"] or "", "notes": b["notes"] or "",
            "parts": [{"uid": r["uid"], **{k: r[k] for k in FIELDS}, "extra": part_extra(r)}
                      for r in self.build_parts(build_id)],
            "fields": self.used_fields(self.build_parts(build_id)),
        }

    def apply_remote_build(self, uid, doc, rev, updated_at):
        """Make the local copy of a build match the server's. Doesn't mark anything as changed."""
        have = {f["key"] for f in self.fields()}
        new_defs = [f for f in clean_fields(doc.get("fields")) if f["key"] not in have]
        if new_defs:  # (an older sync server doesn't sync field definitions on their own)
            self.set_fields([*self.fields(), *new_defs], changed=False)
        b = self.build_by_uid(uid)
        name = str(doc.get("name") or "").strip() or "Synced build"
        other = self.build_by_name(name)
        if other is not None and (b is None or other["id"] != b["id"]):
            name = self.unique_build_name(name)
        desc, notes = str(doc.get("description") or ""), str(doc.get("notes") or "")
        # An app older than build types sends none: keep the type we have.
        kind = build_kind(doc["type"]) if doc.get("type") else (b["kind"] if b is not None else "") or "Desktop"
        if b is None:
            build_id = self.conn.execute(
                "INSERT INTO builds (name, description, notes, kind, created_at, uid, updated_at, sync_rev, dirty) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (name, desc, notes, kind, self._now(), uid, updated_at, rev)).lastrowid
        else:
            build_id = b["id"]
            self.conn.execute("UPDATE builds SET name = ?, description = ?, notes = ?, kind = ?, updated_at = ?, "
                              "sync_rev = ?, dirty = 0 WHERE id = ?",
                              (name, desc, notes, kind, updated_at, rev, build_id))

        def key(p):
            return tuple(str(p.get(k) or "").strip().lower()
                         for k in ("category", "manufacturer", "name", "model", "serial"))

        raw_parts = [p for p in doc.get("parts") or [] if isinstance(p, dict) and p.get("name")]
        doc_uids = {str(p.get("uid")) for p in raw_parts if p.get("uid")}
        current = [dict(r) for r in self.build_parts(build_id)]
        keep = set()
        for raw in raw_parts:
            part = clean_part(raw)
            puid = str(raw.get("uid") or "") or new_uid()
            row = self.conn.execute("SELECT id FROM parts WHERE uid = ?", (puid,)).fetchone()
            if row is None:
                # Same part entered on both computers before they first synced: match it up
                # instead of ending up with two copies.
                match = next((r for r in current if r["id"] not in keep and r["uid"] not in doc_uids
                              and key(r) == key(part)), None)
                if match:
                    self.conn.execute("UPDATE parts SET uid = ? WHERE id = ?", (puid, match["id"]))
                    row = {"id": match["id"]}
            values = {**part, "build_id": build_id, "status": sync_status(part["status"], build_id),
                      "updated_at": self._now(), "extra": json.dumps(part["extra"])}
            if "extra" not in raw and row is not None:
                del values["extra"]  # sent by an app older than custom fields: keep our values
            if row is None:
                cols = ", ".join([*values, "uid"])
                marks = ", ".join("?" * (len(values) + 1))
                part_id = self.conn.execute(f"INSERT INTO parts ({cols}) VALUES ({marks})",
                                            [*values.values(), puid]).lastrowid
            else:
                part_id = row["id"]
                sets = ", ".join(f"{k} = ?" for k in values)
                self.conn.execute(f"UPDATE parts SET {sets} WHERE id = ?", [*values.values(), part_id])
            keep.add(part_id)
        # Parts taken out of the build on the other computer stay here as spares.
        for r in current:
            if r["id"] not in keep:
                self.conn.execute("UPDATE parts SET build_id = NULL, status = ?, updated_at = ? WHERE id = ?",
                                  (sync_status(r["status"], None), self._now(), r["id"]))
        self.conn.commit()
        return build_id

    # ---- CSV
    def export_csv(self, path):
        rows = self.conn.execute(self.PART_SELECT + " ORDER BY p.id").fetchall()
        defs = self.fields()
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            # Custom fields get one column each, headed "field:<key>" (e.g. field:capacity).
            w.writerow(["id", *FIELDS, "build", *(f"field:{d['key']}" for d in defs)])
            for r in rows:
                extra = part_extra(r)
                w.writerow([r["id"], *(r[k] for k in FIELDS), r["build_name"] or "",
                            *(_num_text(extra.get(d["key"], "")) for d in defs)])
        return len(rows)

    def import_csv(self, path):
        count = 0
        with open(path, newline="", encoding="utf-8-sig") as f:
            defs = {d["key"]: d for d in self.fields()}
            by_label = {}
            for d in self.fields():
                by_label.setdefault(d["label"].lower(), []).append(d)
            for row in csv.DictReader(f):
                data = clean_part(row)
                if not data["name"]:
                    continue
                for col, value in row.items():
                    col = (col or "").strip()
                    d = defs.get(col[6:]) if col.lower().startswith("field:") else None
                    if d is None:  # also accept a plain field label as the column name
                        d = next((x for x in by_label.get(col.lower(), [])
                                  if not x["categories"] or data["category"] in x["categories"]), None)
                    if d and value and value.strip():
                        clean, err = normalize_field(d, value)
                        data["extra"][d["key"]] = clean if not err else value.strip()
                build_name = (row.get("build") or "").strip()
                if build_name:
                    b = self.build_by_name(build_name)
                    data["build_id"] = b["id"] if b else self.create_build(build_name)
                self.save(data)
                count += 1
        return count


# --------------------------------------------------------------------------- sync

class SyncError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def _ssl_context():
    """For https servers: packaged macOS apps don't see the system certificates, so use certifi's."""
    import ssl
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Hand redirects back to SyncClient.request, which follows them for every method (urllib only
    follows GET/HEAD/POST, so a PUT to a server behind an http→https proxy failed with "Server error 301")."""

    def redirect_request(self, *args, **kwargs):
        return None


def _ts(text):
    """Parse a timestamp for comparing edits; old local-time values are taken as this computer's time."""
    try:
        t = datetime.fromisoformat(str(text))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return t if t.tzinfo else t.astimezone()


class _Redirected(Exception):
    pass


class SyncClient:
    """Two-way sync of builds with the companion server (server/sync_server.py).

    Each build has a uid shared by every computer, the server revision it last synced (sync_rev)
    and a count of unsent local changes (dirty). If both sides changed a build, the newest edit wins.
    Only builds (and the parts in them) sync; spare parts stay on each computer.
    Uses its own database connection so it can run on a background thread.
    """

    def __init__(self, db_path, url, token, timeout=10):
        self.url = url.strip().rstrip("/")
        if self.url and "://" not in self.url:
            self.url = "http://" + self.url
        self.token, self.timeout, self.db_path = token.strip(), timeout, db_path
        self.stats = {"sent": 0, "received": 0, "deleted": 0, "fields": None}
        self.moved_to = None  # the server's new address, if it redirected us
        self._opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=_ssl_context()))

    def _follow(self, error, path):
        """A redirect (e.g. a reverse proxy sending http:// to https://): switch to the new address if it's
        the same server name and the same API path. Returns True to retry the request there."""
        from urllib.parse import urlsplit
        target = error.headers.get("Location", "") if error.headers else ""
        old, new = urlsplit(self.url + path), urlsplit(urllib.parse.urljoin(self.url + path, target))
        if not target or not new.path.endswith(path.split("?")[0]) or new.scheme not in ("http", "https"):
            return False
        if new.hostname != old.hostname or (old.scheme == "https" and new.scheme == "http"):
            raise SyncError(f"The sync server sent the app to a different address ({new.scheme}://{new.netloc}). "
                            "If that's right, enter it in File → Sync Settings.", error.code)
        base = new.path[: len(new.path) - len(path.split("?")[0])]
        self.url = self.moved_to = f"{new.scheme}://{new.netloc}{base}".rstrip("/")
        return True

    def request(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        for _ in range(4):  # the request, plus a few redirects
            req = urllib.request.Request(self.url + path, data=data, method=method)
            req.add_header("Accept", "application/json")
            if data is not None:
                req.add_header("Content-Type", "application/json")
            if self.token:
                req.add_header("Authorization", f"Bearer {self.token}")
            try:
                return self._send(req, method, path)
            except _Redirected:
                continue
        raise SyncError(f"The sync server at {self.url} keeps redirecting. Check the address in Sync Settings.")

    def _send(self, req, method, path):
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                if self._follow(e, path):
                    raise _Redirected() from e
                raise SyncError(f"The sync server redirected {method} {path} somewhere unexpected "
                                f"({e.headers.get('Location', '?')}). Check the address in Sync Settings.", e.code) from e
            if e.code == 401:
                raise SyncError("The server rejected the sync token.") from e
            if e.code == 409:
                return 409, json.loads(e.read() or b"{}")
            raise SyncError(f"Server error {e.code} for {method} {path}", e.code) from e
        except (urllib.error.URLError, OSError, ValueError) as e:
            reason = getattr(e, "reason", e)
            raise SyncError(f"Can't reach the sync server at {self.url} ({reason})") from e

    # ---- hardware scans sent by pcscan.sh (server API 3)
    def server_api(self):
        status, info = self.request("GET", "/api/health")
        if info.get("app") != "pc-parts-inventory-sync":
            raise SyncError("That address isn't a PC Parts Inventory sync server.")
        return int(info.get("api") or 1)

    def scans(self):
        return self.request("GET", "/api/scans")[1].get("scans", [])

    def fetch_scan(self, scan_id):
        """The scan as a scan dict, ready for review. Raises SyncError or ValueError."""
        data = self.request("GET", f"/api/scans/{urllib.parse.quote(scan_id)}")[1]
        return pc_scan.scan_from_raw(data.get("text", ""), data.get("received_at", ""))

    def scan_command(self, token=None):
        """The one line to paste into the other computer's terminal. token=None: the sync token."""
        token = self.token if token is None else token
        auth = f"-H {shlex.quote('Authorization: Bearer ' + token)} " if token else ""
        env = f"PCSYNC_URL={shlex.quote(self.url)}" + (f" PCSYNC_TOKEN={shlex.quote(token)}" if token else "")
        return f"curl -fsSL {auth}{shlex.quote(self.url + '/api/scan-script')} | {env} bash"

    def check(self):
        """Test the URL and token. Returns how many builds the server has."""
        status, info = self.request("GET", "/api/health")
        if info.get("app") != "pc-parts-inventory-sync":
            raise SyncError("That address isn't a PC Parts Inventory sync server.")
        status, data = self.request("GET", "/api/builds")
        return sum(1 for b in data["builds"] if not b["deleted"])

    def run(self):
        if not self.url:
            raise SyncError("No sync server is set up.")
        db = Inventory(self.db_path)
        try:
            self._sync(db)
            if self.moved_to:  # remember the new address, so the next sync goes straight there
                db.set_setting("sync_url", self.moved_to)
        finally:
            db.conn.close()
        return self.stats

    # ---- the sync itself
    def _remote(self):
        return {b["uid"]: b for b in self.request("GET", "/api/builds")[1]["builds"]}

    def _pull(self, db, uid):
        status, data = self.request("GET", f"/api/builds/{uid}")
        if data.get("deleted") or not data.get("build"):
            b = db.build_by_uid(uid)
            if b is not None:
                db.delete_build(b["id"], sync=False)
                self.stats["deleted"] += 1
            return
        db.apply_remote_build(uid, data["build"], data["rev"], data["updated_at"])
        self.stats["received"] += 1

    def _push(self, db, b, base_rev, force=False):
        doc = db.sync_doc(b["id"])
        status, data = self.request("PUT", f"/api/builds/{b['uid']}", {
            "base_rev": base_rev, "updated_at": b["updated_at"], "build": doc, "force": force})
        if status == 409:
            return False  # changed on the server meanwhile; the next sync sorts it out
        # Only clear "dirty" if nothing changed locally while we were sending.
        cur = db.conn.execute("UPDATE builds SET sync_rev = ?, dirty = 0 WHERE id = ? AND dirty = ?",
                              (data["rev"], b["id"], b["dirty"]))
        if cur.rowcount == 0:
            db.conn.execute("UPDATE builds SET sync_rev = ? WHERE id = ?", (data["rev"], b["id"]))
        db.conn.commit()
        self.stats["sent"] += 1
        return True

    def _sync_fields(self, db):
        """Custom field definitions: one shared copy on the server, newest change wins."""
        try:
            _, r = self.request("GET", "/api/shared/fields")
        except SyncError as e:
            if e.code == 404:  # server from before custom fields: update the container to sync them
                self.stats["fields"] = "unsupported"
                return
            raise
        local_rev = db.setting("fields_rev") or None
        local_rev = int(local_rev) if local_rev else None
        dirty = _to_int(db.setting("fields_dirty", "0"))
        updated = db.setting("fields_updated_at") or db._utcnow()

        def push(base, force=False):
            status, data = self.request("PUT", "/api/shared/fields", {
                "base_rev": base, "updated_at": updated, "doc": db.fields(), "force": force})
            if status == 409:
                return
            db.set_setting("fields_rev", data["rev"])
            if _to_int(db.setting("fields_dirty", "0")) == dirty:
                db.set_setting("fields_dirty", 0)
            self.stats["fields"] = "sent"

        if r["rev"] is None:
            push(None)
        elif r["rev"] == local_rev:
            if dirty:
                push(r["rev"])
        elif not dirty or _ts(r["updated_at"]) >= _ts(updated):
            db.set_fields(r["doc"], changed=False)
            db.set_setting("fields_rev", r["rev"])
            db.set_setting("fields_dirty", 0)
            db.set_setting("fields_updated_at", r["updated_at"] or "")
            self.stats["fields"] = "received"
        else:
            push(r["rev"], force=True)

    def _sync(self, db):
        self._sync_fields(db)
        remote = self._remote()

        # 1. Builds deleted on this computer.
        for t in db.conn.execute("SELECT * FROM sync_deleted").fetchall():
            r = remote.get(t["uid"])
            if r is not None and not r["deleted"] and r["rev"] == t["rev"]:
                status, data = self.request("DELETE", f"/api/builds/{t['uid']}?base_rev={t['rev']}")
                if status == 200:
                    r["deleted"], r["rev"] = True, data["rev"]
            # If it was edited elsewhere after we deleted it, the edit wins and it comes back.
            db.conn.execute("DELETE FROM sync_deleted WHERE uid = ?", (t["uid"],))
            db.conn.commit()

        # 2. Builds made on both computers before they ever synced (e.g. a copied inventory.db):
        #    pair them up by name instead of ending up with two copies.
        local_uids = {r["uid"] for r in db.conn.execute("SELECT uid FROM builds")}
        by_name = {r["name"].lower(): r for r in remote.values() if not r["deleted"] and r["uid"] not in local_uids}
        for b in db.conn.execute("SELECT * FROM builds WHERE sync_rev IS NULL").fetchall():
            r = by_name.pop(b["name"].lower(), None)
            if r is not None and b["uid"] not in remote:
                db.conn.execute("UPDATE builds SET uid = ? WHERE id = ?", (r["uid"], b["id"]))
        db.conn.commit()

        # 3. Every local build.
        seen = set()
        for b in db.conn.execute("SELECT * FROM builds").fetchall():
            seen.add(b["uid"])
            r = remote.get(b["uid"])
            changed_here = b["dirty"] > 0 or b["sync_rev"] is None
            if r is None:
                self._push(db, b, None)
            elif r["deleted"]:
                if changed_here:
                    self._push(db, b, r["rev"], force=True)  # edited here after it was deleted: keep it
                else:
                    db.delete_build(b["id"], sync=False)
                    self.stats["deleted"] += 1
            elif r["rev"] == b["sync_rev"]:
                if changed_here:
                    self._push(db, b, r["rev"])
            elif not changed_here or _ts(r["updated_at"]) >= _ts(b["updated_at"]):
                self._pull(db, b["uid"])  # newer on the server
            else:
                self._push(db, b, r["rev"], force=True)  # both changed, ours is newer

        # 4. Builds that are only on the server.
        for uid, r in remote.items():
            if uid not in seen and not r["deleted"]:
                self._pull(db, uid)


# --------------------------------------------------------------------------- updates

class UpdateError(Exception):
    pass


def _version_tuple(text):
    nums = re.findall(r"\d+", str(text))
    return tuple(int(n) for n in nums[:3]) + (0,) * (3 - len(nums[:3]))


def _http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": f"PC-Parts-Inventory/{APP_VERSION}",
                                               "Accept": "application/vnd.github+json"})
    return urllib.request.urlopen(req, timeout=timeout, context=_ssl_context())


def check_for_update():
    """The newest release on GitHub as a dict, or None if this copy is up to date."""
    url = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"
    try:
        with _http_get(url, timeout=10) as r:
            rel = json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise UpdateError("No releases were found. (The GitHub repository has to be public, "
                              "and have at least one release.)") from e
        raise UpdateError(f"GitHub answered with error {e.code}.") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise UpdateError(f"Couldn't reach GitHub ({getattr(e, 'reason', e)}).") from e
    if _version_tuple(rel.get("tag_name")) <= _version_tuple(APP_VERSION):
        return None
    if IS_WIN:
        want = lambda n: n.lower().endswith(".exe")
    elif IS_MAC:
        want = lambda n: "macos" in n.lower() and n.lower().endswith(".zip")
    elif IS_LINUX:
        want = lambda n: f"linux-{linux_arch()}" in n.lower() and n.lower().endswith(".tar.gz")
    else:
        want = lambda n: False
    asset = next((a for a in rel.get("assets") or [] if want(a.get("name", ""))), None)
    return {"version": str(rel.get("tag_name", "")).lstrip("v"), "notes": rel.get("body") or "",
            "page": rel.get("html_url") or f"https://github.com/{UPDATE_REPO}/releases",
            "url": asset and asset.get("browser_download_url"), "size": asset and asset.get("size")}


def linux_arch():
    """The name used in the Linux download: x86_64 or arm64."""
    import platform
    machine = platform.machine().lower()
    return {"amd64": "x86_64", "aarch64": "arm64"}.get(machine, machine)


def can_self_update():
    """Only the packaged app can replace itself; running from source, use git pull instead."""
    return bool(getattr(sys, "frozen", False)) and (IS_WIN or IS_MAC or IS_LINUX)


def download_update(info, progress=None):
    """Download the new build next to the app. Returns the path of the downloaded file."""
    import tempfile
    target_dir = Path(sys.executable).resolve().parent if IS_WIN else Path(tempfile.mkdtemp(prefix="pcpi-update-"))
    dest = target_dir / ("PC-Parts-Inventory.update" if IS_WIN else "update.tar.gz" if IS_LINUX else "update.zip")
    try:
        with _http_get(info["url"], timeout=30) as r, open(dest, "wb") as f:
            total = int(r.headers.get("Content-Length") or info.get("size") or 0)
            done = 0
            while chunk := r.read(256 * 1024):
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    except PermissionError as e:
        raise UpdateError(f"Can't write to {target_dir}. Move the app to a folder you can write to.") from e
    except (urllib.error.URLError, OSError) as e:
        dest.unlink(missing_ok=True)
        raise UpdateError(f"The download failed ({getattr(e, 'reason', e)}).") from e
    if total and dest.stat().st_size != total:
        dest.unlink(missing_ok=True)
        raise UpdateError("The download was incomplete. Please try again.")
    return dest


def install_update(downloaded):
    """Start a helper that swaps in the new version once this app has quit, then reopens it.
    The caller must quit the app straight after."""
    import subprocess
    import tempfile
    pid = os.getpid()
    if IS_WIN:
        exe = Path(sys.executable).resolve()
        bat = Path(tempfile.gettempdir()) / f"pcpi-update-{pid}.bat"
        bat.write_text(
            "@echo off\r\n"
            "chcp 65001 >nul\r\n"
            "set tries=0\r\n"
            ":wait\r\n"
            "timeout /t 1 /nobreak >nul\r\n"
            f'move /y "{downloaded}" "{exe}" >nul 2>&1 && goto done\r\n'
            "set /a tries+=1\r\n"
            "if %tries% lss 60 goto wait\r\n"
            "exit /b 1\r\n"
            ":done\r\n"
            f'start "" "{exe}"\r\n'
            'del "%~f0"\r\n', encoding="utf-8")
        subprocess.Popen(["cmd.exe", "/c", str(bat)], creationflags=0x08000000,  # CREATE_NO_WINDOW
                         close_fds=True)
    elif IS_MAC:
        app = Path(sys.executable).resolve().parents[2]  # …/PC Parts Inventory.app
        if app.suffix != ".app":
            raise UpdateError("Couldn't find the app bundle to replace.")
        if not os.access(app.parent, os.W_OK):
            raise UpdateError(f"Can't write to {app.parent}. Update by downloading the new version instead.")
        unpack = downloaded.parent / "unpacked"
        subprocess.run(["ditto", "-x", "-k", str(downloaded), str(unpack)], check=True)
        new_app = next(unpack.glob("*.app"), None)
        if new_app is None:
            raise UpdateError("The download didn't contain the app.")
        script = downloaded.parent / "install.sh"
        q = lambda p: "'" + str(p).replace("'", "'\\''") + "'"
        script.write_text(
            "#!/bin/sh\n"
            f"while kill -0 {pid} 2>/dev/null; do sleep 0.5; done\n"
            f"rm -rf {q(str(app) + '.old')}\n"
            f"mv {q(app)} {q(str(app) + '.old')} || exit 1\n"
            f"if mv {q(new_app)} {q(app)}; then rm -rf {q(str(app) + '.old')}; "
            f"else mv {q(str(app) + '.old')} {q(app)}; fi\n"
            f"xattr -dr com.apple.quarantine {q(app)} 2>/dev/null\n"
            f"open {q(app)}\n"
            f"rm -rf {q(downloaded.parent)}\n")
        subprocess.Popen(["/bin/sh", str(script)], start_new_session=True, close_fds=True)
    elif IS_LINUX:
        import tarfile
        exe = Path(sys.executable).resolve()
        if not os.access(exe.parent, os.W_OK):
            raise UpdateError(f"Can't write to {exe.parent}. Update by downloading the new version instead.")
        new = exe.with_name(f".{exe.name}.new")
        try:
            with tarfile.open(downloaded) as tar:
                member = next((m for m in tar.getmembers() if m.isfile()
                               and Path(m.name).name == "PC-Parts-Inventory"), None)
                if member is None:
                    raise UpdateError("The download didn't contain the app.")
                with tar.extractfile(member) as src, open(new, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            new.chmod(0o755)
            os.replace(new, exe)  # safe while running: this process keeps the old file open until it quits
        except (OSError, tarfile.TarError) as e:
            new.unlink(missing_ok=True)
            raise UpdateError(f"Couldn't install the update ({e}).") from e
        finally:
            shutil.rmtree(downloaded.parent, ignore_errors=True)
        q = lambda p: "'" + str(p).replace("'", "'\\''") + "'"
        subprocess.Popen(["/bin/sh", "-c", f"while kill -0 {pid} 2>/dev/null; do sleep 0.5; done; exec {q(exe)}"],
                         start_new_session=True, close_fds=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        raise UpdateError("Automatic updates only work in the packaged apps.")


# --------------------------------------------------------------------------- themes

# Colours that ttk themes don't cover (hint text, status colours, plain text boxes).
PALETTES = {
    "light": {"muted": "#666666", "ok": "#2e7d32", "warn": "#b06000", "error": "#b00020", "faded": "#888888",
              "text_bg": "#ffffff", "text_fg": "#1c1c1c", "border": "#c8c8c8", "accent": "#005fb8",
              "select_bg": "#cce4f7", "select_fg": "#1c1c1c"},
    "dark": {"muted": "#a8a8a8", "ok": "#6ccb5f", "warn": "#f2a65a", "error": "#ff7b7b", "faded": "#8a8a8a",
             "text_bg": "#2b2b2b", "text_fg": "#f0f0f0", "border": "#3d3d3d", "accent": "#57c8ff",
             "select_bg": "#264f78", "select_fg": "#ffffff"},
}
THEME = {"mode": "light"}  # the theme in use right now ("light" or "dark")


def C(key):
    """A colour for the current theme."""
    return PALETTES[THEME["mode"]][key]


def system_prefers_dark(root=None):
    """root: a Tk window. On macOS, Tk can answer directly, without starting a process every check."""
    if IS_MAC and root is not None:
        try:
            return bool(int(root.tk.call("::tk::unsupported::MacWindowStyle", "isdark", ".")))
        except (tk.TclError, ValueError):
            pass  # older Tk: ask the system below
    try:
        if sys.platform == "win32":
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
                return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
        if IS_MAC:
            import subprocess
            out = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"],
                                 capture_output=True, text=True, timeout=3).stdout
            return "dark" in out.lower()
        if IS_LINUX:
            return linux_prefers_dark()
    except Exception:  # can't tell: assume light
        pass
    return False


def linux_prefers_dark():
    """GNOME and most GTK desktops: gsettings. KDE Plasma: the colour scheme's name in kdeglobals."""
    import subprocess
    if shutil.which("gsettings"):
        def gsetting(key):
            return subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", key],
                                  capture_output=True, text=True, timeout=3).stdout.strip().lower()
        scheme = gsetting("color-scheme")
        if "dark" in scheme:
            return True
        if "light" not in scheme and "dark" in gsetting("gtk-theme"):  # older or non-GNOME GTK desktops
            return True
    kde = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "kdeglobals"
    try:
        m = re.search(r"^ColorScheme=(.*)$", kde.read_text(errors="replace"), re.M)
        return bool(m and "dark" in m.group(1).lower())
    except OSError:
        return False


def style_titlebar(win):
    """Windows 10/11: make the window's title bar match the theme (it's drawn by Windows, not Tk)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        value = ctypes.c_int(1 if THEME["mode"] == "dark" else 0)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (newer / older Windows 10 builds)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(value),
                                                          ctypes.sizeof(value)) == 0:
                break
        # Ask Windows to redraw the frame now. (Toggling -alpha also works but can leave the window
        # "layered", which makes every redraw and resize of it much slower.)
        flags = 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020  # NOSIZE NOMOVE NOZORDER NOACTIVATE FRAMECHANGED
        ctypes.windll.user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, flags)
    except (AttributeError, OSError, tk.TclError):
        pass


def resource_path(name):
    """A file shipped with the app (PyInstaller unpacks them into sys._MEIPASS)."""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / name


def set_app_icon(root):
    """Use the app's icon for every window and the taskbar, instead of Tk's feather."""
    if IS_WIN:
        try:  # its own taskbar group, so Windows doesn't show python.exe's icon when run from source
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("PCPartsInventory.App")
        except (AttributeError, OSError):
            pass
    images = []
    for size in (256, 48, 32, 16):
        try:
            images.append(tk.PhotoImage(master=root, file=str(resource_path(f"icons/icon-{size}.png"))))
        except tk.TclError:
            pass
    if images:
        root.iconphoto(True, *images)
        root._app_icons = images  # keep a reference, or Tk drops the images


# ---- Linux: an entry in the desktop's applications menu
LINUX_WM_CLASS = "pc-parts-inventory"  # the windows' WM_CLASS, so the menu entry and the taskbar match up
LINUX_DESKTOP_FILE = "pc-parts-inventory.desktop"


def _xdg_data_home():
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def linux_launch_command():
    """How the menu entry starts the app: the packaged binary, or Python running this script."""
    if getattr(sys, "frozen", False):
        return [str(Path(sys.executable).resolve())]
    return [str(Path(sys.executable).resolve()), str(Path(__file__).resolve())]


def linux_desktop_entry():
    def quote(arg):  # the .desktop Exec quoting rules
        return '"' + re.sub(r'([\\"`$])', r"\\\1", arg).replace("%", "%%") + '"'
    return ("[Desktop Entry]\n"
            "Type=Application\n"
            "Name=PC Parts Inventory\n"
            "Comment=Keep track of your PC parts and builds\n"
            f"Exec={' '.join(quote(a) for a in linux_launch_command())}\n"
            "Icon=pc-parts-inventory\n"
            "Terminal=false\n"
            "Categories=Utility;\n"
            f"StartupWMClass={LINUX_WM_CLASS}\n")


def install_linux_menu_entry():
    """Add (or update) the app in the applications menu, for this user only. Returns the .desktop path."""
    data = _xdg_data_home()
    icon_dir = data / "icons" / "hicolor" / "256x256" / "apps"
    apps = data / "applications"
    icon_dir.mkdir(parents=True, exist_ok=True)
    apps.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(resource_path("icons/icon-256.png"), icon_dir / "pc-parts-inventory.png")
    path = apps / LINUX_DESKTOP_FILE
    path.write_text(linux_desktop_entry(), encoding="utf-8")
    path.chmod(0o755)
    return path


def refresh_linux_menu_entry():
    """If the app was added to the menu and has since moved, point the menu entry at where it is now."""
    path = _xdg_data_home() / "applications" / LINUX_DESKTOP_FILE
    try:
        if path.exists() and path.read_text(encoding="utf-8") != linux_desktop_entry():
            install_linux_menu_entry()
    except OSError:
        pass


def style_text(widget):
    """tk.Text isn't a themed widget: colour it to match by hand."""
    widget.config(background=C("text_bg"), foreground=C("text_fg"), insertbackground=C("text_fg"),
                  selectbackground=C("select_bg"), selectforeground=C("select_fg"),
                  relief="flat", borderwidth=0, highlightthickness=1,
                  highlightbackground=C("border"), highlightcolor=C("accent"), padx=6, pady=4)


def make_text(parent, **kw):
    t = tk.Text(parent, **kw)
    style_text(t)
    return t


# --------------------------------------------------------------------------- shared widgets

def _tree_font(style_name, fallback):
    from tkinter import font as tkfont
    spec = ttk.Style().lookup(style_name, "font") or fallback
    try:
        return tkfont.nametofont(spec)
    except tk.TclError:
        return tkfont.Font(font=spec)


def fit_column(tree, col, max_width=700):
    """Size a column to its widest value (like double-clicking a column edge in Excel)."""
    body, head = _tree_font("Treeview", "TkDefaultFont"), _tree_font("Treeview.Heading", "TkHeadingFont")
    idx = list(tree["columns"]).index(col)
    width = head.measure(tree.heading(col, "text")) + 28
    for iid in tree.get_children():
        values = tree.item(iid, "values")
        if idx < len(values):
            width = max(width, body.measure(str(values[idx])) + 24)
    tree.column(col, width=min(width, max_width))


def fit_all_columns(tree):
    for col in tree["columns"]:
        fit_column(tree, col)


def _column_at_edge(tree, x):
    """The column whose right edge is at x (the drag handle between two headings), or None."""
    cols = list(tree["displaycolumns"])
    if cols == ["#all"]:
        cols = list(tree["columns"])
    widths = [tree.column(c, "width") for c in cols]
    edge = -tree.xview()[0] * sum(widths)
    for c, w in zip(cols, widths):
        edge += w
        if abs(x - edge) <= 6:
            return c
    return None


def _tree_double_click(event):
    """Runs before a table's own double-click (e.g. "edit part"): handles the header row instead."""
    tree = event.widget
    region = tree.identify_region(event.x, event.y)
    if region == "separator" or (region == "heading" and _column_at_edge(tree, event.x)):
        col = _column_at_edge(tree, event.x)
        if col:
            fit_column(tree, col)
            tree.event_generate("<<ColumnsResized>>")
        return "break"
    if region in ("heading", "nothing"):
        return "break"  # don't open the selected part when double-clicking a header or empty space
    return None


def make_tree(parent, columns, sort_cb=None, layout=None):
    """A table. layout=(db, settings_key) remembers column widths between runs."""
    frame = ttk.Frame(parent)
    tree = ttk.Treeview(frame, columns=[c[0] for c in columns], show="headings", selectmode="extended")
    saved = {}
    if layout:
        try:
            saved = json.loads(layout[0].setting(layout[1], "{}"))
        except ValueError:
            pass
    tree.saved_layout = bool(saved)
    for key, label, width, anchor in columns:
        tree.heading(key, text=label, command=(lambda k=key: sort_cb(k)) if sort_cb else "")
        # No stretching: columns keep the width you give them, and the table scrolls sideways
        # when they're wider than the window (otherwise Tk won't let a column grow past the window).
        tree.column(key, width=_to_int(saved.get(key), width) or width, minwidth=30, anchor=anchor, stretch=False)
    tree.bindtags(("TreeHeaderClicks", *tree.bindtags()))
    tree.bind_class("TreeHeaderClicks", "<Double-1>", _tree_double_click)
    if layout:
        def remember(event=None):
            widths = {c: tree.column(c, "width") for c in tree["columns"]}
            layout[0].set_setting(layout[1], json.dumps(widths))
            tree.saved_layout = True
        tree.bind("<ButtonRelease-1>",
                  lambda e: remember() if tree.identify_region(e.x, e.y) in ("separator", "heading") else None,
                  add="+")
        tree.bind("<<ColumnsResized>>", remember, add="+")
    ys = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    xs = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
    tree.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
    tree.grid(row=0, column=0, sticky="nsew")
    ys.grid(row=0, column=1, sticky="ns")
    xs.grid(row=1, column=0, sticky="ew")
    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)
    return frame, tree


class AutocompleteMixin:
    """Suggests matching values in a little drop-down list while you type.

    suggest is a list of values, or a function(text) returning one. Pick with the mouse, or with
    Up/Down then Enter or Tab; Esc closes the list. In an entry, Down shows every suggestion.
    """

    IGNORE_KEYS = {"Up", "Down", "Return", "KP_Enter", "Escape", "Tab", "ISO_Left_Tab", "Left", "Right",
                   "Home", "End", "Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R",
                   "Meta_L", "Meta_R", "Super_L", "Super_R", "Caps_Lock"}

    def setup_autocomplete(self, suggest, max_items=8, on_pick=None):
        self.suggest, self.max_items, self.on_pick = suggest, max_items, on_pick
        self.popup = self.listbox = None
        self.bind("<KeyRelease>", self._ac_key, add="+")
        self.bind("<Down>", lambda e: self._ac_move(1))
        self.bind("<Up>", lambda e: self._ac_move(-1))
        self.bind("<Return>", self._ac_return)
        self.bind("<KP_Enter>", self._ac_return)
        self.bind("<Escape>", self._ac_escape)
        self.bind("<Tab>", self._ac_tab)
        self.bind("<FocusOut>", lambda e: self.after(200, self._ac_close_unless_focused), add="+")
        self.bind("<Destroy>", lambda e: self._ac_close() if e.widget is self else None, add="+")

    # ---- matching
    def matches(self, text, show_all=False):
        items = self.suggest(text) if callable(self.suggest) else self.suggest
        t = text.strip().lower()
        if not t:
            return list(items)[: self.max_items * 3] if show_all else []
        starts, words, contains = [], [], []
        for item in items:
            low = str(item).lower()
            if low == t:
                continue
            if low.startswith(t):
                starts.append(item)
            elif any(w.startswith(t) for w in re.split(r"[\s\-/(),.]+", low)):
                words.append(item)
            elif t in low:
                contains.append(item)
        return (starts + words + contains)[: self.max_items * 3]

    # ---- keys
    def _ac_key(self, event):
        if event.keysym in self.IGNORE_KEYS:
            return
        self._ac_show(self.matches(self.get()))

    def _ac_move(self, step):
        if not self.popup:
            if isinstance(self, ttk.Combobox):
                return None  # let the combobox open its own list
            self._ac_show(self.matches(self.get(), show_all=True))
            return "break"
        size = self.listbox.size()
        cur = self.listbox.curselection()
        i = (cur[0] + step) if cur else (0 if step > 0 else size - 1)
        i = max(0, min(size - 1, i))
        self.listbox.selection_clear(0, "end")
        self.listbox.selection_set(i)
        self.listbox.see(i)
        return "break"

    def _ac_selected(self):
        if self.popup and self.listbox.curselection():
            return self.listbox.get(self.listbox.curselection()[0])
        return None

    def _ac_return(self, event):
        value = self._ac_selected()
        if value is not None:
            self.pick(value)
            return "break"  # don't also press the dialog's Save button
        self._ac_close()
        return None

    def _ac_tab(self, event):
        value = self._ac_selected()
        if value is not None:
            self.pick(value)
        self._ac_close()
        return None

    def _ac_escape(self, event):
        if self.popup:
            self._ac_close()
            return "break"  # close the list, not the dialog
        return None

    def pick(self, value):
        self.delete(0, "end")
        self.insert(0, value)
        self.icursor("end")
        self._ac_close()
        self.focus_set()
        if self.on_pick:
            self.on_pick(value)

    # ---- the list
    def _ac_show(self, items):
        if not items or not self.winfo_viewable():
            return self._ac_close()
        if self.popup is None:
            self.popup = tk.Toplevel(self)
            self.popup.wm_overrideredirect(True)
            try:
                self.popup.wm_attributes("-topmost", True)
                if IS_MAC:  # a tooltip-style window that doesn't steal focus from the entry
                    self.popup.tk.call("::tk::unsupported::MacWindowStyle", "style", self.popup._w,
                                       "help", "noActivates")
            except tk.TclError:
                pass
            self.listbox = tk.Listbox(self.popup, activestyle="none", exportselection=False, relief="flat",
                                      borderwidth=0, highlightthickness=1, font=_tree_font("Treeview", "TkDefaultFont"))
            self.listbox.pack(fill="both", expand=True)
            self.listbox.bind("<ButtonRelease-1>", lambda e: self.pick(self.listbox.get(self.listbox.nearest(e.y))))
            self.listbox.bind("<Motion>", self._ac_hover)
        self.listbox.config(background=C("text_bg"), foreground=C("text_fg"), selectbackground=C("select_bg"),
                            selectforeground=C("select_fg"), highlightbackground=C("border"),
                            highlightcolor=C("border"))
        self.listbox.delete(0, "end")
        for item in items:
            self.listbox.insert("end", item)
        self.listbox.config(height=min(len(items), self.max_items))
        self.popup.update_idletasks()
        width = max(self.winfo_width(), min(420, self.listbox.winfo_reqwidth()))
        self.popup.geometry(f"{width}x{self.listbox.winfo_reqheight()}"
                            f"+{self.winfo_rootx()}+{self.winfo_rooty() + self.winfo_height()}")
        self.popup.deiconify()
        self.popup.lift()

    def _ac_hover(self, event):
        i = self.listbox.nearest(event.y)
        self.listbox.selection_clear(0, "end")
        self.listbox.selection_set(i)

    def _ac_close_unless_focused(self):
        try:
            if self.focus_get() not in (self, self.listbox):
                self._ac_close()
        except (KeyError, tk.TclError):  # focus is in a popup menu / another app
            self._ac_close()

    def _ac_close(self):
        if self.popup is not None:
            try:
                self.popup.destroy()
            except tk.TclError:
                pass
        self.popup = self.listbox = None


class AutocompleteEntry(AutocompleteMixin, ttk.Entry):
    def __init__(self, master, suggest=(), max_items=8, on_pick=None, **kw):
        super().__init__(master, **kw)
        self.setup_autocomplete(suggest, max_items, on_pick)


class AutocompleteCombobox(AutocompleteMixin, ttk.Combobox):
    """A drop-down you can also type into, with suggestions while typing."""

    def __init__(self, master, suggest=None, max_items=8, on_pick=None, **kw):
        super().__init__(master, **kw)
        self.setup_autocomplete(suggest if suggest is not None else lambda t: self.cget("values"),
                                max_items, on_pick)


def part_summary(row, fields):
    """'AM5 · 8 cores · 4.2 GHz' - the part's custom field values for the tables."""
    extra = part_extra(row)
    cat = row["category"]
    return "  ·  ".join(t for f in fields if (not f["categories"] or cat in f["categories"])
                        and (t := format_field(f, extra.get(f["key"]))))


def part_values(row, columns, fields=()):
    r = dict(row)
    out = []
    for key, *_ in columns:
        if key == "price":
            v = money(r.get("price"))
        elif key == "line_total":
            v = money(r["price"] * r["quantity"]) if r.get("price") is not None else ""
        elif key == "summary":
            v = part_summary(r, fields)
        else:
            v = r.get(key)
        out.append("" if v is None else v)
    return out


def build_summary(rows, kind="Desktop"):
    """(units, total cost, missing core categories) for a list of parts in a build of this type."""
    units = sum(r["quantity"] for r in rows)
    total = sum((r["price"] or 0) * r["quantity"] for r in rows)
    have = {r["category"] for r in rows}
    return units, total, [c for c in BUILD_CORE_PARTS[build_kind(kind)] if c not in have]


def bind_delete_key(window, func):
    """Delete removes the selected rows; on a Mac also ⌘+Delete (the Mac "delete" key is BackSpace),
    like moving files to the Trash in Finder. Not while typing in a text box, where those keys edit text."""
    def handler(event):
        if isinstance(event.widget, (tk.Entry, ttk.Entry, tk.Text, tk.Spinbox)):
            return None
        func()
        return "break"
    keys = ["<Delete>"] + (["<Command-BackSpace>", "<Command-Delete>"] if IS_MAC else [])
    for key in keys:
        window.bind(key, handler)


def bind_shortcut(widget, key, func):
    widget.bind(f"<Control-{key}>", lambda e: func())
    if IS_MAC:
        widget.bind(f"<Command-{key}>", lambda e: func())


class Dialog(tk.Toplevel):
    """Base modal dialog: subclasses fill self.body and set self.result."""

    def __init__(self, parent, title):
        super().__init__(parent)
        self.title(title)
        self.transient(parent)
        self.result = None
        self.body = ttk.Frame(self, padding=12)
        self.body.pack(fill="both", expand=True)
        self.bind("<Escape>", lambda e: self.destroy())
        style_titlebar(self)

    def run(self, focus=None):
        (focus or self).focus_set()
        self.grab_set()
        self.wait_window()
        return self.result


# --------------------------------------------------------------------------- dialogs

class PartDialog(Dialog):
    """Add / edit form for a single part."""

    def __init__(self, parent, app, title, initial=None):
        super().__init__(parent, title)
        self.app = app
        self.db = db = app.db
        self.vars = {}
        body = self.body
        body.columnconfigure(1, weight=1)
        body.columnconfigure(3, weight=1)
        initial = dict(initial) if initial else {}
        self.extra = {k: _num_text(v) for k, v in part_extra(initial).items()}  # raw text per field key
        self.extra_widgets = {}

        def field(label, key, row, col, widget="entry", values=None, suggest=None):
            ttk.Label(body, text=label).grid(row=row, column=col, sticky="w", padx=(0, 6), pady=3)
            var = tk.StringVar()
            if widget == "combo":
                w = ttk.Combobox(body, textvariable=var, values=values, state="readonly")
            elif widget == "combo-free":
                w = AutocompleteCombobox(body, textvariable=var, values=values)
            elif widget == "spin":
                w = ttk.Spinbox(body, textvariable=var, from_=0, to=100000, width=8)
            elif suggest is not None:
                w = AutocompleteEntry(body, suggest, textvariable=var)
            else:
                w = ttk.Entry(body, textvariable=var)
            w.grid(row=row, column=col + 1, sticky="ew", pady=3, padx=(0, 12))
            self.vars[key] = var
            return w

        self.cat_box = field("Category *", "category", 0, 0, "combo", CATEGORIES)
        field("Brand", "manufacturer", 0, 2, "combo-free", db.known_values("manufacturer"))
        name_entry = field("Name *", "name", 1, 0,
                           suggest=lambda t: db.known_values("name", self.vars["category"].get()))
        field("Model / Part #", "model", 1, 2, suggest=lambda t: db.known_values("model"))
        field("Serial # (one per unit)", "serial", 2, 0)
        field("Quantity", "quantity", 2, 2, "spin")
        field("Condition", "condition", 3, 0, "combo", CONDITIONS)
        field("Status", "status", 3, 2, "combo", STATUSES)
        field("Build", "build_name", 4, 0, "combo", ["(none)", *[b["name"] for b in db.builds()]])
        field("Location", "location", 4, 2, "combo-free", db.known_values("location"))
        field("Price paid (each)", "price", 5, 0)
        field("Purchased (YYYY-MM-DD)", "purchase_date", 5, 2)
        field("Warranty until", "warranty_until", 6, 0)

        # Custom fields for the chosen category (Parts → Custom Fields… to change them).
        self.extra_frame = ttk.LabelFrame(body, padding=(10, 4, 10, 8))
        self.extra_frame.grid(row=7, column=0, columnspan=4, sticky="ew", pady=(8, 4))
        for c in (1, 3):
            self.extra_frame.columnconfigure(c, weight=1)

        ttk.Label(body, text="Other specs").grid(row=8, column=0, sticky="nw", pady=3)
        self.specs = make_text(body, height=4, width=60, wrap="word")
        self.specs.grid(row=8, column=1, columnspan=3, sticky="nsew", pady=3)
        ttk.Label(body, text="Notes").grid(row=9, column=0, sticky="nw", pady=3)
        self.notes = make_text(body, height=3, width=60, wrap="word")
        self.notes.grid(row=9, column=1, columnspan=3, sticky="nsew", pady=3)
        body.rowconfigure(8, weight=1)
        body.rowconfigure(9, weight=1)

        buttons = ttk.Frame(body)
        buttons.grid(row=10, column=0, columnspan=4, sticky="ew", pady=(10, 0))
        ttk.Button(buttons, text="Edit Fields…", command=self.edit_fields).pack(side="left")
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="Save", command=self.on_save).pack(side="right", padx=6)

        defaults = {"category": "CPU", "quantity": "1", "condition": "New", "status": "In Stock",
                    "build_name": "(none)"}
        for key, var in self.vars.items():
            val = initial.get(key)
            if val in (None, ""):
                val = defaults.get(key, "")
            if key == "price" and val not in (None, ""):
                val = f"{float(val):.2f}"
            var.set(str(val))
        self.specs.insert("1.0", initial.get("specs") or SPEC_TEMPLATES.get(self.vars["category"].get(), ""))
        self.notes.insert("1.0", initial.get("notes") or "")
        self.cat_box.bind("<<ComboboxSelected>>", self.on_category)
        self.build_extra()
        bind_shortcut(self, "Return", self.on_save)
        self.run(name_entry)

    # ---- custom fields
    def read_extra(self):
        """Remember what's typed in the field boxes (before rebuilding them)."""
        for key, (kind, widgets) in self.extra_widgets.items():
            if kind == "size":
                num = widgets[0].get().strip()
                self.extra[key] = f"{num} {widgets[1].get()}" if num else ""
            else:
                self.extra[key] = widgets[0].get().strip()

    def build_extra(self):
        for w in self.extra_frame.winfo_children():
            w.destroy()
        self.extra_widgets = {}
        cat = self.vars["category"].get()
        defs = self.db.fields_for(cat)
        self.extra_frame.config(text=f"{cat} details")
        if not defs:
            ttk.Label(self.extra_frame, text=f"No fields for {cat} yet. Use “Edit Fields…” to add some.",
                      foreground=C("muted")).grid(row=0, column=0, columnspan=4, sticky="w")
        for i, f in enumerate(defs):
            row, col = divmod(i, 2)
            col *= 2
            ttk.Label(self.extra_frame, text=f["label"]).grid(row=row, column=col, sticky="w", padx=(0, 6), pady=3)
            cell = ttk.Frame(self.extra_frame)
            cell.grid(row=row, column=col + 1, sticky="ew", pady=3, padx=(0, 12))
            cell.columnconfigure(0, weight=1)
            value = self.extra.get(f["key"], "")
            used = lambda t, k=f["key"]: self.db.field_values(k)
            if f["type"] == "choice":
                options = list(f["options"])
                options += [v for v in self.db.field_values(f["key"]) if v not in options]
                w = AutocompleteCombobox(cell, values=options)
                w.insert(0, value)
                widgets = (w,)
            elif f["type"] == "size":
                size = parse_size(value)
                num, unit = size.split() if size else (value, "GB")
                w = ttk.Entry(cell, width=8)
                w.insert(0, num)
                unit_box = ttk.Combobox(cell, values=SIZE_UNITS, state="readonly", width=5)
                unit_box.set(unit)
                unit_box.grid(row=0, column=1, padx=(4, 0))
                widgets = (w, unit_box)
            elif f["type"] == "number":
                w = AutocompleteEntry(cell, used)
                w.insert(0, value)
                if f.get("unit"):
                    ttk.Label(cell, text=f["unit"], foreground=C("muted")).grid(row=0, column=1, padx=(6, 0))
                widgets = (w,)
            else:
                w = AutocompleteEntry(cell, used)
                w.insert(0, value)
                widgets = (w,)
            w.grid(row=0, column=0, sticky="ew")
            self.extra_widgets[f["key"]] = (f["type"], widgets)

    def edit_fields(self):
        self.read_extra()
        FieldManager(self, self.app, self.vars["category"].get())
        self.build_extra()

    def on_category(self, _event=None):
        self.read_extra()
        self.build_extra()
        # Swap in the spec template if the specs box is empty or still an untouched template.
        current = self.specs.get("1.0", "end").strip()
        if not current or current in (t.strip() for t in SPEC_TEMPLATES.values()):
            self.specs.delete("1.0", "end")
            self.specs.insert("1.0", SPEC_TEMPLATES.get(self.vars["category"].get(), ""))

    def on_save(self):
        data = {k: v.get().strip() for k, v in self.vars.items()}
        data["specs"] = self.specs.get("1.0", "end").strip()
        data["notes"] = self.notes.get("1.0", "end").strip()

        if not data["name"]:
            return messagebox.showerror("Missing name", "Please enter a name.", parent=self)
        if not data["quantity"].isdigit():
            return messagebox.showerror("Bad quantity", "Quantity must be a whole number.", parent=self)
        data["quantity"] = int(data["quantity"])
        serials = split_serials(data["serial"])
        if serials and len(serials) != data["quantity"]:
            return messagebox.showerror(
                "Serial numbers", f"Quantity is {data['quantity']} but {len(serials)} serial number(s) given.\n"
                "Enter one serial per unit, separated by commas, or leave it blank.", parent=self)
        data["serial"] = ", ".join(serials)
        price = _to_float(data["price"])
        if data["price"] and price is None:
            return messagebox.showerror("Bad price", "Price must be a number.", parent=self)
        data["price"] = price
        for key in ("purchase_date", "warranty_until"):
            if not _valid_date(data[key]):
                return messagebox.showerror("Bad date", "Dates must look like 2026-12-07.", parent=self)

        self.read_extra()
        all_defs = {f["key"]: f for f in self.db.fields()}
        here = {f["key"] for f in self.db.fields_for(data["category"])}
        extra = {}
        for key, raw in self.extra.items():
            if key in all_defs and key not in here:
                continue  # a field of the old category, after changing the category
            if key not in all_defs:
                extra[key] = raw  # field was removed: keep the value in case it comes back
                continue
            value, err = normalize_field(all_defs[key], raw)
            if err:
                return messagebox.showerror("Check the details", err, parent=self)
            if value != "":
                extra[key] = value
        data["extra"] = extra
        build = self.app.db.build_by_name(data.pop("build_name"))
        data["build_id"] = build["id"] if build else None

        self.result = data
        self.destroy()


class SearchFieldsDialog(Dialog):
    """Pick which fields the search box looks in. result = set of keys, empty set = everything."""

    def __init__(self, parent, db):
        super().__init__(parent, "Search In")
        body = self.body
        current = db.search_in()
        self.vars = {}

        def box(frame, key, label, row, col):
            v = tk.BooleanVar(value=current is None or key in current)
            ttk.Checkbutton(frame, text=label, variable=v).grid(row=row, column=col, sticky="w", padx=(0, 16), pady=1)
            self.vars[key] = v

        ttk.Label(body, text="Search looks for your words in the ticked fields.",
                  foreground=C("muted")).pack(anchor="w", pady=(0, 8))
        main = ttk.LabelFrame(body, text="Part details", padding=8)
        main.pack(fill="x")
        for i, (key, label) in enumerate(SEARCH_COLUMNS):
            box(main, key, label, i // 3, i % 3)
        custom = ttk.LabelFrame(body, text="Custom fields", padding=8)
        custom.pack(fill="x", pady=(8, 0))
        labels = {}
        for f in db.fields():
            labels.setdefault(f["label"], []).append(f)
        for i, f in enumerate(db.fields()):
            label = f["label"]
            if len(labels[label]) > 1:  # e.g. several "Form factor" fields: say which is which
                label += f" ({', '.join(f['categories'][:2]) or 'all'})"
            box(custom, f"field:{f['key']}", label, i // 3, i % 3)
        if not db.fields():
            ttk.Label(custom, text="(none yet)", foreground=C("muted")).grid(row=0, column=0, sticky="w")

        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(12, 0))
        ttk.Button(buttons, text="All", command=lambda: self.set_all(True)).pack(side="left")
        ttk.Button(buttons, text="Just Names", command=self.just_names).pack(side="left", padx=4)
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="OK", command=self.on_ok,
                   style="Accent.TButton" if getattr(parent, "sv_ttk", None) else "TButton").pack(side="right", padx=6)
        self.bind("<Return>", lambda e: self.on_ok())
        self.run()

    def set_all(self, value):
        for v in self.vars.values():
            v.set(value)

    def just_names(self):
        self.set_all(False)
        for key in ("name", "manufacturer", "model"):
            self.vars[key].set(True)

    def on_ok(self):
        chosen = {k for k, v in self.vars.items() if v.get()}
        if not chosen:
            return messagebox.showerror("Search In", "Tick at least one field.", parent=self)
        self.result = set() if len(chosen) == len(self.vars) else chosen
        self.destroy()


class FieldManager(Dialog):
    """Parts → Custom Fields…: add, change, remove and reorder the extra fields parts can have."""

    COLUMNS = [("label", "Field", 140, "w"), ("type", "Type", 110, "w"), ("detail", "Unit / Choices", 220, "w"),
               ("categories", "Categories", 220, "w")]

    def __init__(self, parent, app, category=None):
        super().__init__(parent, "Custom Fields")
        self.app, self.db = app, app.db
        self.geometry("780x440")
        body = self.body
        ttk.Label(body, text="Extra details you can fill in for each kind of part. They show in the part's "
                             "form, the details panel and the Key Specs column, and sync to your other computers.",
                  foreground=C("muted"), wraplength=740, justify="left").pack(anchor="w", pady=(0, 8))
        top = ttk.Frame(body)
        top.pack(fill="x", pady=(0, 6))
        ttk.Label(top, text="Show fields for:").pack(side="left")
        self.filter = tk.StringVar(value=category or "All categories")
        box = ttk.Combobox(top, textvariable=self.filter, values=["All categories", *CATEGORIES],
                           state="readonly", width=16)
        box.pack(side="left", padx=6)
        box.bind("<<ComboboxSelected>>", lambda e: self.reload())
        frame, self.tree = make_tree(body, self.COLUMNS)
        frame.pack(fill="both", expand=True)
        self.tree.configure(selectmode="browse")
        self.tree.bind("<Double-1>", lambda e: self.edit())
        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(buttons, text="+ Add Field…", command=self.add,
                   style="Accent.TButton" if app.sv_ttk else "TButton").pack(side="left")
        ttk.Button(buttons, text="Edit…", command=self.edit).pack(side="left", padx=4)
        ttk.Button(buttons, text="Remove", command=self.remove).pack(side="left")
        ttk.Button(buttons, text="▲", width=3, command=lambda: self.move(-1)).pack(side="left", padx=(12, 2))
        ttk.Button(buttons, text="▼", width=3, command=lambda: self.move(1)).pack(side="left")
        ttk.Button(buttons, text="Close", command=self.destroy).pack(side="right")
        self.reload()
        self.run(self.tree)

    def visible(self):
        cat = self.filter.get()
        return [f for f in self.db.fields()
                if cat == "All categories" or not f["categories"] or cat in f["categories"]]

    def reload(self, select=None):
        self.tree.delete(*self.tree.get_children())
        for f in self.visible():
            detail = (f.get("unit") or "") if f["type"] == "number" else \
                ", ".join(f["options"]) if f["type"] == "choice" else "MB / GB / TB" if f["type"] == "size" else ""
            cats = ", ".join(f["categories"]) or "All categories"
            self.tree.insert("", "end", iid=f["key"], values=(f["label"], FIELD_TYPES[f["type"]], detail, cats))
        fit_all_columns(self.tree)
        if select and self.tree.exists(select):
            self.tree.selection_set(select)
            self.tree.see(select)

    def selected(self):
        sel = self.tree.selection()
        return next((f for f in self.db.fields() if sel and f["key"] == sel[0]), None)

    def save(self, defs, select=None):
        self.db.set_fields(defs)
        self.app.data_changed()
        self.reload(select)

    def add(self):
        cat = self.filter.get()
        f = FieldEditor(self, None, [] if cat == "All categories" else [cat]).result
        if f:
            taken = {x["key"] for x in self.db.fields()}
            base = re.sub(r"[^a-z0-9]+", "_", f["label"].lower()).strip("_") or "field"
            key, n = base, 2
            while key in taken:
                key, n = f"{base}_{n}", n + 1
            f["key"] = key
            self.save([*self.db.fields(), f], key)

    def edit(self):
        f = self.selected()
        if f is None:
            return
        new = FieldEditor(self, f).result
        if new:
            self.save([{**new, "key": f["key"]} if x["key"] == f["key"] else x for x in self.db.fields()], f["key"])

    def remove(self):
        f = self.selected()
        if f and messagebox.askyesno(
                "Remove field", f"Remove the field “{f['label']}”?\n\nValues you've already entered are kept "
                                "(hidden). Adding a field with the same name brings them back.", parent=self):
            self.save([x for x in self.db.fields() if x["key"] != f["key"]])

    def move(self, step):
        f = self.selected()
        if f is None:
            return
        defs = self.db.fields()
        visible = [x["key"] for x in self.visible()]
        i = visible.index(f["key"])
        if not 0 <= i + step < len(visible):
            return
        other = visible[i + step]
        a, b = (next(n for n, x in enumerate(defs) if x["key"] == k) for k in (f["key"], other))
        defs = list(defs)
        defs[a], defs[b] = defs[b], defs[a]
        self.save(defs, f["key"])


class FieldEditor(Dialog):
    """Add or change one custom field."""

    def __init__(self, parent, field=None, categories=None):
        super().__init__(parent, "Edit Field" if field else "Add Field")
        field = field or {"label": "", "type": "text", "unit": "", "options": [], "categories": categories or []}
        body = self.body
        body.columnconfigure(1, weight=1)
        ttk.Label(body, text="Name *").grid(row=0, column=0, sticky="w", pady=3, padx=(0, 8))
        self.label = tk.StringVar(value=field["label"])
        name = ttk.Entry(body, textvariable=self.label, width=30)
        name.grid(row=0, column=1, sticky="ew", pady=3)
        ttk.Label(body, text="Type").grid(row=1, column=0, sticky="w", pady=3)
        self.kind = tk.StringVar(value=FIELD_TYPES[field["type"]])
        kind = ttk.Combobox(body, textvariable=self.kind, values=list(FIELD_TYPES.values()), state="readonly")
        kind.grid(row=1, column=1, sticky="ew", pady=3)
        kind.bind("<<ComboboxSelected>>", lambda e: self.update_state())
        ttk.Label(body, text="Unit").grid(row=2, column=0, sticky="w", pady=3)
        self.unit = tk.StringVar(value=field.get("unit") or "")
        self.unit_entry = ttk.Entry(body, textvariable=self.unit, width=12)
        self.unit_entry.grid(row=2, column=1, sticky="w", pady=3)
        ttk.Label(body, text="Choices").grid(row=3, column=0, sticky="nw", pady=3)
        self.options = make_text(body, height=5, width=30, wrap="none")
        self.options.insert("1.0", "\n".join(field["options"]))
        self.options.grid(row=3, column=1, sticky="nsew", pady=3)
        self.hint = ttk.Label(body, foreground=C("muted"), wraplength=360, justify="left")
        self.hint.grid(row=4, column=1, sticky="w")

        cats = ttk.LabelFrame(body, text="Show this field for", padding=8)
        cats.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        self.all_cats = tk.BooleanVar(value=not field["categories"])
        ttk.Checkbutton(cats, text="Every category", variable=self.all_cats,
                        command=self.update_state).grid(row=0, column=0, columnspan=3, sticky="w")
        self.cat_vars, self.cat_checks = {}, []
        for i, c in enumerate(CATEGORIES):
            v = tk.BooleanVar(value=c in field["categories"])
            cb = ttk.Checkbutton(cats, text=c, variable=v)
            cb.grid(row=1 + i // 3, column=i % 3, sticky="w", padx=(0, 14))
            self.cat_vars[c] = v
            self.cat_checks.append(cb)

        buttons = ttk.Frame(body)
        buttons.grid(row=6, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="Save", command=self.on_save).pack(side="right", padx=6)
        self.update_state()
        self.run(name)

    def type_key(self):
        return next(k for k, v in FIELD_TYPES.items() if v == self.kind.get())

    def update_state(self):
        kind = self.type_key()
        self.unit_entry.config(state="normal" if kind == "number" else "disabled")
        self.options.config(state="normal" if kind == "choice" else "disabled",
                            background=C("text_bg") if kind == "choice" else
                            ttk.Style().lookup("Treeview", "background") or C("text_bg"))
        self.hint.config(text={
            "text": "Any text. Suggests values you've used before as you type.",
            "number": "A number, e.g. 8 cores or 4.2 GHz. The unit is shown after it.",
            "choice": "One choice per line. You can still type something that isn't listed.",
            "size": "A number with MB, GB or TB, e.g. 2 TB.",
        }[kind])
        for cb in self.cat_checks:
            cb.config(state="disabled" if self.all_cats.get() else "normal")

    def on_save(self):
        label = self.label.get().strip()
        if not label:
            return messagebox.showerror("Missing name", "Give the field a name.", parent=self)
        cats = [] if self.all_cats.get() else [c for c, v in self.cat_vars.items() if v.get()]
        if not self.all_cats.get() and not cats:
            return messagebox.showerror("No category", "Pick at least one category.", parent=self)
        kind = self.type_key()
        options = [o.strip() for o in self.options.get("1.0", "end").splitlines() if o.strip()]
        if kind == "choice" and not options:
            return messagebox.showerror("No choices", "Enter at least one choice (one per line).", parent=self)
        self.result = {"label": label, "type": kind, "unit": self.unit.get().strip() if kind == "number" else "",
                       "options": options if kind == "choice" else [], "categories": cats}
        self.destroy()


class BuildInfoDialog(Dialog):
    """Name / description / notes for a build."""

    def __init__(self, parent, title, initial=None):
        super().__init__(parent, title)
        initial = initial or {}
        body = self.body
        body.columnconfigure(1, weight=1)
        ttk.Label(body, text="Build name *").grid(row=0, column=0, sticky="w", pady=3)
        self.name = tk.StringVar(value=initial.get("name", ""))
        name_entry = ttk.Entry(body, textvariable=self.name, width=50)
        name_entry.grid(row=0, column=1, sticky="ew", pady=3)
        ttk.Label(body, text="Type").grid(row=1, column=0, sticky="w", pady=3, padx=(0, 8))
        type_row = ttk.Frame(body)
        type_row.grid(row=1, column=1, sticky="ew", pady=3)
        self.kind = tk.StringVar(value=build_kind(initial.get("kind")))
        ttk.Combobox(type_row, textvariable=self.kind, values=BUILD_TYPES, state="readonly",
                     width=22).pack(side="left")
        self.core_lbl = ttk.Label(type_row, foreground=C("muted"))
        self.core_lbl.pack(side="left", padx=(10, 0))
        self.kind.trace_add("write", lambda *a: self.show_core())
        self.show_core()
        ttk.Label(body, text="Short description").grid(row=2, column=0, sticky="w", pady=3, padx=(0, 8))
        self.desc = tk.StringVar(value=initial.get("description", ""))
        ttk.Entry(body, textvariable=self.desc).grid(row=2, column=1, sticky="ew", pady=3)
        ttk.Label(body, text="Notes").grid(row=3, column=0, sticky="nw", pady=3)
        self.notes = make_text(body, height=6, width=50, wrap="word")
        self.notes.grid(row=3, column=1, sticky="nsew", pady=3)
        self.notes.insert("1.0", initial.get("notes", ""))
        body.rowconfigure(3, weight=1)
        ttk.Label(body, text="e.g. \"Main gaming rig\", \"Living-room HTPC\", \"Kid's first PC\"",
                  foreground=C("muted")).grid(row=4, column=1, sticky="w")
        buttons = ttk.Frame(body)
        buttons.grid(row=5, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="Save", command=self.on_save).pack(side="right", padx=6)
        self.bind("<Return>", lambda e: self.on_save() if e.widget is not self.notes else None)
        self.run(name_entry)

    def on_save(self):
        name = self.name.get().strip()
        if not name:
            return messagebox.showerror("Missing name", "Please give the build a name.", parent=self)
        self.result = {"name": name, "description": self.desc.get().strip(), "kind": self.kind.get(),
                       "notes": self.notes.get("1.0", "end").strip()}
        self.destroy()

    def show_core(self):
        core = BUILD_CORE_PARTS[build_kind(self.kind.get())]
        self.core_lbl.config(text="Core parts: " + ", ".join(core) if core else "No core-parts check")


class SyncSettingsDialog(Dialog):
    """Server address + token for syncing builds between computers."""

    def __init__(self, app):
        super().__init__(app, "Sync Settings")
        self.app = app
        db = app.db
        body = self.body
        body.columnconfigure(1, weight=1)
        ttk.Label(body, text="Keep your builds in step on every computer by pointing each copy of the app\n"
                             "at the same sync server (runs in Docker, e.g. on Unraid or a NAS).",
                  justify="left").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        ttk.Label(body, text="Server address").grid(row=1, column=0, sticky="w", pady=3, padx=(0, 8))
        self.url = tk.StringVar(value=db.setting("sync_url"))
        url_entry = ttk.Entry(body, textvariable=self.url, width=44)
        url_entry.grid(row=1, column=1, sticky="ew", pady=3)
        ttk.Label(body, text="e.g. http://192.168.1.20:8765 or http://myserver:8765",
                  foreground=C("muted")).grid(row=2, column=1, sticky="w")
        ttk.Label(body, text="Sync token").grid(row=3, column=0, sticky="w", pady=3)
        self.token = tk.StringVar(value=db.setting("sync_token"))
        self.token_entry = ttk.Entry(body, textvariable=self.token, show="•")
        self.token_entry.grid(row=3, column=1, sticky="ew", pady=3)
        self.show = tk.BooleanVar()
        ttk.Checkbutton(body, text="Show token", variable=self.show,
                        command=lambda: self.token_entry.config(show="" if self.show.get() else "•")
                        ).grid(row=4, column=1, sticky="w")
        self.enabled = tk.BooleanVar(value=db.setting("sync_enabled", "0") == "1")
        ttk.Checkbutton(body, text="Sync automatically (at start-up, after changes and every minute)",
                        variable=self.enabled).grid(row=5, column=0, columnspan=2, sticky="w", pady=(10, 0))
        self.msg = ttk.Label(body, text="Only builds and the parts in them sync. Spare parts stay on "
                                        "each computer.", foreground=C("muted"), wraplength=440, justify="left")
        self.msg.grid(row=6, column=0, columnspan=2, sticky="w", pady=(8, 0))
        buttons = ttk.Frame(body)
        buttons.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        ttk.Button(buttons, text="Test Connection", command=self.test).pack(side="left")
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="Save", command=self.on_save).pack(side="right", padx=6)
        self.bind("<Return>", lambda e: self.on_save())
        self.run(url_entry)

    def test(self):
        self.msg.config(text="Connecting…", foreground=C("muted"))
        self.update_idletasks()
        client = SyncClient(self.app.db.path, self.url.get(), self.token.get(), timeout=6)
        try:
            n = client.check()
        except SyncError as e:
            return self.msg.config(text=f"✗ {e}", foreground=C("error"))
        moved = ""
        if client.moved_to:
            self.url.set(client.moved_to)
            moved = f" The server has moved to {client.moved_to}, so the address was updated. Click Save to keep it."
        self.msg.config(text=f"✓ Connected. The server has {n} build(s).{moved}", foreground=C("ok"))

    def on_save(self):
        url = self.url.get().strip()
        if self.enabled.get() and not url:
            return messagebox.showerror("Sync", "Enter the server address first.", parent=self)
        self.result = {"sync_url": url, "sync_token": self.token.get().strip(),
                       "sync_enabled": "1" if self.enabled.get() else "0"}
        self.destroy()


class UpdateDialog(Dialog):
    """Shows a new release and installs it."""

    def __init__(self, app, info):
        super().__init__(app, "Update Available")
        self.app, self.info = app, info
        body = self.body
        ttk.Label(body, text=f"Version {info['version']} is available", font=("Segoe UI", 14, "bold")
                  ).pack(anchor="w")
        ttk.Label(body, text=f"You have version {APP_VERSION}.", foreground=C("muted")).pack(anchor="w")
        if info["notes"].strip():
            ttk.Label(body, text="What's new").pack(anchor="w", pady=(10, 2))
            notes = make_text(body, height=10, width=64, wrap="word", font=("Segoe UI", 10))
            notes.insert("1.0", info["notes"].strip())
            notes.config(state="disabled")
            notes.pack(fill="both", expand=True)
        self.msg = ttk.Label(body, text="Your inventory and settings are kept. The app restarts when it's done.",
                             foreground=C("muted"), wraplength=460, justify="left")
        self.msg.pack(anchor="w", pady=(10, 0))
        self.bar = ttk.Progressbar(body, maximum=100)
        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(buttons, text="Skip This Version", command=self.skip).pack(side="left")
        ttk.Button(buttons, text="Later", command=self.destroy).pack(side="right")
        auto = can_self_update() and info["url"]
        self.go = ttk.Button(buttons, text="Update Now" if auto else "Open Download Page",
                             command=self.update_now if auto else self.open_page,
                             style="Accent.TButton" if app.sv_ttk else "TButton")
        self.go.pack(side="right", padx=6)
        self.events = queue.Queue()
        self.run(self.go)

    def skip(self):
        self.app.db.set_setting("update_skip", self.info["version"])
        self.destroy()

    def open_page(self):
        import webbrowser
        webbrowser.open(self.info["page"])
        self.destroy()

    def update_now(self):
        self.go.config(state="disabled")
        self.bar.pack(fill="x", pady=(8, 0), before=self.msg)
        self.msg.config(text="Downloading…", foreground=C("muted"))

        def work():
            try:
                path = download_update(self.info, lambda d, t: self.events.put(("progress", d, t)))
                self.events.put(("done", path, None))
            except UpdateError as e:
                self.events.put(("error", str(e), None))
        threading.Thread(target=work, daemon=True).start()
        self.after(100, self.poll)

    def poll(self):
        try:
            while True:
                kind, a, b = self.events.get_nowait()
                if kind == "progress":
                    self.bar.config(value=100 * a / b if b else 0)
                    self.msg.config(text=f"Downloading… {a / 1e6:.1f} MB" + (f" of {b / 1e6:.1f} MB" if b else ""))
                elif kind == "error":
                    self.msg.config(text=f"✗ {a}", foreground=C("error"))
                    self.go.config(state="normal")
                    return
                else:
                    self.msg.config(text="Installing… the app will reopen in a moment.")
                    self.update_idletasks()
                    try:
                        install_update(a)
                    except Exception as e:  # anything goes wrong: stay open, show why
                        self.msg.config(text=f"✗ {e}", foreground=C("error"))
                        self.go.config(state="normal")
                        return
                    self.app.quit_for_update()
                    return
        except queue.Empty:
            pass
        self.after(100, self.poll)


class PartPicker(Dialog):
    """Pick parts that aren't in any build yet. Returns a list of part ids."""

    def __init__(self, parent, db, build_name):
        super().__init__(parent, f"Add parts to “{build_name}”")
        self.db = db
        self.geometry("820x460")
        top = ttk.Frame(self.body)
        top.pack(fill="x", pady=(0, 8))
        ttk.Label(top, text="Search:").pack(side="left")
        self.search = tk.StringVar()
        self.search.trace_add("write", lambda *_: self.reload())
        entry = ttk.Entry(top, textvariable=self.search, width=30)
        entry.pack(side="left", padx=6)
        ttk.Label(top, text="Showing parts that aren't in a build. Ctrl/Shift-click to pick several.",
                  foreground=C("muted")).pack(side="left", padx=8)
        frame, self.tree = make_tree(self.body, BUILD_COLUMNS[:6])
        frame.pack(fill="both", expand=True)
        self.tree.bind("<Double-1>", lambda e: self.on_ok())
        buttons = ttk.Frame(self.body)
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="Add Selected", command=self.on_ok).pack(side="right", padx=6)
        self.reload()
        fit_all_columns(self.tree)
        self.run(entry)

    def reload(self):
        self.tree.delete(*self.tree.get_children())
        rows = [r for r in self.db.search(self.search.get().strip(), build=F_NONE) if r["status"] != "Sold"]
        for r in sorted(rows, key=cat_order):
            self.tree.insert("", "end", iid=str(r["id"]), values=part_values(r, BUILD_COLUMNS[:6], self.db.fields()))

    def on_ok(self):
        self.result = [int(i) for i in self.tree.selection()]
        self.destroy()


class ScanReviewDialog(Dialog):
    """Go through every part a scan found: untick or fix each spec, then Add or Skip the part.

    result = (build_id or None, [new part ids]) after Finish."""

    MARKS = {None: "•  To review", "add": "✓  Add", "skip": "✗  Skip"}

    def __init__(self, app, scan, listing=False):
        """listing=True: one part pasted from a store listing (no new build, no scan file)."""
        comp = scan.get("computer") or {}
        self.listing = listing
        self.host = comp.get("hostname") or ("Pasted listing" if listing else "This PC")
        super().__init__(app, "Review Listing" if listing else f"Review Scan – {self.host}")
        self.app, self.db, self.scan = app, app.db, scan
        self.geometry("1120x700")
        self.minsize(900, 540)
        all_fields = self.db.fields()
        self.items = []
        for p in scan["parts"]:
            if not isinstance(p, dict):
                continue
            dupes = [(f"Serial {s}", r) for s, r in
                     self.db.find_serials(split_serials(str(p.get("serial") or ""))).items()]
            dupes += [(f"Model {r['model']}", r) for r in self.db.find_models(p.get("model"))]
            self.items.append({"category": p.get("category") if p.get("category") in CATEGORIES else "Other",
                               "rows": scan_rows(p, all_fields), "decision": None, "dupes": dupes,
                               "source": str(p.get("source") or "")})
        self.current = None
        self.row_vars = []  # (row, use_var, value_var) for the part on show
        body = self.body

        maker, model = comp.get("maker") or "", comp.get("model") or ""
        machine = model if maker and model.lower().startswith(maker.lower()) else " ".join(x for x in (maker, model) if x)
        when = str(scan.get("scanned_at") or "")[:16].replace("T", " ")
        if listing:
            ttk.Label(body, text="Part from a listing", font=("Segoe UI", 14, "bold")).pack(anchor="w")
            intro = ("Check what was read from the listing. Ticked details are saved; specs the app couldn't match "
                     "to a field start unticked, so tick the ones you want kept. Then choose Add or Skip and Finish.")
        else:
            ttk.Label(body, text=f"Scan of {self.host}", font=("Segoe UI", 14, "bold")).pack(anchor="w")
            ttk.Label(body, text="  •  ".join(x for x in (machine, comp.get("os"), when and f"scanned {when}") if x),
                      foreground=C("muted")).pack(anchor="w")
            intro = ("Check each part on the left. Untick any detail that's wrong or that you don't want saved, fix "
                     "what needs fixing, then choose Add or Skip. Nothing is saved until you click Finish.")
        ttk.Label(body, wraplength=1050, justify="left", text=intro).pack(anchor="w", pady=(6, 0))
        for w in scan.get("warnings") or []:
            ttk.Label(body, text=f"⚠ {w}", foreground=C("warn")).pack(anchor="w")

        # bottom first, so it keeps its space when the window is small
        bottom = ttk.Frame(body)
        bottom.pack(side="bottom", fill="x", pady=(8, 0))
        opts = ttk.Frame(bottom)
        opts.pack(fill="x")
        self.use_build = tk.BooleanVar(value=not listing)
        comp = scan.get("computer") or {}
        self.build_name = tk.StringVar(value="" if listing else
                                       self.db.unique_build_name(comp.get("build_name") or self.host))
        self.build_kind = tk.StringVar(value=build_kind(comp.get("type")))
        self.existing_build = tk.StringVar(value="(none)")
        if listing:
            ttk.Label(opts, text="Build:").pack(side="left")
            ttk.Combobox(opts, textvariable=self.existing_build, state="readonly", width=22,
                         values=["(none)", *[b["name"] for b in self.db.builds()]]).pack(side="left", padx=(4, 16))
        else:
            def toggle():
                state = "normal" if self.use_build.get() else "disabled"
                build_entry.config(state=state)
                kind_box.config(state="readonly" if self.use_build.get() else "disabled")
            ttk.Checkbutton(opts, text="Put the added parts in a new build:", variable=self.use_build,
                            command=toggle).pack(side="left")
            build_entry = ttk.Entry(opts, textvariable=self.build_name, width=18)
            build_entry.pack(side="left", padx=(4, 4))
            kind_box = ttk.Combobox(opts, textvariable=self.build_kind, values=BUILD_TYPES, state="readonly", width=19)
            kind_box.pack(side="left", padx=(0, 12))
        ttk.Label(opts, text="Condition:").pack(side="left")
        self.condition = tk.StringVar(value="New" if listing else "Used")
        ttk.Combobox(opts, textvariable=self.condition, values=CONDITIONS, state="readonly",
                     width=10).pack(side="left", padx=(4, 12))
        ttk.Label(opts, text="Location:").pack(side="left")
        self.location = tk.StringVar()
        AutocompleteCombobox(opts, textvariable=self.location, values=self.db.known_values("location"),
                             width=16).pack(side="left", padx=4)
        buttons = ttk.Frame(bottom)
        buttons.pack(fill="x", pady=(10, 0))
        if not listing:
            ttk.Button(buttons, text="Save Scan File…", command=self.save_file).pack(side="left")
        self.progress = ttk.Label(buttons, foreground=C("muted"))
        self.progress.pack(side="left", padx=12)
        ttk.Button(buttons, text="Cancel", command=self.cancel).pack(side="right")
        self.finish_btn = ttk.Button(buttons, text="Finish", command=self.finish)
        self.finish_btn.pack(side="right", padx=6)

        pane = ttk.PanedWindow(body, orient="horizontal")
        pane.pack(fill="both", expand=True, pady=(8, 0))
        frame, self.tree = make_tree(pane, [("state", "Review", 135, "w"), ("category", "Category", 95, "w"),
                                            ("name", "Part", 260, "w")])
        self.tree.configure(selectmode="browse", style=self.list_style())
        self.tree.tag_configure("add", foreground=C("ok"))
        self.tree.tag_configure("skip", foreground=C("faded"))
        right = ttk.Frame(pane, padding=(0 if listing else 14, 0, 0, 0))
        if not listing:  # a listing is one part: no list needed
            pane.add(frame, weight=2)
        pane.add(right, weight=3)
        # The details scroll (a part can have more specs than fit); Add / Skip stay put underneath.
        self.actions = ttk.Frame(right)
        self.actions.pack(side="bottom", fill="x", pady=(10, 0))
        self.canvas = tk.Canvas(right, highlightthickness=0, borderwidth=0,
                                background=ttk.Style().lookup("TFrame", "background") or C("text_bg"))
        scroll = ttk.Scrollbar(right, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.panel = ttk.Frame(self.canvas, padding=(0, 0, 10, 0))
        inner = self.canvas.create_window(0, 0, window=self.panel, anchor="nw")
        self.panel.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(inner, width=e.width))
        self.bind("<MouseWheel>", self.on_wheel)
        self.bind("<Button-4>", self.on_wheel)
        self.bind("<Button-5>", self.on_wheel)
        for i, _ in enumerate(self.items):
            self.tree.insert("", "end", iid=str(i))
            self.update_row(i)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.on_select())
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self.bind("<Escape>", lambda e: self.cancel())
        self.update_progress()
        if listing and self.items:
            self.current = 0
            self.show()
        elif self.items:
            self.tree.selection_set("0")
        self.run(self.tree)

    def on_wheel(self, event):
        """Scroll the details when the pointer is over them."""
        if not str(event.widget).startswith(str(self.canvas)):
            return None
        if self.canvas.yview() == (0.0, 1.0):
            return "break"  # everything fits
        if event.num in (4, 5):
            step = -1 if event.num == 4 else 1
        else:
            step = -1 if event.delta > 0 else 1
            if IS_MAC:
                step = -event.delta if abs(event.delta) < 10 else step
        self.canvas.yview_scroll(step * (1 if IS_MAC else 3), "units")
        return "break"

    # ---- the list
    def list_style(self):
        """A Treeview style whose selected rows keep their own text colour.

        Themes colour selected text through the style, which beats the row's tag colour, so a selected
        "✓ Add" row would turn plain white like an unreviewed one."""
        style = ttk.Style(self)
        keep = [m for m in style.map("Treeview", "foreground")
                if not any("selected" in str(state) for state in m[:-1])]
        style.map("ScanReview.Treeview", foreground=keep or [("disabled", C("faded"))])
        return "ScanReview.Treeview"

    def item_name(self, item):
        values = {r["key"]: r["value"] for r in item["rows"]}
        return " ".join(x for x in (values.get("manufacturer", ""), values.get("name", "")) if x) or "(no name)"

    def update_row(self, i):
        item = self.items[i]
        mark = self.MARKS[item["decision"]]
        if item["dupes"] and item["decision"] is None:
            mark = "•  Already have?"
        self.tree.item(str(i), values=(mark, item["category"], self.item_name(item)),
                       tags=(item["decision"],) if item["decision"] else ())

    def update_progress(self):
        done = sum(1 for it in self.items if it["decision"])
        adding = sum(1 for it in self.items if it["decision"] == "add")
        left = len(self.items) - done
        self.progress.config(text=f"{done} of {len(self.items)} reviewed  •  {adding} to add"
                             + (f"  •  {left} still to review" if left else ""))
        if left:
            text = "Finish"
        elif adding:
            text = f"Finish – Add {adding} Part{'s' if adding != 1 else ''}"
        else:
            text = "Finish (nothing to add)"
        self.finish_btn.config(text=text)

    def on_select(self):
        sel = self.tree.selection()
        if not sel:
            return
        self.store()
        self.current = int(sel[0])
        self.show()

    # ---- the part on show
    def store(self):
        """Copy what's in the boxes back into the current item."""
        if self.current is None:
            return
        item = self.items[self.current]
        for row, use, value in self.row_vars:
            row["use"] = use.get()
            row["value"] = value.get()
        item["category"] = self.cat_var.get()
        self.update_row(self.current)

    def show(self):
        for w in [*self.panel.winfo_children(), *self.actions.winfo_children()]:
            w.destroy()
        self.canvas.yview_moveto(0)
        self.row_vars = []
        item = self.items[self.current]
        panel = self.panel
        panel.columnconfigure(2, weight=1)

        top = ttk.Frame(panel)
        top.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 6))
        ttk.Label(top, text="Category").pack(side="left")
        self.cat_var = tk.StringVar(value=item["category"])
        cat = ttk.Combobox(top, textvariable=self.cat_var, values=CATEGORIES, state="readonly", width=14)
        cat.pack(side="left", padx=6)
        cat.bind("<<ComboboxSelected>>", lambda e: (self.store(), self.show()))
        if item["source"]:
            ttk.Label(top, text=f"read from {item['source']}", foreground=C("muted")).pack(side="right")
        r = 1
        if item["dupes"]:
            lines = [f"{what} is already in your inventory: #{p['id']} {p['manufacturer'] or ''} {p['name']}"
                     + (f" (in build “{p['build_name']}”)" if p["build_name"] else "")
                     for what, p in item["dupes"]]
            advice = ("Add it anyway if you bought another one." if all(w.startswith("Model") for w, _ in item["dupes"])
                      else "You probably want to skip this one.")
            ttk.Label(panel, text="⚠ " + "\n⚠ ".join(lines) + "\n" + advice,
                      foreground=C("warn"), justify="left", wraplength=560).grid(row=r, column=0, columnspan=3,
                                                                                sticky="w", pady=(0, 6))
            r += 1

        cat_fields = self.db.fields_for(item["category"])
        all_fields = {f["key"]: f for f in self.db.fields()}
        basic = [x for x in item["rows"] if not x["key"].startswith(("extra:", "other:"))]
        fields = [x for x in item["rows"] if scan_row_is_field(x, cat_fields)]
        other = [x for x in item["rows"] if x not in basic and x not in fields]

        def heading(text):
            nonlocal r
            ttk.Label(panel, text=text, font=("Segoe UI", 10, "bold")).grid(row=r, column=0, columnspan=3,
                                                                            sticky="w", pady=(10, 2))
            r += 1

        def add_row(row):
            nonlocal r
            use = tk.BooleanVar(value=row["use"] or row["key"] in SCAN_REQUIRED)
            value = tk.StringVar(value=row["value"])
            fdef = all_fields.get(row["key"][6:]) if row["key"].startswith("extra:") else None
            cell = ttk.Frame(panel)
            cell.columnconfigure(0, weight=1)
            if fdef and fdef["type"] == "choice":
                options = list(fdef["options"]) + [v for v in self.db.field_values(fdef["key"]) if v not in fdef["options"]]
                box = AutocompleteCombobox(cell, textvariable=value, values=options)
            else:
                box = ttk.Entry(cell, textvariable=value)
            box.grid(row=0, column=0, sticky="ew")
            if fdef and fdef["type"] == "number" and fdef.get("unit"):
                ttk.Label(cell, text=fdef["unit"], foreground=C("muted")).grid(row=0, column=1, padx=(6, 0))

            def toggle():
                box.config(state="normal" if use.get() else "disabled")
            check = ttk.Checkbutton(panel, variable=use, command=toggle)
            if row["key"] in SCAN_REQUIRED:
                check.state(["disabled"])
            check.grid(row=r, column=0, sticky="w")
            ttk.Label(panel, text=row["label"]).grid(row=r, column=1, sticky="w", padx=(0, 10), pady=2)
            cell.grid(row=r, column=2, sticky="ew", pady=2)
            toggle()
            self.row_vars.append((row, use, value))
            r += 1

        heading("Part")
        for row in basic:
            add_row(row)
        if fields:
            heading(f"{item['category']} details")
            for row in fields:
                add_row(row)
        if other:
            heading("Other specs (saved as text)")
            for row in other:
                add_row(row)

        buttons = self.actions
        try:
            ttk.Style().layout("Accent.TButton")
            accent = "Accent.TButton"
        except tk.TclError:
            accent = "TButton"
        ttk.Button(buttons, text="Add This Part  ▶", style=accent, command=lambda: self.decide("add")).pack(side="right")
        ttk.Button(buttons, text="Skip", command=lambda: self.decide("skip")).pack(side="right", padx=6)
        state = {"add": "Marked to add.", "skip": "Marked to skip."}.get(item["decision"], "")
        if state:
            ttk.Label(buttons, text=state + " You can still change it.", foreground=C("muted")).pack(side="left")

    def part_data(self, item):
        return reviewed_part(item["category"], item["rows"], self.db.fields(), self.db.fields_for(item["category"]))

    def decide(self, decision):
        self.store()
        item = self.items[self.current]
        if decision == "add":
            _, err = self.part_data(item)
            if err:
                return messagebox.showerror("Check the details", err, parent=self)
        item["decision"] = decision
        self.update_row(self.current)
        self.update_progress()
        order = list(range(self.current + 1, len(self.items))) + list(range(self.current))
        nxt = next((i for i in order if self.items[i]["decision"] is None), None)
        if nxt is not None:
            self.tree.selection_set(str(nxt))
            self.tree.see(str(nxt))
        else:
            self.show()

    # ---- buttons
    def save_file(self):
        safe = re.sub(r'[\\/:*?"<>|]+', "_", self.host).strip() or "scan"
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".pcscan",
                                            initialfile=f"{safe} {date.today()}.pcscan",
                                            filetypes=[("PC scan file", "*.pcscan"), ("All files", "*.*")])
        if path:
            try:
                pc_scan.write_scan_file(self.scan, path)
            except OSError as e:
                return messagebox.showerror("Couldn't save", str(e), parent=self)
            messagebox.showinfo("Saved", f"Saved the scan (as it was found, before your changes) to\n{path}\n\n"
                                "Open it with File → Open Scan File… on any computer.", parent=self)

    def cancel(self):
        self.store()
        if any(it["decision"] for it in self.items) and not messagebox.askyesno(
                "Close without saving?", "Close the review? Nothing from this "
                + ("listing" if self.listing else "scan") + " will be added.", parent=self):
            return
        self.destroy()

    def finish(self):
        self.store()
        left = [i for i, it in enumerate(self.items) if it["decision"] is None]
        if left:
            self.tree.selection_set(str(left[0]))
            self.tree.see(str(left[0]))
            return messagebox.showinfo("Keep going", f"{len(left)} part(s) still need Add or Skip. "
                                       "Every scanned part has to be reviewed first.", parent=self)
        parts = []
        for i, item in enumerate(self.items):
            if item["decision"] != "add":
                continue
            data, err = self.part_data(item)
            if err:
                self.tree.selection_set(str(i))
                return messagebox.showerror("Check the details", err, parent=self)
            parts.append(data)
        if not parts:
            return self.destroy()
        if self.listing:
            existing = self.db.build_by_name(self.existing_build.get())
            self.result = self.db.add_scanned(parts, "", self.condition.get(), self.location.get().strip(), "",
                                              build_id=existing["id"] if existing else None)
            return self.destroy()
        build = self.build_name.get().strip() if self.use_build.get() else ""
        when = str(self.scan.get("scanned_at") or "")[:10]
        note = f"Added from a scan of {self.host}" + (f" on {when}" if when else "") + "."
        self.result = self.db.add_scanned(parts, build, self.condition.get(), self.location.get().strip(), note,
                                          kind=self.build_kind.get())
        self.destroy()


class PasteListingDialog(Dialog):
    """Paste text copied from a store listing. result = (part dict, url)."""

    def __init__(self, app):
        super().__init__(app, "Add from Listing")
        self.geometry("760x560")
        body = self.body
        mod = "⌘" if IS_MAC else "Ctrl+"
        ttk.Label(body, text="Paste a store listing", font=("Segoe UI", 14, "bold")).pack(anchor="w")
        ttk.Label(body, justify="left", wraplength=720, text=(
            f"On the listing page (Amazon, Newegg, eBay…) press {mod}A then {mod}C to copy the whole page, and paste "
            f"it below with {mod}V. Copying just the title and the spec table works too, and so does the "
            "“Copy Specs” bookmark (Help → Copy Specs Bookmark…). You'll check everything before it's saved."
        )).pack(anchor="w", pady=(4, 8))
        url_row = ttk.Frame(body)
        url_row.pack(fill="x", pady=(0, 6))
        ttk.Label(url_row, text="Listing address (optional):").pack(side="left")
        self.url = tk.StringVar()
        ttk.Entry(url_row, textvariable=self.url).pack(side="left", fill="x", expand=True, padx=(6, 0))
        buttons = ttk.Frame(body)
        buttons.pack(side="bottom", fill="x", pady=(10, 0))
        ttk.Button(buttons, text="Paste from Clipboard", command=self.paste).pack(side="left")
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="Read Listing", command=self.on_ok).pack(side="right", padx=6)
        self.text = make_text(body, height=16, wrap="word", undo=True)
        self.text.pack(fill="both", expand=True)
        bind_shortcut(self, "Return", self.on_ok)
        self.run(self.text)

    def paste(self):
        try:
            clip = self.clipboard_get()
        except tk.TclError:
            return messagebox.showinfo("Clipboard is empty", "Copy the listing in your browser first.", parent=self)
        self.text.delete("1.0", "end")
        self.text.insert("1.0", clip)
        if not self.url.get().strip():
            m = re.search(r"https?://\S+", clip)
            if m:
                self.url.set(m.group())

    def on_ok(self):
        text = self.text.get("1.0", "end").strip()
        if not text:
            return messagebox.showinfo("Nothing pasted", "Paste the listing text first.", parent=self)
        try:
            part = pc_listing.parse_listing(text, self.url.get().strip())
        except ValueError as e:
            return messagebox.showerror("Couldn't read the listing", str(e), parent=self)
        self.result = (part, self.url.get().strip())
        self.destroy()


class BookmarkletDialog(Dialog):
    """How to set up the "Copy Specs" browser bookmark."""

    def __init__(self, app):
        super().__init__(app, "Copy Specs Bookmark")
        body = self.body
        ttk.Label(body, text="“Copy Specs” bookmark", font=("Segoe UI", 14, "bold")).pack(anchor="w")
        ttk.Label(body, justify="left", wraplength=620, text=(
            "A bookmark that copies just a listing's title and spec tables, cleaner than copying the whole page. "
            "It runs in your own browser on the page you're looking at, so it works on Amazon too.\n\n"
            "1. Click “Copy Bookmark Code” below.\n"
            "2. In your browser, add a new bookmark (right-click the bookmarks bar → Add page…). "
            "Name it “Copy Specs” and paste the code as its URL.\n"
            "3. On a listing, click the bookmark, then here use Parts → Add from Listing… → Paste from Clipboard."
        )).pack(anchor="w", pady=(4, 10))
        code = make_text(body, height=6, width=80, wrap="char")
        code.insert("1.0", pc_listing.COPY_SPECS_BOOKMARKLET)
        code.config(state="disabled")
        code.pack(fill="both", expand=True)
        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(buttons, text="Close", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="Copy Bookmark Code", command=self.copy).pack(side="right", padx=6)
        self.run()

    def copy(self):
        self.clipboard_clear()
        self.clipboard_append(pc_listing.COPY_SPECS_BOOKMARKLET)
        messagebox.showinfo("Copied", "Now paste it as the URL of a new bookmark.", parent=self)


def scan_script(url="", token=""):
    """pcscan.sh, with the sync server's address and token filled in if given."""
    text = resource_path("server/pcscan.sh").read_text(encoding="utf-8")
    if url:
        text = re.sub(r'^SYNC_URL=""', lambda m: f"SYNC_URL={shlex.quote(url)}", text, count=1, flags=re.M)
    if token:
        text = re.sub(r'^SYNC_TOKEN=""', lambda m: f"SYNC_TOKEN={shlex.quote(token)}", text, count=1, flags=re.M)
    return text


class RemoteScanDialog(Dialog):
    """Scan another computer (a Raspberry Pi, an Unraid server, any Linux machine over SSH): run the scan script
    there, and the scan comes back through the sync server. Without a sync server: run the script into a file
    and open the file. result = scan dict."""

    POLL_MS = 3000

    def __init__(self, app):
        super().__init__(app, "Scan Another Computer")
        self.app, self.db = app, app.db
        self.client = None
        self.known = None  # scan ids already on the server when the window opened
        self.work = queue.Queue()
        self.busy = False
        self.opened = None  # the scan being read, to mark it reviewed
        body = self.body
        ttk.Label(body, text="Scan another computer", font=("Segoe UI", 14, "bold")).pack(anchor="w")
        ttk.Label(body, foreground=C("muted"), text="A Raspberry Pi, an Unraid server or any Linux machine, "
                  "at its own terminal or over SSH.").pack(anchor="w")
        url, token = self.db.setting("sync_url"), self.db.setting("sync_token")
        self.token = tk.StringVar(value=token)
        self.show_token = tk.BooleanVar(value=False)
        if url:
            self.client = SyncClient(self.db.path, url, token)
            ttk.Label(body, justify="left", wraplength=680, text=(
                "Paste this into the machine's terminal or an SSH session. It reads the hardware, changes "
                "nothing, and sends the scan to your sync server. Keep this window open: the scan opens here for "
                "review as soon as it arrives."
            )).pack(anchor="w", pady=(8, 6))
            token_row = ttk.Frame(body)
            token_row.pack(fill="x", pady=(0, 6))
            ttk.Label(token_row, text="Your sync token:").pack(side="left")
            self.token_entry = ttk.Entry(token_row, textvariable=self.token, show="•", width=40)
            self.token_entry.pack(side="left", padx=(6, 6))
            ttk.Checkbutton(token_row, text="Show", variable=self.show_token,
                            command=self.update_command).pack(side="left")
            ttk.Label(token_row, foreground=C("muted"),
                      text="(from Sync Settings; paste another here)").pack(side="left", padx=(8, 0))
            row = ttk.Frame(body)
            row.pack(fill="x")
            self.cmd = make_text(row, height=3, width=72, wrap="word")
            self.cmd.pack(side="left", fill="x", expand=True)
            ttk.Button(row, text="Copy", command=self.copy).pack(side="left", padx=(6, 0), anchor="n")
            self.token.trace_add("write", lambda *a: self.update_command())
            self.update_command()
            ttk.Label(body, justify="left", wraplength=680, foreground=C("muted"), text=(
                "Several machines, or no curl on them? “Save Script…” saves pcscan.sh with your server and the "
                "token above filled in. Set the build type and name at its top, copy it over and run  "
                "bash pcscan.sh,  or from this computer:  ssh user@host 'bash -s' < pcscan.sh.  Use sudo on PCs "
                "and servers so RAM sticks and serial numbers can be read."
            )).pack(anchor="w", pady=(6, 0))
            self.status = ttk.Label(body, text="Connecting to the sync server…", foreground=C("muted"))
            self.status.pack(anchor="w", pady=(6, 8))
            ttk.Label(body, text="Scans on the server:").pack(anchor="w")
            frame = ttk.Frame(body)
            frame.pack(fill="both", expand=True, pady=(2, 0))
            self.tree = ttk.Treeview(frame, columns=("host", "when", "done"), show="headings", height=6,
                                     selectmode="browse")
            for col, text, width in (("host", "Computer", 240), ("when", "Received", 180), ("done", "Reviewed", 110)):
                self.tree.heading(col, text=text)
                self.tree.column(col, width=width)
            self.tree.pack(side="left", fill="both", expand=True)
            self.tree.bind("<Double-1>", lambda e: self.open_selected())
        else:
            ttk.Label(body, justify="left", wraplength=680, text=(
                "Set up the sync server (File → Sync Settings…) and scans come back here by themselves. Without it:\n\n"
                "1. Click “Save Script…” and copy pcscan.sh to the machine (with scp, a USB stick or a network "
                "share).\n"
                "2. There, run:   bash pcscan.sh --print > scan.txt\n"
                "3. Bring scan.txt back and click “Open Scan File…”."
            )).pack(anchor="w", pady=(8, 8))
        buttons = ttk.Frame(body)
        buttons.pack(side="bottom", fill="x", pady=(10, 0))
        ttk.Button(buttons, text="Save Script…", command=self.save_script).pack(side="left")
        ttk.Button(buttons, text="Open Scan File…", command=self.open_file).pack(side="left", padx=6)
        ttk.Button(buttons, text="Close", command=self.destroy).pack(side="right")
        if self.client:
            ttk.Button(buttons, text="Review Selected", command=self.open_selected).pack(side="right", padx=6)
            self.refresh()
            self.after(100, self.poll)
        self.run()

    # ---- which scans have been through the review window (kept on this computer)
    def reviewed(self):
        try:
            return set(json.loads(self.db.setting("reviewed_scans", "[]")))
        except ValueError:
            return set()

    def mark_reviewed(self, scan_id, on_server):
        keep = (self.reviewed() & set(on_server)) | {scan_id}  # forget scans the server has dropped
        self.db.set_setting("reviewed_scans", json.dumps(sorted(keep)))

    # ---- talking to the server (on a thread; results come back through self.work)
    def refresh(self):
        if self.busy:
            return
        self.busy = True

        def job():
            try:
                if self.known is None and self.client.server_api() < 3:
                    raise SyncError("Your sync server is too old for scans. Update its container "
                                    "(Unraid: Docker tab → check for updates), then try again.")
                self.work.put(("list", self.client.scans()))
            except SyncError as e:
                self.work.put(("error", str(e)))
        threading.Thread(target=job, daemon=True).start()

    def fetch(self, scan_id):
        self.busy = True
        self.opened = scan_id
        self.status.config(text="Reading the scan…", foreground="")

        def job():
            try:
                self.work.put(("scan", self.client.fetch_scan(scan_id)))
            except (SyncError, ValueError) as e:
                self.work.put(("error", f"Couldn't read that scan: {e}"))
        threading.Thread(target=job, daemon=True).start()

    def poll(self):
        if not self.winfo_exists():
            return
        try:
            while True:
                kind, value = self.work.get_nowait()
                self.busy = False
                if kind == "error":
                    self.status.config(text=value, foreground=C("error"))
                elif kind == "scan":
                    self.mark_reviewed(self.opened, self.known or ())
                    self.result = value
                    return self.destroy()
                else:
                    self.show_scans(value)
        except queue.Empty:
            pass
        self.after(self.POLL_MS if not self.busy else 200, self.tick)

    def tick(self):
        if self.winfo_exists():
            self.refresh()
            self.poll()

    def show_scans(self, scans):
        ids = [s["id"] for s in scans]
        if self.known is not None:
            new = [i for i in ids if i not in self.known]
            if new:
                self.known.update(new)  # once each, even if it can't be read
                return self.fetch(new[0])
        self.known = set(ids)
        done = self.reviewed()
        selected = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        for s in scans:
            when = s.get("received_at", "")
            try:
                when = datetime.fromisoformat(when).astimezone().strftime("%Y-%m-%d %H:%M")
            except ValueError:
                pass
            self.tree.insert("", "end", iid=s["id"], values=(s.get("host") or "(unknown)", when,
                                                             "✓" if s["id"] in done else ""))
        if selected and self.tree.exists(selected[0]):
            self.tree.selection_set(selected[0])
        self.status.config(text="Waiting for a scan… (run the command above on the other computer)",
                           foreground=C("muted"))

    # ---- the command, with the token hidden unless "Show" is ticked
    def command(self):
        return self.client.scan_command(self.token.get().strip())

    def update_command(self):
        token, text = self.token.get().strip(), self.command()
        self.token_entry.config(show="" if self.show_token.get() else "•")
        if token and not self.show_token.get():
            text = text.replace(token, "•" * 8)
        self.cmd.config(state="normal")
        self.cmd.delete("1.0", "end")
        self.cmd.insert("1.0", text)
        self.cmd.config(state="disabled")

    # ---- buttons
    def copy(self):
        self.clipboard_clear()
        self.clipboard_append(self.command())
        if self.token.get().strip():
            self.status.config(text="Copied. Paste it into the other computer's terminal.", foreground="")
        else:
            self.status.config(text="Copied, without a token: it only works if your sync server has none.",
                               foreground=C("warn"))

    def open_selected(self):
        sel = self.tree.selection()
        if not sel:
            return messagebox.showinfo("Review scan", "Select a scan in the list first.", parent=self)
        self.fetch(sel[0])

    def save_script(self):
        path = filedialog.asksaveasfilename(parent=self, initialfile="pcscan.sh", defaultextension=".sh",
                                            filetypes=[("Shell script", "*.sh"), ("All files", "*.*")])
        if not path:
            return
        url, token = (self.client.url, self.token.get().strip()) if self.client else ("", "")
        try:
            with open(path, "w", encoding="utf-8", newline="\n") as f:  # bash chokes on Windows line endings
                f.write(scan_script(url, token))
            if token and hasattr(os, "chmod"):
                os.chmod(path, 0o600)  # it holds the sync token
        except OSError as e:
            return messagebox.showerror("Couldn't save the script", str(e), parent=self)
        extra = ("\n\nYour sync server and token are filled in, so keep the file private." if token else
                 "\n\nYour sync server is filled in." if url else "")
        messagebox.showinfo("Saved", f"Saved to\n{path}{extra}\n\nAt its top you can set the build type "
                            "(desktop, laptop, mini-pc, server, nas, sbc) and name.", parent=self)

    def open_file(self):
        path = filedialog.askopenfilename(parent=self, filetypes=[
            ("Scan files", "*.pcscan *.txt"), ("All files", "*.*")])
        if not path:
            return
        try:
            self.result = pc_scan.read_scan_file(path)
        except (OSError, ValueError, UnicodeDecodeError) as e:
            return messagebox.showerror("Can't open scan", str(e), parent=self)
        self.destroy()


# --------------------------------------------------------------------------- build pages

class BuildListView(ttk.Frame):
    """Shared layout for a build page: header, summary, and a parts table."""

    def __init__(self, parent, db=None):
        super().__init__(parent, padding=12)
        self.title_lbl = ttk.Label(self, font=("Segoe UI", 16, "bold"))
        self.title_lbl.pack(anchor="w")
        self.desc_lbl = ttk.Label(self, wraplength=820, justify="left")
        self.desc_lbl.pack(anchor="w", fill="x")
        self.check_lbl = ttk.Label(self)
        self.check_lbl.pack(anchor="w", pady=(4, 6))
        frame, self.tree = make_tree(self, BUILD_COLUMNS, layout=(db, "columns_build") if db else None)
        frame.pack(fill="both", expand=True)
        self.total_lbl = ttk.Label(self, font=("Segoe UI", 11, "bold"))
        self.total_lbl.pack(anchor="e", pady=(6, 0))

    def show(self, name, description, notes, rows, ids=None, fields=(), kind="Desktop"):
        kind = build_kind(kind)
        self.title_lbl.config(text=name)
        text = kind + (f"  •  {description}" if description else "")
        if notes:
            text += ("\n\n" if text else "") + notes
        self.desc_lbl.config(text=text)
        self.tree.tag_configure("faulty", foreground=C("error"))
        self.tree.delete(*self.tree.get_children())
        for i, r in enumerate(rows):
            tags = ("faulty",) if r["condition"] == "Faulty" or r["status"] == "RMA" else ()
            self.tree.insert("", "end", iid=str(ids[i]) if ids else None,
                             values=part_values(r, BUILD_COLUMNS, fields), tags=tags)
        units, total, missing = build_summary(rows, kind)
        core = BUILD_CORE_PARTS[kind]
        if not rows:
            self.check_lbl.config(text="This build has no parts yet.", foreground=C("muted"))
        elif missing:
            self.check_lbl.config(text="Missing core parts: " + ", ".join(missing), foreground=C("warn"))
        elif core:
            self.check_lbl.config(text="✓ Has all the core parts (" + ", ".join(
                                      c if c in ("CPU", "RAM", "PSU") else c.lower() for c in core) + ")",
                                  foreground=C("ok"))
        else:
            self.check_lbl.config(text="", foreground=C("muted"))
        self.total_lbl.config(text=f"{len(rows)} line(s)  •  {units} item(s)  •  Total spent: {money(total)}")
        if not self.tree.saved_layout:  # until you size the columns yourself, fit them to the parts
            fit_all_columns(self.tree)


class BuildWindow(tk.Toplevel):
    """The page for one build in your inventory."""

    def __init__(self, app, build_id):
        super().__init__(app)
        self.app, self.db, self.build_id = app, app.db, build_id
        self.geometry("920x580")
        style_titlebar(self)

        bar = ttk.Frame(self, padding=(12, 8, 12, 0))
        bar.pack(fill="x")
        ttk.Button(bar, text="+ Add Parts…", command=self.add_parts).pack(side="left")
        ttk.Button(bar, text="Remove from Build", command=self.remove_parts).pack(side="left", padx=4)
        ttk.Button(bar, text="Edit Part…", command=self.edit_part).pack(side="left")
        ttk.Button(bar, text="Delete Build", command=self.delete_build).pack(side="right")
        ttk.Button(bar, text="Save Build File…", command=self.export).pack(side="right", padx=4)
        ttk.Button(bar, text="Edit Build…", command=self.edit_info).pack(side="right")

        self.view = BuildListView(self, app.db)
        self.view.pack(fill="both", expand=True)
        self.view.tree.bind("<Double-1>", lambda e: self.edit_part())
        bind_delete_key(self, self.remove_parts)
        self.protocol("WM_DELETE_WINDOW", self.close)
        bind_shortcut(self, "w", self.close)
        self.reload()

    def reload(self):
        b = self.db.get_build(self.build_id)
        if b is None:
            return self.close()
        self.name = b["name"]
        self.title(f"Build – {b['name']}")
        rows = self.db.build_parts(self.build_id)
        self.view.show(b["name"], b["description"], b["notes"], rows, [r["id"] for r in rows], self.db.fields(),
                       kind=b["kind"])

    def selected(self):
        return [int(i) for i in self.view.tree.selection()]

    def add_parts(self):
        ids = PartPicker(self, self.db, self.name).result
        if ids:
            self.db.assign(ids, self.build_id)
            self.app.data_changed()

    def remove_parts(self):
        ids = self.selected()
        if ids:
            self.db.assign(ids, None)
            self.app.data_changed()

    def edit_part(self):
        sel = self.selected()
        if len(sel) == 1:
            self.app.edit_part(sel[0], parent=self)

    def edit_info(self):
        self.app.edit_build(self.build_id, parent=self)

    def export(self):
        self.app.export_build(self.build_id, parent=self)

    def delete_build(self):
        self.app.delete_build(self.build_id, parent=self)

    def close(self):
        self.app.build_windows.pop(self.build_id, None)
        self.destroy()


BUILDS_COLUMNS = [
    ("name", "Build", 220, "w"),
    ("kind", "Type", 150, "w"),
    ("parts", "Parts", 60, "e"),
    ("total", "Total Spent", 100, "e"),
    ("description", "Description", 280, "w"),
]


class BuildsWindow(tk.Toplevel):
    """Every build in one list, to open, edit or delete without going into each build's page."""

    def __init__(self, app):
        super().__init__(app)
        self.app, self.db = app, app.db
        self.title("Builds")
        self.geometry("860x420")
        style_titlebar(self)
        bar = ttk.Frame(self, padding=(12, 8, 12, 0))
        bar.pack(fill="x")
        ttk.Button(bar, text="+ New Build…", command=self.app.new_build).pack(side="left")
        self.needs_selection = []
        for text, cmd in (("Open", self.open), ("Edit…", self.edit), ("Save Build File…", self.export),
                          ("Delete…", self.delete)):
            b = ttk.Button(bar, text=text, command=cmd)
            b.pack(side="left", padx=(6 if text == "Open" else 4, 0))
            self.needs_selection.append(b)
        ttk.Button(bar, text="Close", command=self.close).pack(side="right")
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        frame, self.tree = make_tree(body, BUILDS_COLUMNS, layout=(self.db, "columns_builds"))
        self.tree.config(selectmode="browse")
        frame.pack(fill="both", expand=True)
        self.hint = ttk.Label(body, foreground=C("muted"))
        self.hint.pack(anchor="w", pady=(6, 0))
        self.tree.bind("<Double-1>", lambda e: self.open() if self.tree.identify_row(e.y) else None)
        self.tree.bind("<Return>", lambda e: self.open())
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.update_buttons())
        for seq in (["<Button-2>", "<Control-Button-1>"] if IS_MAC else ["<Button-3>"]):
            self.tree.bind(seq, self.popup)
        bind_delete_key(self, self.delete)
        self.protocol("WM_DELETE_WINDOW", self.close)
        bind_shortcut(self, "w", self.close)
        self.reload()

    def reload(self):
        selected = self.selected()
        self.tree.delete(*self.tree.get_children())
        builds = self.db.builds()
        for b in builds:
            self.tree.insert("", "end", iid=str(b["id"]), values=(
                b["name"], build_kind(b["kind"]), b["part_count"], money(b["total"]), b["description"]))
        if selected is not None and self.tree.exists(str(selected)):
            self.tree.selection_set(str(selected))
        elif builds:
            self.tree.selection_set(str(builds[0]["id"]))
        self.hint.config(text="Double-click a build to open its page. Deleting a build keeps its parts: they "
                              "stay in your inventory, just not in a build." if builds else
                              "No builds yet. Click “+ New Build…” to make one.")
        if not self.tree.saved_layout:
            fit_all_columns(self.tree)
        self.update_buttons()

    def selected(self):
        sel = self.tree.selection()
        return int(sel[0]) if sel else None

    def update_buttons(self):
        for b in self.needs_selection:
            b.config(state="normal" if self.selected() is not None else "disabled")

    def open(self):
        if self.selected() is not None:
            self.app.open_build(self.selected())

    def edit(self):
        if self.selected() is not None:
            self.app.edit_build(self.selected(), parent=self)

    def export(self):
        if self.selected() is not None:
            self.app.export_build(self.selected(), parent=self)

    def delete(self):
        if self.selected() is not None:
            self.app.delete_build(self.selected(), parent=self)

    def popup(self, event):
        row = self.tree.identify_row(event.y)
        if not row:
            return
        self.tree.selection_set(row)
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="Open Build Page", command=self.open)
        menu.add_command(label="Edit…", command=self.edit)
        menu.add_command(label="Save Build File…", command=self.export)
        menu.add_separator()
        menu.add_command(label="Delete…", command=self.delete)
        menu.tk_popup(event.x_root, event.y_root)

    def close(self):
        self.app.builds_window = None
        self.destroy()


class BuildFileViewer(tk.Toplevel):
    """Read-only view of a .pcbuild file, with the option to add it to the inventory."""

    def __init__(self, app, data, path):
        super().__init__(app)
        self.app, self.data = app, data
        self.title(f"Build file – {Path(path).name}")
        self.geometry("920x560")
        style_titlebar(self)
        bar = ttk.Frame(self, padding=(12, 8, 12, 0))
        bar.pack(fill="x")
        exported = str(data.get("exported", ""))[:10]
        ttk.Label(bar, text=f"Opened from file: {Path(path).name}" + (f"   (saved {exported})" if exported else ""),
                  foreground=C("muted")).pack(side="left")
        ttk.Button(bar, text="Close", command=self.destroy).pack(side="right")
        ttk.Button(bar, text="Import into My Inventory", command=self.import_it).pack(side="right", padx=4)
        view = BuildListView(self)
        view.pack(fill="both", expand=True)
        have = {f["key"] for f in app.db.fields()}
        fields = [*app.db.fields(), *(f for f in clean_fields(data.get("fields")) if f["key"] not in have)]
        view.show(str(data.get("name") or "Untitled build"), str(data.get("description") or ""),
                  str(data.get("notes") or ""), sorted(data["parts"], key=cat_order), fields=fields,
                  kind=str(data.get("type") or ""))

    def import_it(self):
        if not messagebox.askyesno(
                "Import build", f"Add this build and its {len(self.data['parts'])} part(s) to your inventory?",
                parent=self):
            return
        build_id = self.app.db.import_build(self.data)
        self.app.data_changed()
        self.destroy()
        self.app.open_build(build_id)


# --------------------------------------------------------------------------- main window

class App(tk.Tk):
    def __init__(self, db):
        super().__init__(**({"className": LINUX_WM_CLASS} if IS_LINUX else {}))
        self.db = db
        self.title("PC Parts Inventory")
        set_app_icon(self)
        self.geometry("1240x700")
        self.minsize(900, 450)
        self.sort_col, self.sort_desc = None, False
        self.rows = []
        self.build_windows = {}
        self.builds_window = None
        self._suggestions = None
        self.sync_results = queue.Queue()
        self.sync_thread = None
        self.sync_again = False
        self.sync_job = None
        db.on_change = lambda: self.sync_soon(3000)

        try:
            import sv_ttk  # Windows 11 "Sun Valley" look with light and dark modes; pip install sv-ttk
            self.sv_ttk = sv_ttk
        except ImportError:  # still runs as a plain script without it, just older-looking and light only
            self.sv_ttk = None
            style = ttk.Style(self)
            if "vista" in style.theme_names():
                style.theme_use("vista")
            style.configure("Treeview", rowheight=24)
        self.theme_var = tk.StringVar(value=db.setting("theme", "system"))
        self._set_theme_mode()

        self.search_var = tk.StringVar()
        self.cat_var = tk.StringVar(value="All")
        self.status_var = tk.StringVar(value="All")
        self.build_var = tk.StringVar(value=F_ALL)

        self._build_menus()
        self._build_toolbar()
        self._build_table()
        self._build_detail()
        status_bar = ttk.Frame(self, relief="sunken")
        status_bar.pack(fill="x", side="bottom")
        self.sync_label = ttk.Label(status_bar, anchor="e", padding=(10, 4), cursor="hand2")
        self.sync_label.pack(side="right")
        self.sync_label.bind("<Button-1>", lambda e: self.sync_clicked())
        self.status = ttk.Label(status_bar, anchor="w", padding=(10, 4))
        self.status.pack(side="left", fill="x", expand=True)

        bind_shortcut(self, "n", self.add_part)
        bind_shortcut(self, "b", self.new_build)
        bind_shortcut(self, "B", self.manage_builds)  # with Shift
        bind_shortcut(self, "o", self.open_build_file)
        bind_shortcut(self, "f", lambda: self.search_entry.focus_set())
        self._search_job = None
        self.search_var.trace_add("write", lambda *_: self._search_soon())
        self.bind("<F5>", lambda e: self.sync_now())
        self.apply_theme()  # also loads the data
        if not self.tree.saved_layout:
            fit_all_columns(self.tree)
        self.after(200, self._poll_sync)
        self.after(10_000, self._follow_system_theme)
        self.update_results = queue.Queue()
        self.after(4000, self._auto_update_check)
        if self.sync_enabled():
            self.sync_soon(500)
        self.after(60_000, self._sync_timer)

    # ---- menus
    def _build_menus(self):
        mod = "Cmd" if IS_MAC else "Ctrl"
        menubar = tk.Menu(self)

        m = tk.Menu(menubar, tearoff=0)
        m.add_command(label="Open Build File…", accelerator=f"{mod}+O", command=self.open_build_file)
        m.add_command(label="Open Scan File…", command=self.open_scan_file)
        m.add_command(label="Scan Another Computer (Pi, Unraid, SSH)…", command=self.scan_remote)
        m.add_separator()
        m.add_command(label="Import Parts from CSV…", command=self.import_csv)
        m.add_command(label="Export All Parts to CSV…", command=self.export_csv)
        m.add_separator()
        m.add_command(label="Sync Now", accelerator="F5", command=self.sync_now)
        m.add_command(label="Sync Settings…", command=self.sync_settings)
        m.add_separator()
        m.add_command(label="Exit", command=self.destroy)
        menubar.add_cascade(label="File", menu=m)

        m = tk.Menu(menubar, tearoff=0)
        m.add_command(label="Add Part…", accelerator=f"{mod}+N", command=self.add_part)
        m.add_command(label="Scan This PC…", command=self.scan_this_pc)
        m.add_command(label="Add from Listing…", command=self.add_from_listing)
        m.add_command(label="Edit Part…", command=self.edit_part)
        m.add_command(label="Duplicate Part…", command=self.duplicate_part)
        m.add_command(label="Delete Part(s)", accelerator="⌘⌫" if IS_MAC else "Del", command=self.delete_parts)
        m.add_separator()
        m.add_command(label="Remove Selected from Their Build", command=lambda: self.assign_selected(None))
        m.add_separator()
        m.add_command(label="Custom Fields…", command=self.manage_fields)
        menubar.add_cascade(label="Parts", menu=m)

        self.builds_menu = tk.Menu(menubar, tearoff=0, postcommand=self._fill_builds_menu)
        menubar.add_cascade(label="Builds", menu=self.builds_menu)

        self.view_menu = tk.Menu(menubar, tearoff=0, postcommand=self._fill_view_menu)
        menubar.add_cascade(label="View", menu=self.view_menu)

        m = tk.Menu(menubar, tearoff=0)
        m.add_command(label="How to Use…", command=self.show_help)
        m.add_command(label="Copy Specs Bookmark…", command=lambda: BookmarkletDialog(self))
        if IS_LINUX:
            m.add_command(label="Add to Applications Menu", command=self.add_to_menu)
        m.add_separator()
        m.add_command(label="Check for Updates…", command=lambda: self.check_updates(manual=True))
        self.auto_update_var = tk.BooleanVar(value=self.db.setting("update_check", "1") == "1")
        m.add_checkbutton(label="Check for Updates Automatically", variable=self.auto_update_var,
                          command=lambda: self.db.set_setting("update_check",
                                                              "1" if self.auto_update_var.get() else "0"))
        m.add_separator()
        m.add_command(label="About PC Parts Inventory", command=self.show_about)
        menubar.add_cascade(label="Help", menu=m)
        self.config(menu=menubar)
        self._fill_builds_menu()
        self._fill_view_menu()

    def _fill_builds_menu(self):
        mod = "Cmd" if IS_MAC else "Ctrl"
        m = self.builds_menu
        m.delete(0, "end")
        for sub in m.winfo_children():  # the Edit / Delete submenus from last time
            sub.destroy()
        m.add_command(label="New Build…", accelerator=f"{mod}+B", command=self.new_build)
        m.add_command(label="Manage Builds…", accelerator=f"{mod}+Shift+B", command=self.manage_builds)
        m.add_command(label="Open Build File…", accelerator=f"{mod}+O", command=self.open_build_file)
        m.add_separator()
        builds = self.db.builds()
        if not builds:
            m.add_command(label="(no builds yet)", state="disabled")
        for b in builds:
            m.add_command(label=f"{b['name']}   ({b['part_count']} parts, {money(b['total'])})",
                          command=lambda i=b["id"]: self.open_build(i))
        if builds:
            m.add_separator()
            for label, func in (("Edit Build", self.edit_build), ("Delete Build", self.delete_build)):
                sub = tk.Menu(m, tearoff=0)
                for b in builds:
                    sub.add_command(label=b["name"] + "…", command=lambda i=b["id"], f=func: f(i))
                m.add_cascade(label=label, menu=sub)

    def _fill_view_menu(self):
        m = self.view_menu
        m.delete(0, "end")
        for label in (F_ALL, F_NONE, F_ANY):
            m.add_radiobutton(label={F_ALL: "All Parts", F_NONE: "Parts Not in Any Build",
                                     F_ANY: "Parts in a Build"}[label],
                              variable=self.build_var, value=label, command=self.refresh)
        builds = self.db.builds()
        if builds:
            m.add_separator()
            m.add_command(label="Parts in build:", state="disabled")
            for b in builds:
                m.add_radiobutton(label=f"    {b['name']}", variable=self.build_var, value=b["name"],
                                  command=self.refresh)
        m.add_separator()
        m.add_command(label="Clear All Filters", command=self.clear_filters)
        m.add_command(label="Fit Columns to Contents", command=self.fit_columns)
        m.add_separator()
        theme = tk.Menu(m, tearoff=0)
        for label, value in [("Match System", "system"), ("Light", "light"), ("Dark", "dark")]:
            theme.add_radiobutton(label=label, variable=self.theme_var, value=value, command=self.apply_theme,
                                  state="normal" if self.sv_ttk else "disabled")
        m.add_cascade(label="Appearance", menu=theme)

    # ---- appearance
    def _set_theme_mode(self):
        pref = self.theme_var.get()
        dark = system_prefers_dark(self) if pref == "system" else pref == "dark"
        THEME["mode"] = "dark" if dark and self.sv_ttk else "light"
        if self.sv_ttk:
            self.sv_ttk.set_theme(THEME["mode"])

    def apply_theme(self):
        """Switch light/dark (View → Appearance) and recolour everything that's open."""
        self.db.set_setting("theme", self.theme_var.get())
        self._set_theme_mode()
        self.tree.tag_configure("faulty", foreground=C("error"))
        self.tree.tag_configure("gone", foreground=C("faded"))
        self.detail.config(background=ttk.Style().lookup("Treeview", "background") or C("text_bg"),
                           foreground=C("text_fg"), selectbackground=C("select_bg"),
                           selectforeground=C("select_fg"))
        for w in [self, *self.winfo_children()]:
            if isinstance(w, tk.Toplevel) or w is self:
                style_titlebar(w)
        self.data_changed()
        self.update_sync_label()

    def _follow_system_theme(self):
        if self.theme_var.get() == "system" and self.sv_ttk:
            want = "dark" if system_prefers_dark(self) else "light"
            if want != THEME["mode"]:
                self.apply_theme()
        self.after(10_000, self._follow_system_theme)

    def fit_columns(self):
        fit_all_columns(self.tree)
        self.tree.event_generate("<<ColumnsResized>>")

    # ---- layout
    def _build_toolbar(self):
        bar = ttk.Frame(self, padding=(10, 8))
        bar.pack(fill="x")
        # The action buttons go in first so they always get their space; the filters shrink instead.
        actions = ttk.Frame(bar)
        actions.pack(side="right")

        ttk.Label(bar, text="Search:").pack(side="left")
        self.search_entry = AutocompleteEntry(bar, self.search_suggestions, max_items=10,
                                              textvariable=self.search_var, width=16)
        self.search_entry.pack(side="left", padx=(4, 2))
        self.search_in_btn = ttk.Button(bar, text=self.search_in_label(), command=self.choose_search_fields)
        self.search_in_btn.pack(side="left", padx=(0, 8))

        def combo(label, var, values, width):
            ttk.Label(bar, text=label).pack(side="left")
            c = ttk.Combobox(bar, textvariable=var, values=values, state="readonly", width=width)
            c.pack(side="left", padx=(4, 8))
            c.bind("<<ComboboxSelected>>", lambda e: self.refresh())
            return c

        self.build_combo = combo("Build:", self.build_var, [], 12)
        combo("Category:", self.cat_var, ["All", *CATEGORIES], 9)
        combo("Status:", self.status_var, ["All", *STATUSES], 7)

        # Highlight the main actions (Accent style only exists in the Sun Valley theme).
        try:
            ttk.Style().layout("Accent.TButton")
            accent = "Accent.TButton"
        except tk.TclError:
            accent = "TButton"
        for text, cmd, st in [("Delete", self.delete_parts, "TButton"), ("Edit", self.edit_part, "TButton"),
                              ("Scan This PC", self.scan_this_pc, "TButton"),
                              ("+ Add Part", self.add_part, accent), ("+ New Build", self.new_build, accent),
                              ("Builds…", self.manage_builds, "TButton")]:
            ttk.Button(actions, text=text, command=cmd, style=st).pack(side="right", padx=2)

    def _build_table(self):
        self.paned = ttk.PanedWindow(self, orient="horizontal")
        self.paned.pack(fill="both", expand=True, padx=10)
        frame, self.tree = make_tree(self.paned, MAIN_COLUMNS, self.sort_by, (self.db, "columns_main"))
        self.paned.add(frame, weight=4)
        self.tree.bind("<Double-1>", lambda e: self.edit_part())
        self.tree.bind("<Return>", lambda e: self.edit_part())
        bind_delete_key(self, self.delete_parts)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.show_detail())
        for seq in (["<Button-2>", "<Control-Button-1>"] if IS_MAC else ["<Button-3>"]):
            self.tree.bind(seq, self.popup)

    def _build_detail(self):
        frame = ttk.LabelFrame(self.paned, text="Details", padding=8)
        self.detail_build_btn = ttk.Button(frame, text="Open Build Page")
        self.detail_build_btn.pack(side="bottom", fill="x", pady=(6, 0))
        self.detail = tk.Text(frame, width=34, wrap="word", state="disabled", relief="flat",
                              highlightthickness=0, borderwidth=0, font=("Segoe UI", 10))
        self.detail.pack(fill="both", expand=True)
        self.detail.tag_configure("h", font=("Segoe UI", 12, "bold"))
        self.detail.tag_configure("k", font=("Segoe UI", 10, "bold"))
        self.paned.add(frame, weight=1)

    # ---- data <-> view
    def data_changed(self, select_id=None):
        """Call after anything in the database changes: refreshes every open window."""
        self._suggestions = None
        if hasattr(self, "search_in_btn"):
            self.search_in_btn.config(text=self.search_in_label())
        names = [b["name"] for b in self.db.builds()]
        self.build_combo.config(values=[F_ALL, F_NONE, F_ANY, *names])
        if self.build_var.get() not in (F_ALL, F_NONE, F_ANY, *names):
            self.build_var.set(F_ALL)
        self.refresh(select_id)
        for w in list(self.build_windows.values()):
            w.reload()
        if self.builds_window is not None:
            self.builds_window.reload()

    def search_suggestions(self, text):
        """Everything worth searching for: names, brands, models, builds, locations, field values…"""
        if self._suggestions is None:
            db, seen, keys = self.db, {}, self.db.search_in()
            for col in ("name", "manufacturer", "model", "location", "category", "serial"):
                if keys is None or col in keys:
                    for v in db.known_values(col):
                        seen.setdefault(str(v).lower(), str(v))
            if keys is None or "build" in keys:
                for b in db.builds():
                    seen.setdefault(b["name"].lower(), b["name"])
            for (raw,) in db.conn.execute("SELECT extra FROM parts WHERE extra != '{}'"):
                for k, v in part_extra({"extra": raw}).items():
                    if isinstance(v, str) and (keys is None or f"field:{k}" in keys):
                        seen.setdefault(v.lower(), v)
            self._suggestions = sorted(seen.values(), key=str.lower)
        return self._suggestions

    def search_in_label(self):
        keys = self.db.search_in()
        if keys is None:
            return "All fields ▾"
        names = dict(SEARCH_COLUMNS) | {f"field:{f['key']}": f["label"] for f in self.db.fields()}
        chosen = [names[k] for k in keys if k in names]
        text = chosen[0] if len(chosen) == 1 else f"{len(chosen)} fields"
        return f"{text or 'Nothing'} ▾"

    def choose_search_fields(self):
        keys = SearchFieldsDialog(self, self.db).result
        if keys is not None:
            self.db.set_search_in(keys)
            self.search_in_btn.config(text=self.search_in_label())
            self._suggestions = None
            self.refresh()

    def manage_fields(self):
        FieldManager(self, self, None)

    def _search_soon(self):
        """Refresh once typing pauses, not on every key (each refresh redraws the whole table)."""
        if self._search_job:
            self.after_cancel(self._search_job)
        self._search_job = self.after(150, self._search_now)

    def _search_now(self):
        self._search_job = None
        self.refresh()

    def clear_filters(self):
        self.cat_var.set("All")
        self.status_var.set("All")
        self.build_var.set(F_ALL)
        self.search_var.set("")  # triggers refresh

    def refresh(self, select_id=None):
        keep = select_id if select_id is not None else (self.selected_ids() or [None])[0]
        self.rows = self.db.search(self.search_var.get().strip(), self.cat_var.get(),
                                   self.status_var.get(), self.build_var.get())
        fields = self.db.fields()
        if self.sort_col:
            def keyfn(r):
                v = part_summary(r, fields) if self.sort_col == "summary" else r[self.sort_col]
                return (v is None or v == "", v if isinstance(v, (int, float)) else str(v or "").lower())
            self.rows = sorted(self.rows, key=keyfn, reverse=self.sort_desc)

        self.tree.delete(*self.tree.get_children())
        for r in self.rows:
            tags = ()
            if r["condition"] == "Faulty" or r["status"] == "RMA":
                tags = ("faulty",)
            elif r["status"] == "Sold":
                tags = ("gone",)
            values = part_values(r, MAIN_COLUMNS, fields)
            self.tree.insert("", "end", iid=str(r["id"]), values=values, tags=tags)

        if keep is not None and self.tree.exists(str(keep)):
            self.tree.selection_set(str(keep))
            self.tree.see(str(keep))
        self.update_status()
        self.show_detail()

    def update_status(self):
        on_hand = [r for r in self.rows if r["status"] != "Sold"]
        qty = sum(r["quantity"] for r in on_hand)
        value = sum((r["price"] or 0) * r["quantity"] for r in on_hand)
        spare = sum(1 for r in on_hand if r["build_id"] is None)
        total = self.db.conn.execute("SELECT COUNT(*) FROM parts").fetchone()[0]
        self.status.config(
            text=f"Showing {len(self.rows)} of {total} parts   |   {spare} shown are spare (not in a build)"
                 f"   |   Units: {qty}   |   Spent: {money(value)}")

    def show_detail(self):
        self.detail.config(state="normal")
        self.detail.delete("1.0", "end")
        self.detail_build_btn.pack_forget()
        sel = self.selected_ids()
        if len(sel) == 1:
            r = self.db.get(sel[0])
            self.detail.insert("end", f"{r['manufacturer']} {r['name']}".strip() + "\n", "h")
            self.detail.insert("end", "Build: ", "k")
            self.detail.insert("end", (r["build_name"] or "not in a build (spare)") + "\n")
            for label, key in [("Category", "category"), ("Model", "model"), ("Serial", "serial")]:
                if r[key] not in (None, ""):
                    self.detail.insert("end", f"{label}: ", "k")
                    self.detail.insert("end", f"{r[key]}\n")
            extra = part_extra(r)
            for f in self.db.fields_for(r["category"]):
                text = format_field(f, extra.get(f["key"]), with_label=True)
                if text:
                    self.detail.insert("end", f"{f['label']}: ", "k")
                    self.detail.insert("end", f"{text}\n")
            for label, key in [("Quantity", "quantity"), ("Condition", "condition"),
                               ("Status", "status"), ("Location", "location"),
                               ("Purchased", "purchase_date"), ("Warranty until", "warranty_until"),
                               ("Last updated", "updated_at")]:
                if r[key] not in (None, ""):
                    self.detail.insert("end", f"{label}: ", "k")
                    self.detail.insert("end", f"{r[key]}\n")
            if r["price"] is not None:
                self.detail.insert("end", "Price paid: ", "k")
                self.detail.insert("end", f"{money(r['price'])} each  (total {money(r['price'] * r['quantity'])})\n")
            if r["warranty_until"] and _valid_date(r["warranty_until"]):
                left = (date.fromisoformat(r["warranty_until"]) - date.today()).days
                self.detail.insert("end", f"  → {f'{left} days of warranty left' if left >= 0 else 'warranty expired'}\n")
            if r["specs"]:
                self.detail.insert("end", "\nOther specs\n", "k")
                self.detail.insert("end", r["specs"] + "\n")
            if r["notes"]:
                self.detail.insert("end", "\nNotes\n", "k")
                self.detail.insert("end", r["notes"] + "\n")
            if r["build_id"]:
                self.detail_build_btn.config(text=f"Open Build Page: {r['build_name']}",
                                             command=lambda i=r["build_id"]: self.open_build(i))
                self.detail_build_btn.pack(side="bottom", fill="x", pady=(6, 0))
        elif len(sel) > 1:
            self.detail.insert("end", f"{len(sel)} parts selected\n\n", "h")
            self.detail.insert("end", "Right-click to add them all to a build.")
        else:
            self.detail.insert("end", "Select a part to see its details.\n\n"
                                      "Tips:\n• Right-click parts to add them to a build\n"
                                      "• View menu: see spare parts or parts in a build\n"
                                      "• Builds menu: open, edit or delete a build\n"
                                      "• Double-click a row to edit\n• Click a column header to sort")
        self.detail.config(state="disabled")

    def sort_by(self, col):
        self.sort_desc = (not self.sort_desc) if self.sort_col == col else False
        self.sort_col = col
        for key, label, *_ in MAIN_COLUMNS:
            arrow = (" ▼" if self.sort_desc else " ▲") if key == col else ""
            self.tree.heading(key, text=label + arrow)
        self.refresh()

    def selected_ids(self):
        return [int(i) for i in self.tree.selection()]

    def popup(self, event):
        row = self.tree.identify_row(event.y)
        if row and row not in self.tree.selection():
            self.tree.selection_set(row)
        sel = self.selected_ids()
        if not sel:
            return
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="Edit…", command=self.edit_part, state="normal" if len(sel) == 1 else "disabled")
        add = tk.Menu(menu, tearoff=0)
        builds = self.db.builds()
        for b in builds:
            add.add_command(label=b["name"], command=lambda i=b["id"]: self.assign_selected(i))
        if builds:
            add.add_separator()
        add.add_command(label="New Build…", command=self.assign_to_new_build)
        menu.add_cascade(label=f"Add {len(sel)} part(s) to Build", menu=add)
        menu.add_command(label="Remove from Build", command=lambda: self.assign_selected(None))
        if len(sel) == 1:
            r = self.db.get(sel[0])
            if r["build_id"]:
                menu.add_command(label=f"Open Build Page: {r['build_name']}",
                                 command=lambda: self.open_build(r["build_id"]))
        menu.add_separator()
        menu.add_command(label="Duplicate…", command=self.duplicate_part,
                         state="normal" if len(sel) == 1 else "disabled")
        menu.add_command(label="Delete", command=self.delete_parts)
        menu.tk_popup(event.x_root, event.y_root)

    # ---- part actions
    def add_part(self):
        # When viewing one build, new parts go into it by default.
        build = self.build_var.get() if self.build_var.get() not in (F_ALL, F_NONE, F_ANY) else None
        data = PartDialog(self, self, "Add Part", {"build_name": build} if build else None).result
        if data:
            self.data_changed(self.db.save(data))

    def edit_part(self, part_id=None, parent=None):
        if part_id is None:
            sel = self.selected_ids()
            if len(sel) != 1:
                return messagebox.showinfo("Edit", "Select exactly one part to edit.")
            part_id = sel[0]
        data = PartDialog(parent or self, self, "Edit Part", self.db.get(part_id)).result
        if data:
            self.db.save(data, part_id)
            self.data_changed(part_id)

    def duplicate_part(self):
        sel = self.selected_ids()
        if len(sel) != 1:
            return messagebox.showinfo("Duplicate", "Select exactly one part to duplicate.")
        initial = dict(self.db.get(sel[0]))
        initial["serial"] = ""  # serials are unique per unit
        data = PartDialog(self, self, "Duplicate Part", initial).result
        if data:
            self.data_changed(self.db.save(data))

    def delete_parts(self):
        sel = self.selected_ids()
        if sel and messagebox.askyesno("Delete", f"Delete {len(sel)} selected part(s)? This cannot be undone."):
            self.db.delete(sel)
            self.data_changed()

    def assign_selected(self, build_id):
        sel = self.selected_ids()
        if sel:
            self.db.assign(sel, build_id)
            self.data_changed()

    def assign_to_new_build(self):
        sel = self.selected_ids()  # grab before new_build switches the view and clears the selection
        build_id = self.new_build()
        if build_id:
            self.db.assign(sel, build_id)
            self.data_changed()

    # ---- build actions
    def new_build(self):
        info = BuildInfoDialog(self, "New Build").result
        if not info:
            return None
        try:
            build_id = self.db.create_build(info["name"], info["description"], info["notes"], info["kind"])
        except sqlite3.IntegrityError:
            messagebox.showerror("Name taken", f"You already have a build called “{info['name']}”.")
            return None
        self.build_var.set(info["name"])  # show the new build in the main window
        self.data_changed()
        return build_id

    def manage_builds(self):
        if self.builds_window is None:
            self.builds_window = BuildsWindow(self)
        self.builds_window.deiconify()
        self.builds_window.lift()
        self.builds_window.focus_force()

    def edit_build(self, build_id, parent=None):
        """Name, type, description and notes of a build. True if it changed."""
        parent = parent or self
        b = self.db.get_build(build_id)
        if b is None:
            return False
        info = BuildInfoDialog(parent, "Edit Build", dict(b)).result
        if not info:
            return False
        try:
            self.db.update_build(build_id, info["name"], info["description"], info["notes"], info["kind"])
        except sqlite3.IntegrityError:
            messagebox.showerror("Name taken", f"You already have a build called “{info['name']}”.", parent=parent)
            return False
        if self.build_var.get() == b["name"]:
            self.build_var.set(info["name"])  # the main window keeps showing it under its new name
        self.data_changed()
        return True

    def delete_build(self, build_id, parent=None):
        """Deletes a build after asking; its parts stay in the inventory. True if deleted."""
        b = self.db.get_build(build_id)
        if b is None:
            return False
        count = len(self.db.build_parts(build_id))
        parts = (f"Its {count} part(s) stay in your inventory, just marked as not in a build." if count else
                 "It has no parts.")
        if not messagebox.askyesno("Delete build", f"Delete the build “{b['name']}”?\n\n{parts}",
                                   icon="warning", parent=parent or self):
            return False
        self.db.delete_build(build_id)
        self.data_changed()
        return True

    def open_build(self, build_id):
        w = self.build_windows.get(build_id)
        if w is None:
            w = self.build_windows[build_id] = BuildWindow(self, build_id)
        w.deiconify()
        w.lift()
        w.focus_force()

    def export_build(self, build_id, parent=None):
        b = self.db.get_build(build_id)
        safe = re.sub(r'[\\/:*?"<>|]+', "_", b["name"]).strip() or "build"
        path = filedialog.asksaveasfilename(
            parent=parent or self, defaultextension=".pcbuild", initialfile=f"{safe}.pcbuild",
            filetypes=[("PC build file", "*.pcbuild"), ("All files", "*.*")])
        if path:
            self.db.export_build(build_id, path)
            messagebox.showinfo("Saved", f"Saved “{b['name']}” to\n{path}", parent=parent or self)

    # ---- Scan This PC
    def scan_this_pc(self):
        win = tk.Toplevel(self)
        win.title("Scanning")
        win.transient(self)
        win.resizable(False, False)
        style_titlebar(win)
        frame = ttk.Frame(win, padding=24)
        frame.pack()
        text = "Reading this PC's hardware…\nThis can take up to a minute."
        if pc_scan.can_elevate():
            text += ("\n\nTo read each RAM stick and the serial numbers, Linux asks for\n"
                     "your password. Cancel it to scan without them.")
        ttk.Label(frame, text=text, justify="center").pack()
        bar = ttk.Progressbar(frame, mode="indeterminate", length=280)
        bar.pack(pady=(14, 0))
        bar.start(12)
        win.protocol("WM_DELETE_WINDOW", lambda: None)  # wait for the scan
        win.grab_set()
        results = queue.Queue()

        def work():
            try:
                results.put(("ok", pc_scan.scan(elevate=True)))
            except Exception as e:  # a scan problem must never take the app down
                results.put(("error", e))
        threading.Thread(target=work, daemon=True).start()

        def poll():
            try:
                kind, value = results.get_nowait()
            except queue.Empty:
                return self.after(150, poll)
            win.grab_release()
            win.destroy()
            if kind == "error":
                return messagebox.showerror("Scan failed", f"Couldn't read this PC's hardware:\n\n{value}", parent=self)
            self.review_scan(value)
        self.after(150, poll)

    def add_from_listing(self):
        pasted = PasteListingDialog(self).result
        if not pasted:
            return
        part, url = pasted
        result = ScanReviewDialog(self, {"computer": {}, "parts": [part]}, listing=True).result
        if result:
            build_id, ids = result
            self.data_changed(select_id=ids[0] if ids else None)

    def scan_remote(self):
        data = RemoteScanDialog(self).result
        if data:
            self.review_scan(data)

    def open_scan_file(self):
        path = filedialog.askopenfilename(filetypes=[("Scan files", "*.pcscan *.txt"), ("All files", "*.*")])
        if not path:
            return
        try:
            data = pc_scan.read_scan_file(path)
        except (OSError, ValueError, UnicodeDecodeError) as e:
            return messagebox.showerror("Can't open scan", str(e))
        self.review_scan(data)

    def review_scan(self, data):
        if not data.get("parts"):
            return messagebox.showinfo("Scan", "The scan didn't find any parts.", parent=self)
        result = ScanReviewDialog(self, data).result
        if not result:
            return
        build_id, ids = result
        self.data_changed(select_id=ids[0] if ids else None)
        if build_id:
            self.open_build(build_id)
            if self.sync_enabled():
                self.sync_soon(500)
        messagebox.showinfo("Scan added", f"Added {len(ids)} part(s)"
                            + (f" in the build “{self.db.get_build(build_id)['name']}”." if build_id else ".")
                            + ("\n\nThe build will sync to your server." if build_id and self.sync_enabled() else ""))

    def open_build_file(self):
        path = filedialog.askopenfilename(filetypes=[("PC build file", "*.pcbuild"),
                                                     ("JSON", "*.json"), ("All files", "*.*")])
        if not path:
            return
        try:
            data = self.db.read_build_file(path)
        except ValueError as e:
            return messagebox.showerror("Can't open build file", str(e))
        BuildFileViewer(self, data, path)

    # ---- sync
    def sync_enabled(self):
        return self.db.setting("sync_enabled", "0") == "1" and bool(self.db.setting("sync_url"))

    def sync_settings(self):
        result = SyncSettingsDialog(self).result
        if result:
            for k, v in result.items():
                self.db.set_setting(k, v)
            self.update_sync_label()
            if self.sync_enabled():
                self.sync_now()

    def sync_soon(self, delay_ms):
        """Sync in a little while (edits come in bursts, so wait for them to settle)."""
        if not self.sync_enabled():
            return
        if self.sync_job:
            self.after_cancel(self.sync_job)
        self.sync_job = self.after(delay_ms, self.sync_now)

    def _sync_timer(self):
        if self.sync_enabled():
            self.sync_now(quiet=True)
        self.after(60_000, self._sync_timer)

    def sync_now(self, quiet=False):
        self.sync_job = None
        if not self.db.setting("sync_url"):
            if not quiet:
                self.sync_settings()
            return
        if self.sync_thread and self.sync_thread.is_alive():
            self.sync_again = True
            return
        client = SyncClient(self.db.path, self.db.setting("sync_url"), self.db.setting("sync_token"))
        self.sync_label.config(text="⟳ Syncing…", foreground="")

        def work():
            try:
                self.sync_results.put(("ok", client.run()))
            except SyncError as e:
                self.sync_results.put(("error", str(e)))
            except Exception as e:  # never let a sync bug take the app down
                self.sync_results.put(("error", f"Sync failed: {e!r}"))

        self.sync_thread = threading.Thread(target=work, daemon=True)
        self.sync_thread.start()

    def _poll_sync(self):
        try:
            while True:
                kind, value = self.sync_results.get_nowait()
                if kind == "ok":
                    self.db.set_setting("sync_last", datetime.now().strftime("%H:%M"))
                    self.db.set_setting("sync_error", "")
                    if value["received"] or value["deleted"] or value.get("fields") == "received":
                        self.data_changed()
                else:
                    self.db.set_setting("sync_error", value)
                self.update_sync_label()
                if self.sync_again:
                    self.sync_again = False
                    self.sync_soon(500)
        except queue.Empty:
            pass
        self.after(200, self._poll_sync)

    def sync_clicked(self):
        err = self.db.setting("sync_error")
        if err and self.db.setting("sync_url"):
            if messagebox.askretrycancel("Sync problem", f"{err}\n\nYour changes are kept here and will be "
                                         "sent the next time a sync works."):
                self.sync_now()
        else:
            self.sync_now()

    def update_sync_label(self):
        if not self.db.setting("sync_url"):
            text, color = "Sync: not set up", C("faded")
        elif self.db.setting("sync_error"):
            text, color = "⚠ Sync failed – click for details", C("error")
        elif self.db.setting("sync_last"):
            pending = " (changes waiting)" if self.db.has_unsynced() else ""
            text, color = f"✓ Synced {self.db.setting('sync_last')}{pending}", C("ok")
        else:
            text, color = "Sync: click to sync now", C("faded")
        if not self.sync_enabled() and self.db.setting("sync_url"):
            text += "  (auto-sync off)"
        self.sync_label.config(text=text, foreground=color)

    # ---- updates
    def _auto_update_check(self):
        """Once a day, quietly look for a new release (Help → Check for Updates Automatically)."""
        if self.db.setting("update_check", "1") == "1":
            try:
                last = datetime.fromisoformat(self.db.setting("update_last_check", "2000-01-01T00:00:00"))
            except ValueError:
                last = datetime(2000, 1, 1)
            if (datetime.now() - last).total_seconds() > 20 * 3600:
                self.check_updates(manual=False)
        self.after(6 * 3600 * 1000, self._auto_update_check)

    def check_updates(self, manual=True):
        def work():
            try:
                self.update_results.put(("ok", check_for_update(), manual))
            except UpdateError as e:
                self.update_results.put(("error", str(e), manual))
        threading.Thread(target=work, daemon=True).start()
        if manual:
            self.config(cursor="watch")
        self.after(200, self._poll_update)

    def _poll_update(self):
        try:
            kind, value, manual = self.update_results.get_nowait()
        except queue.Empty:
            return self.after(200, self._poll_update)
        self.config(cursor="")
        if kind == "error":
            if manual:
                messagebox.showerror("Check for Updates", value)
            return
        self.db.set_setting("update_last_check", datetime.now().isoformat(timespec="seconds"))
        if value is None:
            if manual:
                messagebox.showinfo("Check for Updates", f"You have the newest version ({APP_VERSION}).")
        elif manual or value["version"] != self.db.setting("update_skip"):
            UpdateDialog(self, value)

    def add_to_menu(self):
        try:
            path = install_linux_menu_entry()
        except OSError as e:
            return messagebox.showerror("Add to Applications Menu", f"Couldn't add it:\n{e}", parent=self)
        moved = "" if getattr(sys, "frozen", False) else "\n\nIt runs this copy of pc_inventory.py, so don't move it."
        messagebox.showinfo("Add to Applications Menu",
                            "PC Parts Inventory is now in your applications menu (it may take a moment to show up)."
                            f"{moved}\n\nMenu entry: {path}", parent=self)

    def quit_for_update(self):
        self.destroy()

    def show_about(self):
        messagebox.showinfo("About", f"PC Parts Inventory {APP_VERSION}\n\n"
                                     f"github.com/{UPDATE_REPO}\n\nData file:\n{self.db.path}")

    # ---- CSV
    def export_csv(self):
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                                            initialfile=f"pc_inventory_{date.today()}.csv")
        if path:
            n = self.db.export_csv(path)
            messagebox.showinfo("Export", f"Exported {n} parts to\n{path}")

    def import_csv(self):
        path = filedialog.askopenfilename(filetypes=[("CSV", "*.csv"), ("All files", "*.*")])
        if not path:
            return
        try:
            n = self.db.import_csv(path)
        except (OSError, csv.Error, UnicodeDecodeError) as e:
            return messagebox.showerror("Import failed", str(e))
        self.data_changed()
        messagebox.showinfo("Import", f"Imported {n} parts.\n\nColumns read: {', '.join(FIELDS)}, build")

    def show_help(self):
        messagebox.showinfo("How to Use", (
            "Parts\n"
            "• Add every part you own with “+ Add Part”.\n"
            "• Right-click parts to add them to a build or take them out.\n"
            "• “Scan This PC” reads this computer's CPU, board, RAM, graphics, drives and monitors. "
            "You check each part (untick or fix any detail) and choose Add or Skip before anything is saved.\n"
            "• File → Scan Another Computer: one command (or a script) to run on a Raspberry Pi, an Unraid "
            "server or any Linux machine, over SSH or at its terminal; its hardware comes back here for the same "
            "review.\n"
            "• Each build has a type (desktop, laptop, mini PC, server, NAS, single-board computer), which sets "
            "the core parts it's checked for. Change it with Edit Build… (Builds menu or the build's page).\n"
            "• “Add from Listing” reads a part from a store page you've copied (Ctrl+A, Ctrl+C) and pasted in.\n\n"
            "Finding parts\n"
            "• The button next to the search box picks which fields search looks in. "
            "Every word you type must match.\n"
            "• View menu (or the Build box): all parts, spare parts not in any build, "
            "or the parts in one build.\n\n"
            "Builds\n"
            "• Builds menu → New Build, or pick a build to open its page: every part in it, "
            "the total cost, and a check for missing core parts.\n"
            "• “Builds…” (Builds → Manage Builds) lists every build to open, edit or delete; Builds → Edit Build "
            "and Delete Build do it straight from the menu. Deleting a build keeps its parts.\n"
            "• On a build page, “Save Build File…” writes a .pcbuild file. "
            "File → Open Build File shows any .pcbuild file and can import it.\n\n"
            "Syncing between computers\n"
            "• Run the sync server (in the server folder; Docker or Unraid), then File → Sync Settings "
            "on each computer and enter its address and token.\n"
            "• Builds and the parts in them then stay the same everywhere. Spare parts stay on each "
            "computer. F5 or clicking the sync status syncs right away.\n\n"
            "Custom fields\n"
            "• Each kind of part has its own detail fields (socket, cores, capacity, DIMM/SODIMM…). "
            "Parts → Custom Fields… to add or change them. They show in the Key Specs column.\n"
            "• Boxes suggest what you've typed before: ↑/↓ then Enter, or click.\n\n"
            "Tables\n"
            "• Drag a column's edge to resize it; double-click the edge to fit it to its contents. "
            "View → Fit Columns to Contents does every column.\n"
            "• View → Appearance: light, dark, or match your system."))


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--scan":
        # Companion mode: PC-Parts-Inventory --scan [file.pcscan] writes a scan file to review on any computer
        # (File → Open Scan File…), without opening the app or touching its database.
        out = sys.argv[2] if len(sys.argv) > 2 else f"{pc_scan.platform.node() or 'pc'} {date.today()}.pcscan"
        pc_scan.write_scan_file(pc_scan.scan(), out)
        sys.exit(0)
    if IS_LINUX and getattr(sys, "frozen", False):
        refresh_linux_menu_entry()
    App(Inventory()).mainloop()
