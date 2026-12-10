"""Tests for the database, build files and syncing between two computers through the sync server.

Run:  python -m unittest discover -s tests -v
"""

import base64
import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "server"))

import pc_inventory as app  # noqa: E402
import sync_server  # noqa: E402

TOKEN = "test-token"
sync_server.Handler.log_message = lambda *a: None  # keep test output readable


def part(name, category="CPU", **kw):
    return {"category": category, "manufacturer": kw.pop("manufacturer", "AMD"), "name": name,
            "model": "", "serial": "", "quantity": 1, "condition": "New", "status": "In Stock",
            "location": "", "price": kw.pop("price", 100.0), "purchase_date": "", "warranty_until": "",
            "specs": "", "notes": "", **kw}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.server = sync_server.make_server("127.0.0.1", 0, self.tmp / "server", TOKEN)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        for db in getattr(self, "_dbs", []):
            db.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def computer(self, name):
        db = app.Inventory(self.tmp / f"{name}.db")
        self._dbs = [*getattr(self, "_dbs", []), db]
        return db

    def sync(self, db, token=TOKEN):
        return app.SyncClient(db.path, self.url, token).run()

    @staticmethod
    def builds(db):
        return {b["name"]: [p["name"] for p in db.build_parts(b["id"])] for b in db.builds()}

    @staticmethod
    def count_parts(db):
        return db.conn.execute("SELECT COUNT(*) FROM parts").fetchone()[0]


class TestDatabase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_upgrades_v1_database(self):
        path = self.tmp / "old.db"
        c = sqlite3.connect(path)
        c.execute("""CREATE TABLE parts (id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT NOT NULL,
            manufacturer TEXT DEFAULT '', name TEXT NOT NULL, model TEXT DEFAULT '', serial TEXT DEFAULT '',
            quantity INTEGER NOT NULL DEFAULT 1, condition TEXT DEFAULT 'New', status TEXT DEFAULT 'In Stock',
            location TEXT DEFAULT '', price REAL, purchase_date TEXT DEFAULT '', warranty_until TEXT DEFAULT '',
            specs TEXT DEFAULT '', notes TEXT DEFAULT '', updated_at TEXT)""")
        c.execute("INSERT INTO parts (category, name) VALUES ('GPU', 'Old card')")
        c.commit()
        c.close()
        db = app.Inventory(path)
        r = db.search()[0]
        self.assertEqual(r["name"], "Old card")
        self.assertIsNone(r["build_id"])
        self.assertTrue(r["uid"])
        b = db.create_build("Rig")
        db.assign([r["id"]], b)
        self.assertEqual(db.get(r["id"])["status"], "Installed")
        db.conn.close()

    def test_build_file_roundtrip(self):
        db = app.Inventory(self.tmp / "a.db")
        b = db.create_build("Rig", "desc", "notes")
        db.save({**part("Ryzen"), "build_id": b})
        db.save({**part("Board", "Motherboard"), "build_id": b})
        f = self.tmp / "rig.pcbuild"
        db.export_build(b, f)
        data = db.read_build_file(f)
        new_id = db.import_build(data)
        self.assertEqual(db.get_build(new_id)["name"], "Rig (2)")
        self.assertEqual(len(db.build_parts(new_id)), 2)
        self.assertEqual(db.conn.execute("SELECT COUNT(DISTINCT uid) FROM parts").fetchone()[0], 4)
        with self.assertRaises(ValueError):
            f.write_text("{}")
            db.read_build_file(f)
        db.conn.close()


class TestSync(Base):
    def test_build_reaches_other_computer(self):
        a, b = self.computer("desktop"), self.computer("laptop")
        bid = a.create_build("Gaming Rig", "main PC", "")
        a.save({**part("Ryzen 7 7800X3D"), "build_id": bid})
        a.save({**part("RTX 4080", "GPU", manufacturer="NVIDIA"), "build_id": bid})
        a.save(part("Spare SSD", "Storage"))  # spare parts don't sync
        self.assertTrue(a.has_unsynced())
        self.assertEqual(self.sync(a)["sent"], 1)
        self.assertFalse(a.has_unsynced())
        self.assertEqual(self.sync(b)["received"], 1)
        self.assertEqual(self.builds(b), {"Gaming Rig": ["Ryzen 7 7800X3D", "RTX 4080"]})
        self.assertEqual(self.count_parts(b), 2)
        self.assertEqual({p["status"] for p in b.search()}, {"Installed"})
        # Nothing changed: another round sends and receives nothing.
        for d in (a, b):
            stats = self.sync(d)
            self.assertEqual((stats["sent"], stats["received"], stats["deleted"], stats["fields"]), (0, 0, 0, None))

    def test_edits_flow_both_ways_without_duplicates(self):
        a, b = self.computer("desktop"), self.computer("laptop")
        bid = a.create_build("Rig")
        cpu = a.save({**part("Ryzen"), "build_id": bid})
        a.save({**part("Board", "Motherboard"), "build_id": bid})
        self.sync(a)
        self.sync(b)
        # Laptop: rename the build, edit a part, add a new part.
        lb = b.build_by_name("Rig")
        b.update_build(lb["id"], "Rig v2", "upgraded", "")
        lcpu = next(p for p in b.build_parts(lb["id"]) if p["name"] == "Ryzen")
        b.save({**dict(lcpu), "price": 250.0, "build_id": lb["id"]}, lcpu["id"])
        b.save({**part("New RAM", "RAM"), "build_id": lb["id"]})
        self.sync(b)
        self.sync(a)
        self.assertEqual(self.builds(a), {"Rig v2": ["Ryzen", "Board", "New RAM"]})
        self.assertEqual(a.get(cpu)["price"], 250.0)
        self.assertEqual(self.count_parts(a), 3)
        self.assertEqual(a.get_build(bid)["description"], "upgraded")

    def test_removed_part_becomes_spare_and_deleted_build_disappears(self):
        a, b = self.computer("desktop"), self.computer("laptop")
        bid = a.create_build("Rig")
        gpu = a.save({**part("GPU", "GPU"), "build_id": bid})
        a.save({**part("CPU"), "build_id": bid})
        self.sync(a)
        self.sync(b)
        a.assign([gpu], None)
        self.sync(a)
        self.sync(b)
        self.assertEqual(self.builds(b), {"Rig": ["CPU"]})
        spare = b.search(build=app.F_NONE)
        self.assertEqual([(p["name"], p["status"]) for p in spare], [("GPU", "In Stock")])

        a.delete_build(bid)
        self.sync(a)
        self.assertEqual(self.sync(b)["deleted"], 1)
        self.assertEqual(self.builds(b), {})
        self.assertEqual(self.count_parts(b), 2)  # the parts stay, as spares
        # And it stays deleted.
        self.sync(a)
        self.sync(b)
        self.assertEqual(self.builds(a), {})

    def test_newest_edit_wins_conflict(self):
        a, b = self.computer("desktop"), self.computer("laptop")
        bid = a.create_build("Rig")
        self.sync(a)
        self.sync(b)
        lb = b.build_by_name("Rig")["id"]
        a.update_build(bid, "Rig", "desktop edit", "")
        b.update_build(lb, "Rig", "laptop edit", "")
        # Make the laptop's edit clearly newer.
        b.conn.execute("UPDATE builds SET updated_at = '2999-01-01T00:00:00+00:00' WHERE id = ?", (lb,))
        b.conn.commit()
        self.sync(a)
        self.sync(b)
        self.sync(a)
        self.assertEqual(a.get_build(bid)["description"], "laptop edit")
        self.assertEqual(b.get_build(lb)["description"], "laptop edit")

    def test_edit_after_remote_delete_keeps_build(self):
        a, b = self.computer("desktop"), self.computer("laptop")
        bid = a.create_build("Rig")
        self.sync(a)
        self.sync(b)
        a.delete_build(bid)
        self.sync(a)
        lb = b.build_by_name("Rig")["id"]
        b.update_build(lb, "Rig", "still using it", "")
        self.sync(b)
        self.sync(a)
        self.assertEqual(a.build_by_name("Rig")["description"], "still using it")

    def test_copied_database_pairs_up_instead_of_duplicating(self):
        # Same inventory.db copied to both computers *before* the uid upgrade.
        src = self.tmp / "orig.db"
        db = app.Inventory(src)
        bid = db.create_build("Rig")
        db.save({**part("CPU"), "build_id": bid})
        db.save({**part("Board", "Motherboard"), "build_id": bid})
        db.conn.execute("UPDATE builds SET uid = NULL, sync_rev = NULL")
        db.conn.execute("DROP INDEX builds_uid")
        db.conn.execute("UPDATE parts SET uid = NULL")
        db.conn.commit()
        db.conn.close()
        shutil.copy(src, self.tmp / "desktop.db")
        shutil.copy(src, self.tmp / "laptop.db")
        a, b = self.computer("desktop"), self.computer("laptop")
        self.assertNotEqual(a.build_by_name("Rig")["uid"], b.build_by_name("Rig")["uid"])
        self.sync(a)
        self.sync(b)
        self.sync(a)
        for d in (a, b):
            self.assertEqual(self.builds(d), {"Rig": ["CPU", "Board"]})
            self.assertEqual(self.count_parts(d), 2)
        self.assertEqual(a.build_by_name("Rig")["uid"], b.build_by_name("Rig")["uid"])

    def test_name_clash_with_unrelated_build(self):
        a, b = self.computer("desktop"), self.computer("laptop")
        a.create_build("Rig")
        self.sync(a)
        bb = b.create_build("Rig")
        b.save({**part("Different CPU"), "build_id": bb})
        b.conn.execute("UPDATE builds SET sync_rev = 5 WHERE id = ?", (bb,))  # pretend it synced elsewhere
        b.conn.commit()
        self.sync(b)
        self.assertEqual(sorted(self.builds(b)), ["Rig", "Rig (2)"])

    def test_wrong_token_and_bad_address(self):
        a = self.computer("desktop")
        with self.assertRaisesRegex(app.SyncError, "token"):
            self.sync(a, token="nope")
        with self.assertRaisesRegex(app.SyncError, "reach"):
            app.SyncClient(a.path, "http://127.0.0.1:1", TOKEN, timeout=2).run()
        self.assertEqual(app.SyncClient(a.path, self.url, TOKEN).check(), 0)


class TestRedirects(Base):
    """A reverse proxy in front of the server that answers every request with a redirect, like one that
    sends http:// to https://. Uploads (PUT) used to fail with "Server error 301"."""

    def redirector(self, target_base, code=301):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Redirect(BaseHTTPRequestHandler):
            def handle_any(self):
                self.send_response(code)
                self.send_header("Location", target_base + self.path)
                self.send_header("Content-Length", "0")
                self.end_headers()
            do_GET = do_PUT = do_POST = do_DELETE = handle_any

            def log_message(self, *a):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        return f"http://127.0.0.1:{server.server_address[1]}"

    def test_follows_redirect_for_uploads_and_remembers_it(self):
        a = self.computer("a")
        a.set_setting("sync_url", "placeholder")
        b = a.create_build("Desk")
        a.save(part("Ryzen", build_id=b))
        for code in (301, 308):
            old = self.redirector(self.url, code)
            client = app.SyncClient(a.path, old, TOKEN)
            client.run()
            self.assertEqual(client.moved_to, self.url)
        self.assertEqual(a.setting("sync_url"), self.url)  # the next sync goes straight to the new address
        other = self.computer("b")
        self.sync(other)
        self.assertEqual(self.builds(other), {"Desk": ["Ryzen"]})

    def test_refuses_redirect_to_another_server(self):
        port = self.server.server_address[1]
        old = self.redirector(f"http://localhost:{port}")  # a different host name: don't send it the token
        with self.assertRaises(app.SyncError) as ctx:
            app.SyncClient(self.computer("a").path, old, TOKEN).check()
        self.assertIn("different address", str(ctx.exception))


class TestServer(Base):
    def call(self, method, path, body=None, auth=f"Bearer {TOKEN}"):
        req = urllib.request.Request(self.url + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        if auth:
            req.add_header("Authorization", auth)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_auth(self):
        self.assertEqual(self.call("GET", "/api/health", auth=None)[0], 200)
        self.assertEqual(self.call("GET", "/api/builds", auth=None)[0], 401)
        self.assertEqual(self.call("GET", "/", auth=None)[0], 401)
        basic = "Basic " + base64.b64encode(f"me:{TOKEN}".encode()).decode()
        status, page = self.call("GET", "/", auth=basic)
        self.assertEqual(status, 200)
        self.assertIn(b"PC Parts Inventory Sync", page)

    def test_rejects_bad_builds_and_stale_revisions(self):
        doc = {"format": app.BUILD_FILE_FORMAT, "name": "X", "parts": []}
        self.assertEqual(self.call("PUT", "/api/builds/abcdefgh-1", {"build": {"nope": 1}})[0], 400)
        self.assertEqual(self.call("PUT", "/api/builds/abcdefgh-1", {"base_rev": None, "build": doc})[0], 200)
        self.assertEqual(self.call("PUT", "/api/builds/abcdefgh-1", {"base_rev": None, "build": doc})[0], 409)
        self.assertEqual(self.call("PUT", "/api/builds/abcdefgh-1", {"base_rev": 1, "build": doc})[0], 200)
        self.assertEqual(self.call("DELETE", "/api/builds/abcdefgh-1?base_rev=1")[0], 409)
        self.assertEqual(self.call("DELETE", "/api/builds/abcdefgh-1?base_rev=2")[0], 200)

    def test_pcbuild_files_mirror_and_open_in_app(self):
        a = self.computer("desktop")
        bid = a.create_build("My: Rig")
        a.save({**part("CPU"), "build_id": bid})
        self.sync(a)
        files_dir = self.tmp / "server" / "builds"
        files = list(files_dir.glob("*.pcbuild"))
        self.assertEqual([f.name for f in files], ["My_ Rig.pcbuild"])
        data = app.Inventory.read_build_file(files[0])  # the app can open the server's files
        self.assertEqual([p["name"] for p in data["parts"]], ["CPU"])
        uid = a.get_build(bid)["uid"]
        status, body = self.call("GET", f"/download/{uid}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["name"], "My: Rig")
        a.update_build(bid, "Renamed", "", "")
        self.sync(a)
        self.assertEqual([f.name for f in files_dir.glob("*.pcbuild")], ["Renamed.pcbuild"])
        a.delete_build(bid)
        self.sync(a)
        self.assertEqual(list(files_dir.glob("*.pcbuild")), [])


if __name__ == "__main__":
    unittest.main()
