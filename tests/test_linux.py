"""Tests for the Linux version: scanning extras, dark mode, the menu entry and self-update.

Run:  python -m unittest discover -s tests -v
"""

import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pc_inventory as app  # noqa: E402
import pc_scan  # noqa: E402


def edid(code="DEL", name="DELL U2723QE", serial="5CX1234", year=2023):
    """A minimal 128-byte EDID block."""
    d = bytearray(128)
    d[0:8] = b"\x00\xff\xff\xff\xff\xff\xff\x00"
    maker = sum((ord(c) - 64) << shift for c, shift in zip(code, (10, 5, 0)))
    d[8], d[9] = maker >> 8, maker & 0xFF
    d[12:16] = (0x01010101).to_bytes(4, "little")  # the usual "no number" filler
    d[17] = year - 1990

    def descriptor(i, kind, text):
        d[i:i + 5] = bytes([0, 0, 0, kind, 0])
        d[i + 5:i + 18] = (text.encode() + b"\n").ljust(13, b" ")[:13]
    if name:
        descriptor(72, 0xFC, name)
    if serial:
        descriptor(90, 0xFF, serial)
    return bytes(d)


LSPCI = """00:02.0 "VGA compatible controller [0300]" "Intel Corporation [8086]" "Raptor Lake-S GT1 [UHD Graphics 770] [a780]" -r04 "Micro-Star International Co., Ltd. [MSI] [1462]" "Device [7d25]"
03:00.0 "VGA compatible controller [0300]" "Advanced Micro Devices, Inc. [AMD/ATI] [1002]" "Navi 32 [Radeon RX 7800 XT] [747e]" -rc8 "Sapphire Technology Limited [1da2]" "Device [e471]"
"""

DMIDECODE = """Handle 0x0001, DMI type 1, 27 bytes
System Information
	Manufacturer: Micro-Star International Co., Ltd.
	Product Name: MS-7D25
	Serial Number: Default string

Handle 0x0002, DMI type 2, 15 bytes
Base Board Information
	Manufacturer: Micro-Star International Co., Ltd.
	Product Name: PRO Z690-A DDR4(MS-7D25)
	Serial Number: 07D2511_L91E000123

Handle 0x0040, DMI type 17, 92 bytes
Memory Device
	Size: 16 GB
	Form Factor: DIMM
	Locator: DIMM A2
	Type: DDR4
	Speed: 3200 MT/s
	Manufacturer: Corsair
	Serial Number: 00000000
	Part Number: CMK32GX4M2E3200C16
"""

RAW = {"cpuinfo": "processor\t: 0\nvendor_id\t: GenuineIntel\nmodel name\t: 13th Gen Intel(R) Core(TM) i5-13600K\n"
                  "physical id\t: 0\ncpu cores\t: 14\n",
       "meminfo": "MemTotal:       32763456 kB\n",
       "os_release": 'PRETTY_NAME="Fedora Linux 41 (Workstation Edition)"\n',
       "dmi": {"board_vendor": "Micro-Star International Co., Ltd.", "board_name": "PRO Z690-A DDR4(MS-7D25)",
               "board_serial": "", "sys_vendor": "Micro-Star International Co., Ltd.", "product_name": "MS-7D25",
               "product_serial": ""},
       "lsblk": json.dumps({"blockdevices": []}), "lspci": LSPCI, "dmidecode": DMIDECODE,
       "amd_vram": {"0000:03:00.0": 17163091968},
       "edid": [["DP-1", edid().hex()], ["eDP-1", edid(name="").hex()], ["HDMI-A-1", "00ff"]]}


class Scan(unittest.TestCase):
    def setUp(self):
        self.computer, parts, self.warnings = pc_scan.parse_linux(RAW)
        self.p = {}
        for part in parts:
            self.p.setdefault(part["category"], []).append(part)

    def test_serials_from_dmidecode(self):
        self.assertEqual(self.p["Motherboard"][0]["serial"], "07D2511_L91E000123")
        self.assertEqual(self.computer["serial"], "")  # "Default string" is no serial
        self.assertEqual(self.p["RAM"][0]["model"], "CMK32GX4M2E3200C16")
        self.assertEqual(self.warnings, [])

    def test_amd_vram(self):
        amd = next(g for g in self.p["GPU"] if "7800" in g["name"])
        self.assertEqual((amd["manufacturer"], amd["extra"]["vram"]), ("Sapphire", "16 GB"))
        intel = next(g for g in self.p["GPU"] if g is not amd)
        self.assertNotIn("vram", intel["extra"])

    def test_monitors(self):
        monitor, = self.p["Monitor"]  # the laptop panel has no name, the bad EDID is ignored
        self.assertEqual((monitor["manufacturer"], monitor["name"], monitor["serial"]), ("Dell", "U2723QE", "5CX1234"))
        self.assertIn(["Connected to", "DP-1"], [list(o) for o in monitor["other"]])

    def test_parse_edid(self):
        info = pc_scan.parse_edid(edid(code="GSM", name="LG ULTRAGEAR", serial="", year=2021))
        self.assertEqual((info["code"], info["name"], info["serial"], info["year"]), ("GSM", "LG ULTRAGEAR", "", 2021))
        self.assertIsNone(pc_scan.parse_edid(b"\x00" * 128))

    def test_collect_reads_sysfs_safely(self):
        raw = pc_scan.collect_linux()  # whatever this machine has; must never raise
        self.assertIn("edid", raw)
        pc_scan.parse_linux(raw)

    def test_pkexec_only_for_dmidecode(self):
        calls = []

        def fake_run(cmd, timeout=90, **kw):
            calls.append(cmd)
            return DMIDECODE if cmd[0] == "pkexec" else ""
        with mock.patch.object(pc_scan, "_run", fake_run), mock.patch.object(pc_scan, "can_elevate", lambda: True), \
                mock.patch.object(pc_scan.shutil, "which", lambda name: f"/usr/sbin/{name}"):
            raw = pc_scan.collect_linux(elevate=True)
        elevated = [c for c in calls if c[0] == "pkexec"]
        self.assertEqual(len(elevated), 1)
        self.assertEqual(elevated[0][1], "/usr/sbin/dmidecode")
        self.assertIn("Memory Device", raw["dmidecode"])
        calls.clear()
        with mock.patch.object(pc_scan, "_run", fake_run), mock.patch.object(pc_scan, "can_elevate", lambda: True):
            pc_scan.collect_linux(elevate=False)
        self.assertFalse([c for c in calls if c[0] == "pkexec"])


class DarkMode(unittest.TestCase):
    def check(self, gsettings=None, kde=None):
        with tempfile.TemporaryDirectory() as d:
            if kde is not None:
                Path(d, "kdeglobals").write_text(kde)

            def run(cmd, **kw):
                return subprocess.CompletedProcess(cmd, 0, stdout=gsettings.get(cmd[-1], "") + "\n", stderr="")
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": d}), \
                    mock.patch.object(app.shutil, "which", lambda n: "/usr/bin/gsettings" if gsettings else None), \
                    mock.patch("subprocess.run", run):
                return app.linux_prefers_dark()

    def test_gnome(self):
        self.assertTrue(self.check({"color-scheme": "'prefer-dark'"}))
        self.assertFalse(self.check({"color-scheme": "'default'", "gtk-theme": "'Adwaita'"}))
        self.assertFalse(self.check({"color-scheme": "'prefer-light'", "gtk-theme": "'Yaru-dark'"}))

    def test_older_gtk(self):
        self.assertTrue(self.check({"color-scheme": "", "gtk-theme": "'Mint-Y-Dark-Aqua'"}))

    def test_kde(self):
        self.assertTrue(self.check(kde="[General]\nColorScheme=BreezeDark\n"))
        self.assertFalse(self.check(kde="[General]\nColorScheme=BreezeLight\n"))
        self.assertFalse(self.check())


class MenuEntry(unittest.TestCase):
    def test_install_and_refresh(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"XDG_DATA_HOME": d}), \
                mock.patch.object(app.sys, "frozen", True, create=True), \
                mock.patch.object(app.sys, "executable", "/opt/My Apps/PC-Parts-Inventory"):
            path = app.install_linux_menu_entry()
            text = path.read_text()
            self.assertIn('Exec="/opt/My Apps/PC-Parts-Inventory"\n', text)
            self.assertIn("StartupWMClass=pc-parts-inventory\n", text)
            self.assertTrue(Path(d, "icons/hicolor/256x256/apps/pc-parts-inventory.png").stat().st_size > 0)
            with mock.patch.object(app.sys, "executable", "/home/me/bin/PC-Parts-Inventory"):
                app.refresh_linux_menu_entry()  # the program moved: the menu follows it
                self.assertIn('Exec="/home/me/bin/PC-Parts-Inventory"\n', path.read_text())

    def test_refresh_does_nothing_without_entry(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"XDG_DATA_HOME": d}):
            app.refresh_linux_menu_entry()
            self.assertEqual(list(Path(d).iterdir()), [])


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux only")
class SelfUpdate(unittest.TestCase):
    def test_finds_linux_download(self):
        release = {"tag_name": "v99.0.0", "body": "", "html_url": "https://example.invalid/r", "assets": [
            {"name": "PC-Parts-Inventory.exe", "browser_download_url": "u-exe", "size": 1},
            {"name": "PC-Parts-Inventory-Linux-arm64.tar.gz", "browser_download_url": "u-arm", "size": 2},
            {"name": "PC-Parts-Inventory-Linux-x86_64.tar.gz", "browser_download_url": "u-x86", "size": 3}]}

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        for machine, url in (("x86_64", "u-x86"), ("aarch64", "u-arm")):
            with mock.patch.object(app, "_http_get", lambda *a, **k: Resp(json.dumps(release).encode())), \
                    mock.patch("platform.machine", lambda: machine):
                self.assertEqual(app.check_for_update()["url"], url)

    def test_swaps_binary_and_restarts(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            exe = d / "PC-Parts-Inventory"
            exe.write_text("#!/bin/sh\necho old\n")
            exe.chmod(0o755)
            marker = d / "restarted"
            new = f"#!/bin/sh\necho new > '{marker}'\n".encode()
            download = d / "dl"
            download.mkdir()
            info = tarfile.TarInfo("PC-Parts-Inventory")
            info.size, info.mode = len(new), 0o644  # even without the executable bit in the archive
            with tarfile.open(download / "update.tar.gz", "w:gz") as tar:
                tar.addfile(info, io.BytesIO(new))
            gone = subprocess.Popen(["true"])
            gone.wait()  # a process that has already quit, standing in for this app
            with mock.patch.object(app.sys, "executable", str(exe)), mock.patch.object(app.os, "getpid", lambda: gone.pid):
                app.install_update(download / "update.tar.gz")
            for _ in range(100):
                if marker.exists():
                    break
                time.sleep(0.05)
            self.assertEqual(marker.read_text(), "new\n")
            self.assertTrue(os.access(exe, os.X_OK))
            self.assertFalse(download.exists())  # cleaned up
            self.assertEqual(sorted(p.name for p in d.iterdir()), ["PC-Parts-Inventory", "restarted"])

    def test_bad_download(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            exe = d / "PC-Parts-Inventory"
            exe.write_text("old")
            (d / "dl").mkdir()
            with tarfile.open(d / "dl" / "update.tar.gz", "w:gz") as tar:
                tar.addfile(tarfile.TarInfo("something-else"), io.BytesIO(b""))
            with mock.patch.object(app.sys, "executable", str(exe)), self.assertRaises(app.UpdateError):
                app.install_update(d / "dl" / "update.tar.gz")
            self.assertEqual(exe.read_text(), "old")


if __name__ == "__main__":
    unittest.main()
