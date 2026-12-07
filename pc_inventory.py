"""PC Parts Inventory - a hobbyist desktop app for tracking PC hardware and the builds it goes into.

Run:  python pc_inventory.py
Data is stored in inventory.db (SQLite). No third-party packages needed (tkinter + sqlite3).
Builds can be saved to / opened from .pcbuild files (plain JSON) to share or archive a whole PC.
"""

import csv
import json
import re
import sqlite3
import sys
import tkinter as tk
from datetime import date, datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

IS_MAC = sys.platform == "darwin"


def _data_dir():
    """Where inventory.db lives.

    - Running as a script: next to the script.
    - Packaged Windows/Linux exe: next to the exe (portable - carry it on a USB stick).
    - Packaged macOS .app: ~/Library/Application Support (app bundles aren't writable).
    """
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parent
    if IS_MAC:
        d = Path.home() / "Library" / "Application Support" / "PC Parts Inventory"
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
CORE_PARTS = ["CPU", "Motherboard", "RAM", "Storage", "PSU", "Case"]
CONDITIONS = ["New", "Like New", "Used", "Refurbished", "Faulty"]
STATUSES = ["In Stock", "Installed", "Reserved", "For Sale", "Sold", "RMA"]

# Build filter choices (besides individual build names)
F_ALL = "All parts"
F_NONE = "Not in a build"
F_ANY = "In any build"

SPEC_TEMPLATES = {
    "CPU": "Socket: \nCores/Threads: \nBase/Boost clock: \nTDP: \n",
    "GPU": "Chipset: \nVRAM: \nLength (mm): \nPower connectors: \n",
    "Motherboard": "Socket: \nChipset: \nForm factor: \nRAM type/slots: \nM.2 slots: \n",
    "RAM": "Type (DDR4/DDR5): \nCapacity: \nSpeed: \nTimings: \nModules: \n",
    "Storage": "Type (NVMe/SATA SSD/HDD): \nCapacity: \nInterface: \nHealth: \n",
    "PSU": "Wattage: \nEfficiency: \nModular: \nATX 3.x / 12VHPWR: \n",
    "Case": "Form factor: \nMax GPU length: \nMax cooler height: \nColor: \n",
    "CPU Cooler": "Type (Air/AIO): \nSize: \nSocket support: \nHeight (mm): \n",
    "Case Fan": "Size: \nRGB: \nConnector: \n",
}

# (key, header label, width, anchor)
MAIN_COLUMNS = [
    ("id", "ID", 45, "e"),
    ("category", "Category", 95, "w"),
    ("manufacturer", "Brand", 100, "w"),
    ("name", "Name / Model", 220, "w"),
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
    data["category"] = data["category"] or "Other"
    data["quantity"] = _to_int(data["quantity"], 1)
    data["price"] = _to_float(data["price"])
    data["condition"] = data["condition"] or "New"
    data["status"] = data["status"] or "In Stock"
    return data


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
        self.conn = sqlite3.connect(path)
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
            );"""
        )
        # Upgrade databases made by the first version of the app.
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(parts)")}
        if "build_id" not in cols:
            self.conn.execute("ALTER TABLE parts ADD COLUMN build_id INTEGER")
        self.conn.commit()

    @staticmethod
    def _now():
        return datetime.now().isoformat(timespec="seconds")

    # ---- parts
    def search(self, text="", category="All", status="All", build=F_ALL):
        sql = self.PART_SELECT + " WHERE 1=1"
        args = []
        if text:
            like = f"%{text}%"
            sql += (" AND (p.name LIKE ? OR p.manufacturer LIKE ? OR p.model LIKE ? OR p.serial LIKE ?"
                    " OR p.location LIKE ? OR p.specs LIKE ? OR p.notes LIKE ? OR b.name LIKE ?)")
            args += [like] * 8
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
        return self.conn.execute(sql + " ORDER BY p.category, p.manufacturer, p.name", args).fetchall()

    def get(self, part_id):
        return self.conn.execute(self.PART_SELECT + " WHERE p.id = ?", (part_id,)).fetchone()

    def save(self, data, part_id=None):
        row = {k: data.get(k, "") for k in FIELDS}
        row["build_id"] = data.get("build_id") or None
        row["status"] = sync_status(row["status"], row["build_id"])
        row["updated_at"] = self._now()
        if part_id is None:
            cols = ", ".join(row)
            marks = ", ".join("?" * len(row))
            cur = self.conn.execute(f"INSERT INTO parts ({cols}) VALUES ({marks})", list(row.values()))
            part_id = cur.lastrowid
        else:
            sets = ", ".join(f"{k} = ?" for k in row)
            self.conn.execute(f"UPDATE parts SET {sets} WHERE id = ?", [*row.values(), part_id])
        self.conn.commit()
        return part_id

    def delete(self, ids):
        self.conn.executemany("DELETE FROM parts WHERE id = ?", [(i,) for i in ids])
        self.conn.commit()

    def assign(self, ids, build_id):
        """Put parts into a build (or take them out with build_id=None)."""
        for i in ids:
            r = self.get(i)
            if r is None:
                continue
            self.conn.execute("UPDATE parts SET build_id = ?, status = ?, updated_at = ? WHERE id = ?",
                              (build_id, sync_status(r["status"], build_id), self._now(), i))
        self.conn.commit()

    def known_values(self, column):
        rows = self.conn.execute(
            f"SELECT DISTINCT {column} FROM parts WHERE {column} != '' ORDER BY {column}")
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

    def build_by_name(self, name):
        return self.conn.execute("SELECT * FROM builds WHERE name = ?", (name,)).fetchone()

    def build_parts(self, build_id):
        rows = self.conn.execute(self.PART_SELECT + " WHERE p.build_id = ?", (build_id,)).fetchall()
        return sorted(rows, key=cat_order)

    def create_build(self, name, description="", notes=""):
        """Raises sqlite3.IntegrityError if the name is taken."""
        cur = self.conn.execute(
            "INSERT INTO builds (name, description, notes, created_at) VALUES (?, ?, ?, ?)",
            (name, description, notes, self._now()))
        self.conn.commit()
        return cur.lastrowid

    def update_build(self, build_id, name, description, notes):
        self.conn.execute("UPDATE builds SET name = ?, description = ?, notes = ? WHERE id = ?",
                          (name, description, notes, build_id))
        self.conn.commit()

    def delete_build(self, build_id):
        """Deletes the build only; its parts stay in the inventory, unassigned."""
        ids = [r["id"] for r in self.build_parts(build_id)]
        self.assign(ids, None)
        self.conn.execute("DELETE FROM builds WHERE id = ?", (build_id,))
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
            "description": b["description"] or "",
            "notes": b["notes"] or "",
            "parts": [{k: r[k] for k in FIELDS} for r in self.build_parts(build_id)],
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
        build_id = self.create_build(self.unique_build_name(str(data.get("name", ""))),
                                     str(data.get("description") or ""), str(data.get("notes") or ""))
        for part in data["parts"]:
            self.save({**part, "build_id": build_id})
        return build_id

    # ---- CSV
    def export_csv(self, path):
        rows = self.conn.execute(self.PART_SELECT + " ORDER BY p.id").fetchall()
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["id", *FIELDS, "build"])
            for r in rows:
                w.writerow([r["id"], *(r[k] for k in FIELDS), r["build_name"] or ""])
        return len(rows)

    def import_csv(self, path):
        count = 0
        with open(path, newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                data = clean_part(row)
                if not data["name"]:
                    continue
                build_name = (row.get("build") or "").strip()
                if build_name:
                    b = self.build_by_name(build_name)
                    data["build_id"] = b["id"] if b else self.create_build(build_name)
                self.save(data)
                count += 1
        return count


# --------------------------------------------------------------------------- shared widgets

def make_tree(parent, columns, sort_cb=None):
    frame = ttk.Frame(parent)
    tree = ttk.Treeview(frame, columns=[c[0] for c in columns], show="headings", selectmode="extended")
    for key, label, width, anchor in columns:
        tree.heading(key, text=label, command=(lambda k=key: sort_cb(k)) if sort_cb else "")
        tree.column(key, width=width, anchor=anchor, stretch=key == "name")
    ys = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    xs = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
    tree.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
    tree.grid(row=0, column=0, sticky="nsew")
    ys.grid(row=0, column=1, sticky="ns")
    xs.grid(row=1, column=0, sticky="ew")
    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)
    return frame, tree


def part_values(row, columns):
    r = dict(row)
    out = []
    for key, *_ in columns:
        if key == "price":
            v = money(r.get("price"))
        elif key == "line_total":
            v = money(r["price"] * r["quantity"]) if r.get("price") is not None else ""
        else:
            v = r.get(key)
        out.append("" if v is None else v)
    return out


def build_summary(rows):
    """(units, total cost, missing core categories) for a list of parts."""
    units = sum(r["quantity"] for r in rows)
    total = sum((r["price"] or 0) * r["quantity"] for r in rows)
    have = {r["category"] for r in rows}
    return units, total, [c for c in CORE_PARTS if c not in have]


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
        self.vars = {}
        body = self.body
        body.columnconfigure(1, weight=1)
        body.columnconfigure(3, weight=1)

        def field(label, key, row, col, widget="entry", values=None):
            ttk.Label(body, text=label).grid(row=row, column=col, sticky="w", padx=(0, 6), pady=3)
            var = tk.StringVar()
            if widget == "combo":
                w = ttk.Combobox(body, textvariable=var, values=values, state="readonly")
            elif widget == "combo-free":
                w = ttk.Combobox(body, textvariable=var, values=values)
            elif widget == "spin":
                w = ttk.Spinbox(body, textvariable=var, from_=0, to=100000, width=8)
            else:
                w = ttk.Entry(body, textvariable=var)
            w.grid(row=row, column=col + 1, sticky="ew", pady=3, padx=(0, 12))
            self.vars[key] = var
            return w

        db = app.db
        self.cat_box = field("Category *", "category", 0, 0, "combo", CATEGORIES)
        field("Brand", "manufacturer", 0, 2, "combo-free", db.known_values("manufacturer"))
        name_entry = field("Name *", "name", 1, 0)
        field("Model / Part #", "model", 1, 2)
        field("Serial #", "serial", 2, 0)
        field("Quantity", "quantity", 2, 2, "spin")
        field("Condition", "condition", 3, 0, "combo", CONDITIONS)
        field("Status", "status", 3, 2, "combo", STATUSES)
        field("Build", "build_name", 4, 0, "combo", ["(none)", *[b["name"] for b in db.builds()]])
        field("Location", "location", 4, 2, "combo-free", db.known_values("location"))
        field("Price paid (each)", "price", 5, 0)
        field("Purchased (YYYY-MM-DD)", "purchase_date", 5, 2)
        field("Warranty until", "warranty_until", 6, 0)

        ttk.Label(body, text="Specs").grid(row=7, column=0, sticky="nw", pady=3)
        self.specs = tk.Text(body, height=7, width=60, wrap="word")
        self.specs.grid(row=7, column=1, columnspan=3, sticky="nsew", pady=3)
        ttk.Label(body, text="Notes").grid(row=8, column=0, sticky="nw", pady=3)
        self.notes = tk.Text(body, height=4, width=60, wrap="word")
        self.notes.grid(row=8, column=1, columnspan=3, sticky="nsew", pady=3)
        body.rowconfigure(7, weight=1)
        body.rowconfigure(8, weight=1)

        buttons = ttk.Frame(body)
        buttons.grid(row=9, column=0, columnspan=4, sticky="e", pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="Save", command=self.on_save).pack(side="right", padx=6)

        defaults = {"category": "CPU", "quantity": "1", "condition": "New", "status": "In Stock",
                    "build_name": "(none)"}
        initial = dict(initial) if initial else {}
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
        bind_shortcut(self, "Return", self.on_save)
        self.run(name_entry)

    def on_category(self, _event=None):
        """Swap in the spec template if the specs box is empty or still an untouched template."""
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
        price = _to_float(data["price"])
        if data["price"] and price is None:
            return messagebox.showerror("Bad price", "Price must be a number.", parent=self)
        data["price"] = price
        for key in ("purchase_date", "warranty_until"):
            if not _valid_date(data[key]):
                return messagebox.showerror("Bad date", "Dates must look like 2026-12-07.", parent=self)
        build = self.app.db.build_by_name(data.pop("build_name"))
        data["build_id"] = build["id"] if build else None

        self.result = data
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
        ttk.Label(body, text="Short description").grid(row=1, column=0, sticky="w", pady=3, padx=(0, 8))
        self.desc = tk.StringVar(value=initial.get("description", ""))
        ttk.Entry(body, textvariable=self.desc).grid(row=1, column=1, sticky="ew", pady=3)
        ttk.Label(body, text="Notes").grid(row=2, column=0, sticky="nw", pady=3)
        self.notes = tk.Text(body, height=6, width=50, wrap="word")
        self.notes.grid(row=2, column=1, sticky="nsew", pady=3)
        self.notes.insert("1.0", initial.get("notes", ""))
        body.rowconfigure(2, weight=1)
        ttk.Label(body, text="e.g. \"Main gaming rig\", \"Living-room HTPC\", \"Kid's first PC\"",
                  foreground="#666").grid(row=3, column=1, sticky="w")
        buttons = ttk.Frame(body)
        buttons.grid(row=4, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="Save", command=self.on_save).pack(side="right", padx=6)
        self.bind("<Return>", lambda e: self.on_save() if e.widget is not self.notes else None)
        self.run(name_entry)

    def on_save(self):
        name = self.name.get().strip()
        if not name:
            return messagebox.showerror("Missing name", "Please give the build a name.", parent=self)
        self.result = {"name": name, "description": self.desc.get().strip(),
                       "notes": self.notes.get("1.0", "end").strip()}
        self.destroy()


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
                  foreground="#666").pack(side="left", padx=8)
        frame, self.tree = make_tree(self.body, BUILD_COLUMNS[:6])
        frame.pack(fill="both", expand=True)
        self.tree.bind("<Double-1>", lambda e: self.on_ok())
        buttons = ttk.Frame(self.body)
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="Add Selected", command=self.on_ok).pack(side="right", padx=6)
        self.reload()
        self.run(entry)

    def reload(self):
        self.tree.delete(*self.tree.get_children())
        rows = [r for r in self.db.search(self.search.get().strip(), build=F_NONE) if r["status"] != "Sold"]
        for r in sorted(rows, key=cat_order):
            self.tree.insert("", "end", iid=str(r["id"]), values=part_values(r, BUILD_COLUMNS[:6]))

    def on_ok(self):
        self.result = [int(i) for i in self.tree.selection()]
        self.destroy()


# --------------------------------------------------------------------------- build pages

class BuildListView(ttk.Frame):
    """Shared layout for a build page: header, summary, and a parts table."""

    def __init__(self, parent):
        super().__init__(parent, padding=12)
        self.title_lbl = ttk.Label(self, font=("Segoe UI", 16, "bold"))
        self.title_lbl.pack(anchor="w")
        self.desc_lbl = ttk.Label(self, wraplength=820, justify="left")
        self.desc_lbl.pack(anchor="w", fill="x")
        self.check_lbl = ttk.Label(self)
        self.check_lbl.pack(anchor="w", pady=(4, 6))
        frame, self.tree = make_tree(self, BUILD_COLUMNS)
        frame.pack(fill="both", expand=True)
        self.total_lbl = ttk.Label(self, font=("Segoe UI", 11, "bold"))
        self.total_lbl.pack(anchor="e", pady=(6, 0))
        self.tree.tag_configure("faulty", foreground="#b00020")

    def show(self, name, description, notes, rows, ids=None):
        self.title_lbl.config(text=name)
        text = description or ""
        if notes:
            text += ("\n\n" if text else "") + notes
        self.desc_lbl.config(text=text)
        self.tree.delete(*self.tree.get_children())
        for i, r in enumerate(rows):
            tags = ("faulty",) if r["condition"] == "Faulty" or r["status"] == "RMA" else ()
            self.tree.insert("", "end", iid=str(ids[i]) if ids else None,
                             values=part_values(r, BUILD_COLUMNS), tags=tags)
        units, total, missing = build_summary(rows)
        if not rows:
            self.check_lbl.config(text="This build has no parts yet.", foreground="#666")
        elif missing:
            self.check_lbl.config(text="Missing core parts: " + ", ".join(missing), foreground="#b06000")
        else:
            self.check_lbl.config(text="✓ Has all the core parts (CPU, motherboard, RAM, storage, PSU, case)",
                                  foreground="#2e7d32")
        self.total_lbl.config(text=f"{len(rows)} line(s)  •  {units} item(s)  •  Total spent: {money(total)}")


class BuildWindow(tk.Toplevel):
    """The page for one build in your inventory."""

    def __init__(self, app, build_id):
        super().__init__(app)
        self.app, self.db, self.build_id = app, app.db, build_id
        self.geometry("920x580")

        bar = ttk.Frame(self, padding=(12, 8, 12, 0))
        bar.pack(fill="x")
        ttk.Button(bar, text="+ Add Parts…", command=self.add_parts).pack(side="left")
        ttk.Button(bar, text="Remove from Build", command=self.remove_parts).pack(side="left", padx=4)
        ttk.Button(bar, text="Edit Part…", command=self.edit_part).pack(side="left")
        ttk.Button(bar, text="Delete Build", command=self.delete_build).pack(side="right")
        ttk.Button(bar, text="Save Build File…", command=self.export).pack(side="right", padx=4)
        ttk.Button(bar, text="Rename / Notes…", command=self.edit_info).pack(side="right")

        self.view = BuildListView(self)
        self.view.pack(fill="both", expand=True)
        self.view.tree.bind("<Double-1>", lambda e: self.edit_part())
        self.view.tree.bind("<Delete>", lambda e: self.remove_parts())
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
        self.view.show(b["name"], b["description"], b["notes"], rows, [r["id"] for r in rows])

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
        b = dict(self.db.get_build(self.build_id))
        info = BuildInfoDialog(self, "Edit Build", b).result
        if info:
            try:
                self.db.update_build(self.build_id, info["name"], info["description"], info["notes"])
            except sqlite3.IntegrityError:
                return messagebox.showerror("Name taken", "Another build already has that name.", parent=self)
            self.app.data_changed()

    def export(self):
        self.app.export_build(self.build_id, parent=self)

    def delete_build(self):
        if messagebox.askyesno("Delete build",
                               f"Delete the build “{self.name}”?\n\nIts parts stay in your inventory, "
                               "just marked as not in a build.", parent=self):
            self.db.delete_build(self.build_id)
            self.app.data_changed()

    def close(self):
        self.app.build_windows.pop(self.build_id, None)
        self.destroy()


class BuildFileViewer(tk.Toplevel):
    """Read-only view of a .pcbuild file, with the option to add it to the inventory."""

    def __init__(self, app, data, path):
        super().__init__(app)
        self.app, self.data = app, data
        self.title(f"Build file – {Path(path).name}")
        self.geometry("920x560")
        bar = ttk.Frame(self, padding=(12, 8, 12, 0))
        bar.pack(fill="x")
        exported = str(data.get("exported", ""))[:10]
        ttk.Label(bar, text=f"Opened from file: {Path(path).name}" + (f"   (saved {exported})" if exported else ""),
                  foreground="#666").pack(side="left")
        ttk.Button(bar, text="Close", command=self.destroy).pack(side="right")
        ttk.Button(bar, text="Import into My Inventory", command=self.import_it).pack(side="right", padx=4)
        view = BuildListView(self)
        view.pack(fill="both", expand=True)
        view.show(str(data.get("name") or "Untitled build"), str(data.get("description") or ""),
                  str(data.get("notes") or ""), sorted(data["parts"], key=cat_order))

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
        super().__init__()
        self.db = db
        self.title("PC Parts Inventory")
        self.geometry("1240x700")
        self.minsize(900, 450)
        self.sort_col, self.sort_desc = None, False
        self.rows = []
        self.build_windows = {}

        try:
            import sv_ttk  # Windows 11 "Sun Valley" look; pip install sv-ttk
            sv_ttk.set_theme("light")
        except ImportError:  # still runs as a plain script without it, just older-looking
            style = ttk.Style(self)
            if "vista" in style.theme_names():
                style.theme_use("vista")
            style.configure("Treeview", rowheight=24)

        self.search_var = tk.StringVar()
        self.cat_var = tk.StringVar(value="All")
        self.status_var = tk.StringVar(value="All")
        self.build_var = tk.StringVar(value=F_ALL)

        self._build_menus()
        self._build_toolbar()
        self._build_table()
        self._build_detail()
        self.status = ttk.Label(self, anchor="w", padding=(10, 4), relief="sunken")
        self.status.pack(fill="x", side="bottom")

        bind_shortcut(self, "n", self.add_part)
        bind_shortcut(self, "b", self.new_build)
        bind_shortcut(self, "o", self.open_build_file)
        bind_shortcut(self, "f", lambda: self.search_entry.focus_set())
        self.search_var.trace_add("write", lambda *_: self.refresh())
        self.data_changed()

    # ---- menus
    def _build_menus(self):
        mod = "Cmd" if IS_MAC else "Ctrl"
        menubar = tk.Menu(self)

        m = tk.Menu(menubar, tearoff=0)
        m.add_command(label="Open Build File…", accelerator=f"{mod}+O", command=self.open_build_file)
        m.add_separator()
        m.add_command(label="Import Parts from CSV…", command=self.import_csv)
        m.add_command(label="Export All Parts to CSV…", command=self.export_csv)
        m.add_separator()
        m.add_command(label="Exit", command=self.destroy)
        menubar.add_cascade(label="File", menu=m)

        m = tk.Menu(menubar, tearoff=0)
        m.add_command(label="Add Part…", accelerator=f"{mod}+N", command=self.add_part)
        m.add_command(label="Edit Part…", command=self.edit_part)
        m.add_command(label="Duplicate Part…", command=self.duplicate_part)
        m.add_command(label="Delete Part(s)", accelerator="Del", command=self.delete_parts)
        m.add_separator()
        m.add_command(label="Remove Selected from Their Build", command=lambda: self.assign_selected(None))
        menubar.add_cascade(label="Parts", menu=m)

        self.builds_menu = tk.Menu(menubar, tearoff=0, postcommand=self._fill_builds_menu)
        menubar.add_cascade(label="Builds", menu=self.builds_menu)

        self.view_menu = tk.Menu(menubar, tearoff=0, postcommand=self._fill_view_menu)
        menubar.add_cascade(label="View", menu=self.view_menu)

        m = tk.Menu(menubar, tearoff=0)
        m.add_command(label="How to Use…", command=self.show_help)
        menubar.add_cascade(label="Help", menu=m)
        self.config(menu=menubar)
        self._fill_builds_menu()
        self._fill_view_menu()

    def _fill_builds_menu(self):
        mod = "Cmd" if IS_MAC else "Ctrl"
        m = self.builds_menu
        m.delete(0, "end")
        m.add_command(label="New Build…", accelerator=f"{mod}+B", command=self.new_build)
        m.add_command(label="Open Build File…", accelerator=f"{mod}+O", command=self.open_build_file)
        m.add_separator()
        builds = self.db.builds()
        if not builds:
            m.add_command(label="(no builds yet)", state="disabled")
        for b in builds:
            m.add_command(label=f"{b['name']}   ({b['part_count']} parts, {money(b['total'])})",
                          command=lambda i=b["id"]: self.open_build(i))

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

    # ---- layout
    def _build_toolbar(self):
        bar = ttk.Frame(self, padding=(10, 8))
        bar.pack(fill="x")

        ttk.Label(bar, text="Search:").pack(side="left")
        self.search_entry = ttk.Entry(bar, textvariable=self.search_var, width=18)
        self.search_entry.pack(side="left", padx=(4, 10))

        def combo(label, var, values, width):
            ttk.Label(bar, text=label).pack(side="left")
            c = ttk.Combobox(bar, textvariable=var, values=values, state="readonly", width=width)
            c.pack(side="left", padx=(4, 10))
            c.bind("<<ComboboxSelected>>", lambda e: self.refresh())
            return c

        self.build_combo = combo("Build:", self.build_var, [], 14)
        combo("Category:", self.cat_var, ["All", *CATEGORIES], 9)
        combo("Status:", self.status_var, ["All", *STATUSES], 7)

        # Highlight the main actions (Accent style only exists in the Sun Valley theme).
        try:
            ttk.Style().layout("Accent.TButton")
            accent = "Accent.TButton"
        except tk.TclError:
            accent = "TButton"
        for text, cmd, st in [("Delete", self.delete_parts, "TButton"), ("Edit", self.edit_part, "TButton"),
                              ("+ Add Part", self.add_part, accent), ("+ New Build", self.new_build, accent)]:
            ttk.Button(bar, text=text, command=cmd, style=st).pack(side="right", padx=2)

    def _build_table(self):
        self.paned = ttk.PanedWindow(self, orient="horizontal")
        self.paned.pack(fill="both", expand=True, padx=10)
        frame, self.tree = make_tree(self.paned, MAIN_COLUMNS, self.sort_by)
        self.paned.add(frame, weight=4)

        self.tree.tag_configure("faulty", foreground="#b00020")
        self.tree.tag_configure("gone", foreground="#888888")
        self.tree.bind("<Double-1>", lambda e: self.edit_part())
        self.tree.bind("<Return>", lambda e: self.edit_part())
        self.tree.bind("<Delete>", lambda e: self.delete_parts())
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.show_detail())
        for seq in (["<Button-2>", "<Control-Button-1>"] if IS_MAC else ["<Button-3>"]):
            self.tree.bind(seq, self.popup)

    def _build_detail(self):
        frame = ttk.LabelFrame(self.paned, text="Details", padding=8)
        self.detail_build_btn = ttk.Button(frame, text="Open Build Page")
        self.detail_build_btn.pack(side="bottom", fill="x", pady=(6, 0))
        self.detail = tk.Text(frame, width=34, wrap="word", state="disabled", relief="flat",
                              background=ttk.Style().lookup("TLabelframe", "background") or self.cget("background"),
                              highlightthickness=0, borderwidth=0, font=("Segoe UI", 10))
        self.detail.pack(fill="both", expand=True)
        self.detail.tag_configure("h", font=("Segoe UI", 12, "bold"))
        self.detail.tag_configure("k", font=("Segoe UI", 10, "bold"))
        self.paned.add(frame, weight=1)

    # ---- data <-> view
    def data_changed(self, select_id=None):
        """Call after anything in the database changes: refreshes every open window."""
        names = [b["name"] for b in self.db.builds()]
        self.build_combo.config(values=[F_ALL, F_NONE, F_ANY, *names])
        if self.build_var.get() not in (F_ALL, F_NONE, F_ANY, *names):
            self.build_var.set(F_ALL)
        self.refresh(select_id)
        for w in list(self.build_windows.values()):
            w.reload()

    def clear_filters(self):
        self.cat_var.set("All")
        self.status_var.set("All")
        self.build_var.set(F_ALL)
        self.search_var.set("")  # triggers refresh

    def refresh(self, select_id=None):
        keep = select_id if select_id is not None else (self.selected_ids() or [None])[0]
        self.rows = self.db.search(self.search_var.get().strip(), self.cat_var.get(),
                                   self.status_var.get(), self.build_var.get())
        if self.sort_col:
            def keyfn(r):
                v = r[self.sort_col]
                return (v is None or v == "", v if isinstance(v, (int, float)) else str(v or "").lower())
            self.rows = sorted(self.rows, key=keyfn, reverse=self.sort_desc)

        self.tree.delete(*self.tree.get_children())
        for r in self.rows:
            tags = ()
            if r["condition"] == "Faulty" or r["status"] == "RMA":
                tags = ("faulty",)
            elif r["status"] == "Sold":
                tags = ("gone",)
            values = part_values(r, MAIN_COLUMNS)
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
            for label, key in [("Category", "category"), ("Model", "model"), ("Serial", "serial"),
                               ("Quantity", "quantity"), ("Condition", "condition"),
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
                self.detail.insert("end", "\nSpecs\n", "k")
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
                                      "• Builds menu: open a build's page\n"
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
            build_id = self.db.create_build(info["name"], info["description"], info["notes"])
        except sqlite3.IntegrityError:
            messagebox.showerror("Name taken", f"You already have a build called “{info['name']}”.")
            return None
        self.build_var.set(info["name"])  # show the new build in the main window
        self.data_changed()
        return build_id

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
            "• Right-click parts to add them to a build or take them out.\n\n"
            "Finding parts\n"
            "• View menu (or the Build box): all parts, spare parts not in any build, "
            "or the parts in one build.\n\n"
            "Builds\n"
            "• Builds menu → New Build, or pick a build to open its page: every part in it, "
            "the total cost, and a check for missing core parts.\n"
            "• On a build page, “Save Build File…” writes a .pcbuild file. "
            "File → Open Build File shows any .pcbuild file and can import it."))


if __name__ == "__main__":
    App(Inventory()).mainloop()
