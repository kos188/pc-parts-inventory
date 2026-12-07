"""Tests for the updater and the table column helpers.

Run:  python -m unittest discover -s tests -v
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pc_inventory as app  # noqa: E402


def fake_release(tag, assets):
    body = json.dumps({"tag_name": tag, "body": "Notes", "html_url": "https://example.invalid/rel",
                       "assets": [{"name": n, "browser_download_url": f"https://example.invalid/{n}", "size": 3}
                                  for n in assets]}).encode()
    resp = mock.MagicMock()
    resp.__enter__.return_value.read.return_value = body
    return resp


class TestUpdateCheck(unittest.TestCase):
    def test_version_compare(self):
        v = app._version_tuple
        self.assertGreater(v("v1.10.0"), v("1.9.9"))
        self.assertEqual(v("v1.2"), (1, 2, 0))

    def check(self, tag, platform):
        assets = ["PC-Parts-Inventory.exe", "PC-Parts-Inventory-macOS.zip"]
        with mock.patch.object(app, "_http_get", return_value=fake_release(tag, assets)), \
                mock.patch.object(app, "IS_WIN", platform == "win"), mock.patch.object(app, "IS_MAC", platform == "mac"):
            return app.check_for_update()

    def test_picks_the_right_download(self):
        self.assertIsNone(self.check(f"v{app.APP_VERSION}", "win"))
        self.assertIsNone(self.check("v0.9", "win"))
        win = self.check("v99.0.0", "win")
        self.assertEqual(win["version"], "99.0.0")
        self.assertTrue(win["url"].endswith(".exe"))
        self.assertTrue(self.check("v99.0.0", "mac")["url"].endswith("macOS.zip"))
        self.assertIsNone(self.check("v99.0.0", "linux")["url"])

    def test_private_or_missing_repo(self):
        err = app.urllib.error.HTTPError("u", 404, "Not Found", {}, io.BytesIO(b""))
        with mock.patch.object(app, "_http_get", side_effect=err):
            with self.assertRaisesRegex(app.UpdateError, "public"):
                app.check_for_update()


class TestUpdateInstall(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def serve(self, payload):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *a):
                pass
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/file"

    def test_download_with_progress(self):
        url = self.serve(b"x" * 600_000)
        seen = []
        with mock.patch.object(app, "IS_WIN", False):
            path = app.download_update({"url": url, "size": 600_000}, lambda d, t: seen.append((d, t)))
        self.assertEqual(path.stat().st_size, 600_000)
        self.assertEqual(seen[-1], (600_000, 600_000))
        shutil.rmtree(path.parent)

    @unittest.skipUnless(shutil.which("sh"), "needs a POSIX shell")
    def test_macos_install_swaps_the_app(self):
        apps = self.tmp / "Applications"
        old = apps / "PC Parts Inventory.app" / "Contents" / "MacOS"
        old.mkdir(parents=True)
        (old / "PC Parts Inventory").write_text("old")
        # What the release zip contains.
        zpath = self.tmp / "dl" / "update.zip"
        zpath.parent.mkdir()
        with zipfile.ZipFile(zpath, "w") as z:
            z.writestr("PC Parts Inventory.app/Contents/MacOS/PC Parts Inventory", "new")

        real_run, real_popen = subprocess.run, subprocess.Popen

        def fake_run(cmd, **kw):  # stand-in for macOS's ditto
            if cmd[0] == "ditto":
                zipfile.ZipFile(cmd[3]).extractall(cmd[4])
                return subprocess.CompletedProcess(cmd, 0)
            return real_run(cmd, **kw)

        def run_now(cmd, **kw):  # run the helper script right away (the app "has quit")
            real_popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).wait(timeout=20)
            return mock.MagicMock()

        with mock.patch.object(app, "IS_MAC", True), mock.patch.object(app, "IS_WIN", False), \
                mock.patch.object(sys, "executable", str(old / "PC Parts Inventory")), \
                mock.patch.object(os, "getpid", return_value=2 ** 22 + 7), \
                mock.patch("subprocess.run", fake_run), mock.patch("subprocess.Popen", run_now):
            app.install_update(zpath)
        self.assertEqual((old / "PC Parts Inventory").read_text(), "new")
        self.assertFalse((apps / "PC Parts Inventory.app.old").exists())
        self.assertFalse(zpath.parent.exists())  # cleaned up its download folder


@unittest.skipUnless(os.environ.get("DISPLAY") or sys.platform in ("win32", "darwin"), "needs a display")
class TestColumns(unittest.TestCase):
    def test_fit_and_header_double_click(self):
        root = app.tk.Tk()
        self.addCleanup(root.destroy)
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        db = app.Inventory(tmp / "x.db")
        self.addCleanup(db.conn.close)
        frame, tree = app.make_tree(root, app.MAIN_COLUMNS, layout=(db, "columns_main"))
        frame.pack()
        long_name = "Ryzen 7 9800X3D 8-Core, 16-Thread Desktop Processor"
        tree.insert("", "end", iid="1", values=[1, "CPU", "AMD", long_name])
        edited = []
        tree.bind("<Double-1>", lambda e: edited.append(1))
        root.update()
        tree.column("name", width=60)
        edge = sum(tree.column(c, "width") for c in ["id", "category", "manufacturer", "name"])
        event = type("E", (), {"widget": tree, "x": edge, "y": 6})()
        with mock.patch.object(tree, "identify_region", return_value="separator"):
            self.assertEqual(app._tree_double_click(event), "break")
        body = app._tree_font("Treeview", "TkDefaultFont")
        self.assertGreaterEqual(tree.column("name", "width"), body.measure(long_name))
        self.assertEqual(json.loads(db.setting("columns_main"))["name"], tree.column("name", "width"))
        # Double-clicking a heading must not trigger the table's own double-click (edit part).
        with mock.patch.object(tree, "identify_region", return_value="heading"):
            self.assertEqual(app._tree_double_click(type("E", (), {"widget": tree, "x": 15, "y": 6})()), "break")
        with mock.patch.object(tree, "identify_region", return_value="cell"):
            self.assertIsNone(app._tree_double_click(type("E", (), {"widget": tree, "x": 15, "y": 30})()))


if __name__ == "__main__":
    unittest.main()
