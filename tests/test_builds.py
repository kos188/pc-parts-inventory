"""Tests for editing and deleting builds without their build page, the scan window's token box, and that no
personal names or addresses are in the files the app ships.

Run:  python -m unittest discover -s tests -v
"""

import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pc_inventory as app  # noqa: E402

HAS_DISPLAY = bool(os.environ.get("DISPLAY")) or sys.platform in ("win32", "darwin")


class ScanCommand(unittest.TestCase):
    def test_token_given_wins(self):
        client = app.SyncClient(":memory:", "http://myserver:8765", "saved")
        self.assertIn("Bearer saved", client.scan_command())
        cmd = client.scan_command("pasted")
        self.assertIn("Bearer pasted", cmd)
        self.assertIn("PCSYNC_TOKEN=pasted", cmd)
        self.assertNotIn("saved", cmd)
        self.assertNotIn("Authorization", client.scan_command(""))


class NothingPersonal(unittest.TestCase):
    """The app, the scan script and the README use made-up examples, not anyone's own machines."""

    def test_shipped_text(self):
        for name in ("pc_inventory.py", "pc_scan.py", "server/pcscan.sh", "server/sync_server.py", "README.md"):
            text = (ROOT / name).read_text(encoding="utf-8").lower()
            for word in ("pi400", "pi@", ">_ icon", "top right of its web", "tower:8765", "\\\\tower"):
                self.assertNotIn(word, text, f"{word!r} in {name}")
            self.assertFalse(re.search(r"\b[0-9a-f]{40,}\b", text), f"a token-like string in {name}")


@unittest.skipUnless(HAS_DISPLAY, "needs a display")
class BuildActions(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = app.Inventory(self.tmp / "a.db")
        patch = mock.patch.object(app.App, "_auto_update_check", lambda self: None)
        patch.start()
        self.addCleanup(patch.stop)
        self.app = app.App(self.db)
        self.app.withdraw()
        self.build = self.db.create_build("Old rig", "Desc", "", "Desktop")
        self.part = self.db.save({"category": "CPU", "name": "Ryzen", "quantity": 1, "price": 0,
                                  "build_id": self.build})
        self.app.data_changed()

    def tearDown(self):
        self.app.destroy()
        self.db.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def info(self, **changes):
        result = {"name": "Old rig", "description": "Desc", "notes": "", "kind": "Desktop", **changes}
        return mock.patch.object(app, "BuildInfoDialog", return_value=mock.Mock(result=result))

    def test_edit_from_main_window(self):
        self.app.build_var.set("Old rig")
        with self.info(name="Media server", kind="Server"):
            self.assertTrue(self.app.edit_build(self.build))
        b = self.db.get_build(self.build)
        self.assertEqual((b["name"], b["kind"]), ("Media server", "Server"))
        self.assertEqual(self.app.build_var.get(), "Media server")  # the filter follows the rename
        with mock.patch.object(app, "BuildInfoDialog", return_value=mock.Mock(result=None)):
            self.assertFalse(self.app.edit_build(self.build))  # cancelled

    def test_edit_name_taken(self):
        self.db.create_build("Other")
        with self.info(name="Other"), mock.patch.object(app.messagebox, "showerror") as err:
            self.assertFalse(self.app.edit_build(self.build))
        err.assert_called_once()
        self.assertEqual(self.db.get_build(self.build)["name"], "Old rig")

    def test_delete_keeps_parts(self):
        with mock.patch.object(app.messagebox, "askyesno", return_value=False) as ask:
            self.assertFalse(self.app.delete_build(self.build))
        self.assertIn("1 part(s) stay", ask.call_args[0][1])
        self.assertIsNotNone(self.db.get_build(self.build))
        with mock.patch.object(app.messagebox, "askyesno", return_value=True):
            self.assertTrue(self.app.delete_build(self.build))
        self.assertIsNone(self.db.get_build(self.build))
        self.assertIsNone(self.db.get(self.part)["build_id"])  # the part is still there, now spare

    def test_builds_window(self):
        self.app.manage_builds()
        win = self.app.builds_window
        self.app.manage_builds()
        self.assertIs(self.app.builds_window, win)  # one window, brought to the front
        self.assertEqual(win.tree.item(str(self.build), "values")[:3], ("Old rig", "Desktop", "1"))
        self.assertEqual(win.selected(), self.build)
        with self.info(name="Renamed"):
            win.edit()
        self.assertEqual(win.tree.item(str(self.build), "values")[0], "Renamed")
        win.open()
        self.assertIn(self.build, self.app.build_windows)
        with mock.patch.object(app.messagebox, "askyesno", return_value=True):
            win.delete()
        self.assertEqual(win.tree.get_children(), ())
        self.assertNotIn(self.build, self.app.build_windows)  # its page closed too
        self.assertEqual(str(win.needs_selection[0]["state"]), "disabled")
        self.assertIn("No builds yet", win.hint["text"])
        win.close()
        self.assertIsNone(self.app.builds_window)

    def test_build_page_uses_the_same_actions(self):
        self.app.open_build(self.build)
        page = self.app.build_windows[self.build]
        with mock.patch.object(self.app, "edit_build") as edit, mock.patch.object(self.app, "delete_build") as delete:
            page.edit_info()
            page.delete_build()
        edit.assert_called_once_with(self.build, parent=page)
        delete.assert_called_once_with(self.build, parent=page)

    def test_builds_menu(self):
        with mock.patch.object(self.app, "edit_build") as edit, mock.patch.object(self.app, "delete_build") as delete:
            self.app._fill_builds_menu()
            m = self.app.builds_menu
            labels = {m.entrycget(i, "label"): i for i in range(m.index("end") + 1) if m.type(i) != "separator"}
            self.assertIn("Manage Builds…", labels)
            for label, func in (("Edit Build", edit), ("Delete Build", delete)):
                sub = self.app.nametowidget(m.entrycget(labels[label], "menu"))
                self.assertEqual(sub.entrycget(0, "label"), "Old rig…")
                sub.invoke(0)
                func.assert_called_once_with(self.build)
        self.app._fill_builds_menu()  # filling it again replaces the submenus instead of piling them up
        self.assertEqual(len(m.winfo_children()), 2)


@unittest.skipUnless(HAS_DISPLAY, "needs a display")
class TokenBox(unittest.TestCase):
    TOKEN = "3c1a7e5d9b2f4c6a8e0d2b4f6a8c0e2d"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = app.Inventory(self.tmp / "a.db")
        self.db.set_setting("sync_url", "http://myserver:8765")
        self.db.set_setting("sync_token", self.TOKEN)
        self.root = app.tk.Tk()
        self.root.db = self.db
        for name in ("run", "refresh"):
            patch = mock.patch.object(app.RemoteScanDialog, name, lambda self, *a: None)
            patch.start()
            self.addCleanup(patch.stop)
        self.dialog = app.RemoteScanDialog(self.root)

    def tearDown(self):
        self.root.destroy()
        self.db.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def shown(self):
        return self.dialog.cmd.get("1.0", "end")

    def test_hidden_until_show(self):
        self.assertEqual(self.dialog.token.get(), self.TOKEN)  # from Sync Settings
        self.assertNotIn(self.TOKEN, self.shown())
        self.assertIn("Bearer ••••••••", self.shown())
        self.assertEqual(self.dialog.token_entry["show"], "•")
        self.dialog.show_token.set(True)
        self.dialog.update_command()
        self.assertIn(self.TOKEN, self.shown())
        self.assertEqual(self.dialog.token_entry["show"], "")

    def test_copy_and_save_use_the_box(self):
        self.dialog.token.set("pasted-token")
        self.assertIn("PCSYNC_TOKEN=••••••••", self.shown())
        self.dialog.copy()
        self.assertIn("Bearer pasted-token", self.root.clipboard_get())
        out = self.tmp / "pcscan.sh"
        with mock.patch.object(app.filedialog, "asksaveasfilename", return_value=str(out)), \
                mock.patch.object(app.messagebox, "showinfo"):
            self.dialog.save_script()
        self.assertIn("SYNC_TOKEN=pasted-token", out.read_text(encoding="utf-8"))
        self.dialog.token.set("")
        self.dialog.copy()
        self.assertNotIn("Authorization", self.root.clipboard_get())
        self.assertIn("without a token", self.dialog.status["text"])


if __name__ == "__main__":
    unittest.main()
