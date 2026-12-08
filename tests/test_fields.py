"""Tests for custom fields (values, migration, CSV, build files, sync) and autocomplete.

Run:  python -m unittest discover -s tests -v
"""

import csv
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import pc_inventory as app  # noqa: E402
from test_sync import Base, part  # noqa: E402


class TestFieldValues(unittest.TestCase):
    def test_sizes(self):
        self.assertEqual(app.parse_size("2tb"), "2 TB")
        self.assertEqual(app.parse_size("512"), "512 GB")
        self.assertEqual(app.parse_size("1,5 T"), "1.5 TB")
        self.assertEqual(app.parse_size(" 16 GiB "), "16 GB")
        self.assertIsNone(app.parse_size("big"))
        self.assertEqual(app.size_in_gb("2 TB"), 2048)

    def test_normalize_and_format(self):
        clock = {"label": "Boost clock", "type": "number", "unit": "GHz"}
        cores = {"label": "Cores", "type": "number", "unit": ""}
        self.assertEqual(app.normalize_field(clock, "5.2 GHz"), (5.2, None))
        self.assertEqual(app.normalize_field(cores, "8"), (8, None))
        self.assertIsNotNone(app.normalize_field(cores, "eight")[1])
        self.assertEqual(app.normalize_field(cores, ""), ("", None))
        self.assertEqual(app.format_field(clock, 5.2), "5.2 GHz")
        self.assertEqual(app.format_field(cores, 8), "8 cores")
        self.assertEqual(app.format_field(cores, 8, with_label=True), "8")
        self.assertIsNotNone(app.normalize_field({"label": "VRAM", "type": "size"}, "lots")[1])

    def test_clean_fields_drops_junk(self):
        defs = app.clean_fields([{"key": "a", "label": "A", "type": "weird"}, {"key": "a", "label": "dup"},
                                 {"label": "no key"}, "nope"])
        self.assertEqual(defs, [{"key": "a", "label": "A", "type": "text", "unit": "", "options": [],
                                 "categories": []}])


class TestFieldStorage(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = app.Inventory(self.tmp / "a.db")

    def tearDown(self):
        self.db.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_defaults_and_category_filter(self):
        keys = [f["key"] for f in self.db.fields_for("CPU")]
        self.assertEqual(keys, ["socket", "cores", "threads", "base_clock", "boost_clock"])
        self.assertIn("ram_module", [f["key"] for f in self.db.fields_for("RAM")])
        self.assertEqual(self.db.fields_for("Monitor"), [])
        self.assertFalse(self.db.has_unsynced())  # the starting fields aren't a "change"

    def test_values_saved_searched_and_kept(self):
        pid = self.db.save({**part("Ryzen"), "extra": {"socket": "AM5", "cores": 8, "threads": ""}})
        r = self.db.get(pid)
        self.assertEqual(app.part_extra(r), {"socket": "AM5", "cores": 8})
        self.assertEqual([x["id"] for x in self.db.search("am5")], [pid])
        # Editing without "extra" (e.g. from an older code path) keeps the values.
        self.db.save({**{k: r[k] for k in app.FIELDS}, "price": 10}, pid)
        self.assertEqual(app.part_extra(self.db.get(pid))["socket"], "AM5")
        self.assertEqual(app.part_summary(self.db.get(pid), self.db.fields()), "AM5  ·  8 cores")
        self.assertEqual(self.db.field_values("socket"), ["AM5"])

    def test_choose_search_fields(self):
        cpu = self.db.save({**part("Ryzen 7 9800X3D", notes="bought used from a friend"),
                            "extra": {"socket": "AM5", "boost_clock": 5.2}})
        ram = self.db.save({**part("Trident Z5", "RAM", manufacturer="G.Skill"),
                            "extra": {"ram_type": "DDR5", "ram_module": "DIMM"}})
        ids = lambda text: [r["id"] for r in self.db.search(text)]
        self.assertEqual(ids("am5"), [cpu])
        self.assertEqual(ids("5.2 ghz"), [cpu])  # formatted value with its unit
        self.assertEqual(ids("ryzen am5"), [cpu])  # every word has to match somewhere
        self.assertEqual(ids("ryzen ddr5"), [])
        self.assertEqual(ids("friend"), [cpu])
        self.db.set_search_in({"name", "manufacturer", "model"})
        self.assertEqual(ids("am5"), [])
        self.assertEqual(ids("friend"), [])
        self.assertEqual(ids("g.skill"), [ram])
        self.db.set_search_in({"field:ram_type"})
        self.assertEqual(ids("ddr5"), [ram])
        self.assertEqual(ids("dimm"), [])  # module type isn't ticked
        self.db.set_search_in(set())  # everything again
        self.assertIsNone(self.db.search_in())
        self.assertEqual(ids("dimm"), [ram])

    def test_old_spec_lines_move_into_fields(self):
        path = self.tmp / "old.db"
        c = sqlite3.connect(path)
        c.execute("""CREATE TABLE parts (id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT NOT NULL,
            manufacturer TEXT DEFAULT '', name TEXT NOT NULL, model TEXT DEFAULT '', serial TEXT DEFAULT '',
            quantity INTEGER NOT NULL DEFAULT 1, condition TEXT DEFAULT 'New', status TEXT DEFAULT 'In Stock',
            location TEXT DEFAULT '', price REAL, purchase_date TEXT DEFAULT '', warranty_until TEXT DEFAULT '',
            specs TEXT DEFAULT '', notes TEXT DEFAULT '', updated_at TEXT)""")
        c.execute("INSERT INTO parts (category, name, specs) VALUES ('CPU', 'Ryzen', ?)",
                  ("Socket: AM5\nCores/Threads: 8/16\nBase/Boost clock: \nTDP: 120W\n",))
        c.execute("INSERT INTO parts (category, name, specs) VALUES ('Storage', 'SSD', ?)",
                  ("Type (NVMe/SATA SSD/HDD): NVMe SSD\nCapacity: 2TB\nInterface: \nHealth: 100%\n",))
        c.execute("INSERT INTO parts (category, name, specs) VALUES ('PSU', 'PSU', 'Wattage: lots\n')")
        c.commit()
        c.close()
        db = app.Inventory(path)
        cpu, psu, ssd = db.search()  # sorted by category
        self.assertEqual(app.part_extra(cpu), {"socket": "AM5"})
        self.assertEqual(cpu["specs"], "Cores/Threads: 8/16\nTDP: 120W")  # filled-in lines it can't map stay
        self.assertEqual(app.part_extra(ssd), {"storage_type": "NVMe SSD", "capacity": "2 TB"})
        self.assertEqual(ssd["specs"], "Interface: \nHealth: 100%")
        self.assertEqual(psu["specs"].strip(), "Wattage: lots")  # not a number: left alone
        db.conn.close()

    def test_csv_roundtrip(self):
        self.db.save({**part("Big SSD", "Storage"), "extra": {"capacity": "4 TB", "storage_type": "HDD"}})
        f = self.tmp / "parts.csv"
        self.db.export_csv(f)
        header = next(csv.reader(open(f, encoding="utf-8")))
        self.assertIn("field:capacity", header)
        other = app.Inventory(self.tmp / "b.db")
        other.import_csv(f)
        self.assertEqual(app.part_extra(other.search()[0]), {"capacity": "4 TB", "storage_type": "HDD"})
        # A hand-made CSV can just use the field's name as the column.
        g = self.tmp / "hand.csv"
        g.write_text("name,category,Capacity,Module type\nLaptop RAM,RAM,16gb,SODIMM\n", encoding="utf-8")
        other.import_csv(g)
        ram = other.search(category="RAM")[0]
        self.assertEqual(app.part_extra(ram), {"capacity": "16 GB", "ram_module": "SODIMM"})
        other.conn.close()

    def test_build_file_brings_its_fields(self):
        self.db.set_fields([*self.db.fields(), {"key": "rgb", "label": "RGB", "type": "choice",
                                                "options": ["Yes", "No"], "categories": ["Case Fan"]}])
        b = self.db.create_build("Rig")
        self.db.save({**part("Fan", "Case Fan"), "build_id": b, "extra": {"rgb": "Yes"}})
        f = self.tmp / "rig.pcbuild"
        self.db.export_build(b, f)
        other = app.Inventory(self.tmp / "b.db")
        bid = other.import_build(other.read_build_file(f))
        self.assertIn("rgb", [x["key"] for x in other.fields_for("Case Fan")])
        self.assertEqual(app.part_extra(other.build_parts(bid)[0]), {"rgb": "Yes"})
        other.conn.close()


class TestFieldSync(Base):
    def test_field_definitions_and_values_sync(self):
        a, b = self.computer("desktop"), self.computer("laptop")
        a.set_fields([*a.fields(), {"key": "color", "label": "Color", "type": "text", "categories": ["Case"]}])
        bid = a.create_build("Rig")
        a.save({**part("Case", "Case"), "build_id": bid, "extra": {"color": "White"}})
        self.assertEqual(self.sync(a)["fields"], "sent")
        self.assertEqual(self.sync(b)["fields"], "received")
        self.assertIn("color", [f["key"] for f in b.fields()])
        self.assertEqual(app.part_extra(b.build_parts(b.build_by_name("Rig")["id"])[0]), {"color": "White"})
        # Removing a field on the laptop removes it on the desktop too.
        b.set_fields([f for f in b.fields() if f["key"] != "socket"])
        self.sync(b)
        self.assertEqual(self.sync(a)["fields"], "received")
        self.assertNotIn("socket", [f["key"] for f in a.fields()])
        self.assertFalse(a.has_unsynced())

    def test_older_app_does_not_wipe_field_values(self):
        a, b = self.computer("desktop"), self.computer("laptop")
        bid = a.create_build("Rig")
        a.save({**part("Ryzen"), "build_id": bid, "extra": {"socket": "AM5"}})
        self.sync(a)
        self.sync(b)
        # The laptop still runs 1.1.0: it renames the build and sends parts without "extra".
        uid = b.build_by_name("Rig")["uid"]
        client = app.SyncClient(b.path, self.url, "test-token")
        _, cur = client.request("GET", f"/api/builds/{uid}")
        doc = cur["build"]
        doc["name"] = "Rig v2"
        for p in doc["parts"]:
            p.pop("extra", None)
        doc.pop("fields", None)
        client.request("PUT", f"/api/builds/{uid}", {"base_rev": cur["rev"], "build": doc})
        self.sync(a)
        self.assertEqual(a.get_build(bid)["name"], "Rig v2")
        self.assertEqual(app.part_extra(a.build_parts(bid)[0]), {"socket": "AM5"})

    def test_second_computer_takes_the_servers_fields(self):
        a, b = self.computer("desktop"), self.computer("laptop")
        a.set_fields(a.fields()[:3])
        self.sync(a)
        self.sync(b)  # b only has the untouched defaults, so the server's copy wins
        self.assertEqual([f["key"] for f in b.fields()], [f["key"] for f in a.fields()])

    def test_older_server_without_shared_settings(self):
        a, b = self.computer("desktop"), self.computer("laptop")
        real = self.server.RequestHandlerClass.do_GET

        def old_get(handler):
            if handler.path.startswith("/api/shared"):
                return handler.send_json(404, {"error": "not found"})
            return real(handler)
        self.server.RequestHandlerClass.do_GET = old_get
        a.set_fields([*a.fields(), {"key": "color", "label": "Color", "type": "text", "categories": ["Case"]}])
        bid = a.create_build("Rig")
        a.save({**part("Case", "Case"), "build_id": bid, "extra": {"color": "White"}})
        self.assertEqual(self.sync(a)["fields"], "unsupported")
        self.sync(b)
        # The definitions still travel inside the build.
        self.assertIn("color", [f["key"] for f in b.fields()])


@unittest.skipUnless(os.environ.get("DISPLAY") or sys.platform in ("win32", "darwin"), "needs a display")
class TestAutocomplete(unittest.TestCase):
    def setUp(self):
        self.root = app.tk.Tk()
        self.entry = app.AutocompleteEntry(self.root, ["Ryzen 5 7600X", "Ryzen 7 9800X3D", "Core i9-14900K"])
        self.entry.pack()
        self.saved = []
        self.root.bind("<Return>", lambda e: self.saved.append("dialog saved"))
        self.root.update()
        self.entry.focus_force()
        self.root.update()

    def tearDown(self):
        self.root.destroy()

    def keys(self, *names):
        for k in names:
            self.entry.event_generate("<KeyPress>", keysym=k)
            self.entry.event_generate("<KeyRelease>", keysym=k)
            self.root.update()
            time.sleep(0.02)

    def test_matching_order(self):
        self.assertEqual(self.entry.matches("ry"), ["Ryzen 5 7600X", "Ryzen 7 9800X3D"])
        self.assertEqual(self.entry.matches("i9"), ["Core i9-14900K"])  # start of a word
        self.assertEqual(self.entry.matches("800"), ["Ryzen 7 9800X3D"])  # anywhere
        self.assertEqual(self.entry.matches(""), [])

    def test_type_arrow_enter(self):
        self.entry.insert(0, "r")
        self.keys("y")  # typing opens the list
        self.assertIsNotNone(self.entry.popup)
        self.keys("Down", "Down", "Return")
        self.assertEqual(self.entry.get(), "Ryzen 7 9800X3D")
        self.assertIsNone(self.entry.popup)
        self.assertEqual(self.saved, [])  # Enter picked the suggestion, it didn't press Save
        self.keys("Return")
        self.assertEqual(self.saved, ["dialog saved"])

    def test_escape_closes_list_only(self):
        self.root.bind("<Escape>", lambda e: self.saved.append("closed"))
        self.entry.insert(0, "c")
        self.keys("o")
        self.assertIsNotNone(self.entry.popup)
        self.keys("Escape")
        self.assertIsNone(self.entry.popup)
        self.assertEqual(self.saved, [])
        self.assertEqual(self.entry.get(), "co")


if __name__ == "__main__":
    unittest.main()
