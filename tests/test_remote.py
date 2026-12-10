"""Tests for scanning other computers (Raspberry Pi and other boards, over SSH) and for build types.

Run:  python -m unittest discover -s tests -v
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "tests"))

import pc_inventory as app  # noqa: E402
import pc_scan  # noqa: E402
import sync_server  # noqa: E402
from test_linux import edid  # noqa: E402

TOKEN = "pi-token"
SCRIPT = ROOT / "server" / "pcscan.sh"
sync_server.Handler.log_message = lambda *a: None


def section(name, body):
    return f"\n#PCSCAN-SECTION {name}\n{body}\n"


def bundle(**sections):
    return "#PCSCAN-RAW 1" + "".join(section(k.replace("__", "."), v) for k, v in sections.items())


PI_CPUINFO = "\n\n".join(f"""processor\t: {i}
BogoMIPS\t: 108.00
Features\t: fp asimd evtstrm crc32 cpuid
CPU implementer\t: 0x41
CPU architecture: 8
CPU variant\t: 0x0
CPU part\t: 0xd08
CPU revision\t: 3""" for i in range(4)) + """

Revision\t: c03130
Serial\t\t: 100000002d1a3c4e
Model\t\t: Raspberry Pi 400 Rev 1.0
"""

PI400 = bundle(
    hostname="raspberrypi", build_type="", build_name="",
    os_release='PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"',
    cpuinfo=PI_CPUINFO,
    lscpu="Architecture: aarch64\nVendor ID: ARM\nModel name: Cortex-A72\nCPU max MHz: 1800.0000\n",
    meminfo="MemTotal:        3884000 kB",
    device_tree_model="Raspberry Pi 400 Rev 1.0", device_tree_compatible="raspberrypi,400\nbrcm,bcm2711",
    device_tree_serial="100000002d1a3c4e",
    dmi__board_name="", dmi__chassis_type="",
    lsblk=json.dumps({"blockdevices": [
        {"name": "mmcblk0", "model": None, "serial": None, "size": 63864569856, "rota": False, "tran": None,
         "type": "disk", "vendor": None, "rev": None},
        {"name": "sda", "model": "Extreme SSD", "serial": "3233", "size": 1000204886016, "rota": False,
         "tran": "usb", "type": "disk", "vendor": "SanDisk", "rev": "1012"}]}),
    mmc="mmcblk0|SD|0x000003|0x5344|SN64G|0x9a3b2c1d|11/2022",
    boot="/dev/mmcblk0p1", lspci="", dmidecode="", disks_ini="", nvidia_smi="", amd_vram="",
    edid=f"HDMI-A-1 {edid(code='SAM', name='LS24C33xG', serial='H4ZT').hex()}")


def by_category(parts):
    out = {}
    for p in parts:
        out.setdefault(p["category"], []).append(p)
    return out


def other(p, label):
    return next((v for k, v, *_ in p["other"] if k == label), None)


class RaspberryPi(unittest.TestCase):
    def setUp(self):
        self.scan = pc_scan.scan_from_raw(PI400)
        self.p = by_category(self.scan["parts"])

    def test_computer(self):
        c = self.scan["computer"]
        self.assertEqual((c["maker"], c["model"], c["type"], c["hostname"]),
                         ("Raspberry Pi", "Raspberry Pi 400 Rev 1.0", "Single-board computer", "raspberrypi"))
        self.assertEqual(c["serial"], "100000002d1a3c4e")
        self.assertEqual(self.scan["warnings"], [])  # no "run as root": there are no RAM sticks to read

    def test_cpu(self):
        cpu, = self.p["CPU"]
        self.assertEqual((cpu["manufacturer"], cpu["name"]), ("Broadcom", "BCM2711"))
        self.assertEqual((cpu["extra"]["cores"], cpu["extra"]["threads"], cpu["extra"]["boost_clock"]), (4, 4, 1.8))
        self.assertEqual(other(cpu, "Cores"), "4× Cortex-A72")

    def test_board(self):
        board, = self.p["Motherboard"]
        self.assertEqual((board["manufacturer"], board["name"], board["serial"]),
                         ("Raspberry Pi", "400", "100000002d1a3c4e"))
        self.assertEqual(board["extra"]["chipset"], "BCM2711")
        self.assertEqual(other(board, "Revision"), "1.0")

    def test_ram(self):
        ram, = self.p["RAM"]
        self.assertEqual((ram["name"], ram["extra"]["capacity"], ram["extra"]["ram_module"]),
                         ("4 GB LPDDR4", "4 GB", "Soldered"))

    def test_storage(self):
        sd = next(d for d in self.p["Storage"] if d["extra"]["storage_type"] == "SD card")
        self.assertEqual((sd["manufacturer"], sd["model"], sd["serial"]), ("SanDisk", "SN64G", "0x9a3b2c1d"))
        self.assertEqual(sd["extra"]["capacity"], "64 GB")
        self.assertEqual(other(sd, "Note"), "Boot drive")
        usb = next(d for d in self.p["Storage"] if d is not sd)
        self.assertEqual((usb["manufacturer"], usb["extra"]["storage_type"]), ("SanDisk", "USB / External"))

    def test_monitor(self):
        monitor, = self.p["Monitor"]
        self.assertEqual((monitor["manufacturer"], monitor["name"]), ("Samsung", "LS24C33xG"))

    def test_script_settings_win(self):
        scan = pc_scan.scan_from_raw(PI400.replace("build_type\n", "build_type\nserver")
                                     .replace("build_name\n", "build_name\nLiving room Pi"))
        self.assertEqual((scan["computer"]["type"], scan["computer"]["build_name"]), ("Server", "Living room Pi"))

    def test_review_and_core_parts(self):
        rows = []
        for p in self.scan["parts"]:
            data, error = app.reviewed_part(p["category"], app.scan_rows(p, app.DEFAULT_FIELDS),
                                            app.DEFAULT_FIELDS, app.DEFAULT_FIELDS)
            self.assertIsNone(error, p)
            rows.append({**data, "price": 0})
        self.assertEqual(app.build_summary(rows, "Single-board computer")[2], ["PSU"])
        self.assertIn("CPU Cooler", app.build_summary(rows, "Desktop")[2])


class OtherBoards(unittest.TestCase):
    def test_pi3_32bit(self):
        cpuinfo = "\n\n".join(f"processor\t: {i}\nmodel name\t: ARMv7 Processor rev 4 (v7l)\nCPU part\t: 0xd03"
                              for i in range(4)) + "\n\nHardware\t: BCM2835\nRevision\t: a02082\nSerial\t\t: 00000000ab12cd34\n"
        scan = pc_scan.scan_from_raw(bundle(
            hostname="pi3", cpuinfo=cpuinfo, meminfo="MemTotal: 948304 kB",
            device_tree_model="Raspberry Pi 3 Model B Rev 1.2", device_tree_compatible="raspberrypi,3-model-b\nbrcm,bcm2837"))
        p = by_category(scan["parts"])
        self.assertEqual((p["CPU"][0]["name"], other(p["CPU"][0], "Cores")), ("BCM2837", "4× Cortex-A53"))
        self.assertEqual(p["Motherboard"][0]["name"], "3 Model B")
        self.assertEqual(p["Motherboard"][0]["serial"], "ab12cd34")
        self.assertEqual(p["RAM"][0]["name"], "1 GB LPDDR2")

    def test_rockchip_big_little(self):
        cpuinfo = "\n\n".join(f"processor\t: {i}\nCPU implementer\t: 0x41\nCPU part\t: {'0xd05' if i < 4 else '0xd0b'}"
                              for i in range(8))
        scan = pc_scan.scan_from_raw(bundle(
            hostname="rock5", cpuinfo=cpuinfo, meminfo="MemTotal: 16173052 kB",
            device_tree_model="Radxa ROCK 5B", device_tree_compatible="radxa,rock-5b\nrockchip,rk3588",
            mmc="mmcblk1|MMC|0x000015|0x0100|AJTD4R|0x12345678|05/2023",
            lsblk=json.dumps({"blockdevices": [{"name": "mmcblk1", "size": 62537072640, "type": "disk"},
                                               {"name": "mmcblk1boot0", "size": 4194304, "type": "disk"}]})))
        p = by_category(scan["parts"])
        cpu = p["CPU"][0]
        self.assertEqual((cpu["manufacturer"], cpu["name"], cpu["extra"]["cores"]), ("Rockchip", "RK3588", 8))
        self.assertEqual(other(cpu, "Cores"), "4× Cortex-A55 + 4× Cortex-A76")
        self.assertEqual((p["Motherboard"][0]["manufacturer"], p["Motherboard"][0]["name"]), ("Radxa", "ROCK 5B"))
        self.assertEqual(p["RAM"][0]["extra"]["capacity"], "16 GB")
        emmc, = p["Storage"]  # the eMMC's boot partitions aren't drives
        self.assertEqual((emmc["manufacturer"], emmc["extra"]["storage_type"]), ("Samsung", "eMMC"))
        self.assertEqual(scan["computer"]["type"], "Single-board computer")


class BuildTypes(unittest.TestCase):
    def test_words(self):
        self.assertEqual([pc_scan.build_type(w) for w in ("sbc", "Mini PC", "mini-pc", "LAPTOP", "nas", "toaster", "")],
                         ["Single-board computer", "Mini PC", "Mini PC", "Laptop", "NAS", "", ""])

    def test_chassis(self):
        self.assertEqual([pc_scan.chassis_build_type(c) for c in (3, "10", 23, 35, 2, None)],
                         ["Desktop", "Laptop", "Server", "Mini PC", "", ""])
        self.assertEqual([pc_scan.mac_build_type(m) for m in ("MacBook Pro", "Mac mini", "iMac", "Mac Studio")],
                         ["Laptop", "Mini PC", "Desktop", "Desktop"])

    def test_linux_detection(self):
        laptop = {"dmi": {"board_name": "X", "chassis_type": "10"}}
        self.assertEqual(pc_scan.parse_linux(laptop)[0]["type"], "Laptop")
        battery = {"dmi": {"board_name": "X", "chassis_type": "2"}, "power_supply": "AC\nBAT0"}
        self.assertEqual(pc_scan.parse_linux(battery)[0]["type"], "Laptop")
        unraid = {"dmi": {"board_name": "X"}, "unraid_version": 'version="7.0.1"'}
        self.assertEqual(pc_scan.parse_linux(unraid)[0]["type"], "NAS")

    def test_windows_chassis(self):
        computer, _ = pc_scan.parse_windows({"chassis": [{"ChassisTypes": [10]}], "system": [{"PCSystemType": 2}]})
        self.assertEqual(computer["type"], "Laptop")
        computer, _ = pc_scan.parse_windows({"system": [{"PCSystemType": 4}]})
        self.assertEqual(computer["type"], "Server")


class Database(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = app.Inventory(self.tmp / "a.db")

    def tearDown(self):
        self.db.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_create_update_files(self):
        b = self.db.create_build("Pi 400", kind="Single-board computer")
        self.assertEqual(self.db.get_build(b)["kind"], "Single-board computer")
        self.db.update_build(b, "Pi 400", "", "")  # no type given: kept
        self.assertEqual(self.db.get_build(b)["kind"], "Single-board computer")
        self.db.update_build(b, "Pi 400", "", "", "laptop")
        self.assertEqual(self.db.get_build(b)["kind"], "Laptop")
        self.assertEqual(self.db.sync_doc(b)["type"], "Laptop")
        self.db.export_build(b, self.tmp / "pi.pcbuild")
        copy = self.db.import_build(self.db.read_build_file(self.tmp / "pi.pcbuild"))
        self.assertEqual(self.db.get_build(copy)["kind"], "Laptop")

    def test_old_builds_are_desktops(self):
        b = self.db.create_build("Old")
        self.assertEqual(self.db.get_build(b)["kind"], "Desktop")
        self.assertEqual(app.build_kind(""), "Desktop")

    def test_sync_keeps_type_from_older_apps(self):
        b = self.db.create_build("NAS box", kind="NAS")
        uid = self.db.get_build(b)["uid"]
        doc = self.db.sync_doc(b)
        del doc["type"]  # what an app from before build types sends back
        self.db.apply_remote_build(uid, doc, 2, "2026-12-10T00:00:00+00:00")
        self.assertEqual(self.db.get_build(b)["kind"], "NAS")
        doc["type"] = "Server"
        self.db.apply_remote_build(uid, doc, 3, "2026-12-10T00:00:01+00:00")
        self.assertEqual(self.db.get_build(b)["kind"], "Server")
        self.db.apply_remote_build("new-uid", {"name": "From afar", "type": "sbc", "parts": []}, 1, "")
        self.assertEqual(self.db.build_by_uid("new-uid")["kind"], "Single-board computer")

    def test_scan_creates_typed_build(self):
        build_id, _ = self.db.add_scanned([], "raspberrypi", kind="Single-board computer")
        self.assertEqual(self.db.get_build(build_id)["kind"], "Single-board computer")

    def test_core_parts_by_type(self):
        rows = [{"category": c, "quantity": 1, "price": 0} for c in ("Motherboard", "Storage")]
        self.assertEqual(app.build_summary(rows, "Single-board computer")[2], ["PSU"])
        self.assertEqual(app.build_summary(rows, "Laptop")[2], ["CPU", "RAM"])
        self.assertEqual(app.build_summary(rows, "Other")[2], [])
        self.assertEqual(len(app.build_summary(rows, "")[2]), 5)  # desktop


@unittest.skipUnless(shutil.which("bash") and shutil.which("curl"), "needs bash and curl")
class Script(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.server = sync_server.make_server("127.0.0.1", 0, self.tmp / "server", TOKEN)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.client = app.SyncClient(":memory:", self.url, TOKEN)
        self.env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_script(self, args=(), stdin=None):
        return subprocess.run(["bash", *args], input=stdin, capture_output=True, text=True, timeout=120,
                              env=self.env, cwd=self.tmp)

    def test_saved_script_has_settings(self):
        text = app.scan_script(self.url, "it's secret")
        self.assertIn(f"\nSYNC_URL={self.url}      # your sync server", text)
        self.assertIn("\nSYNC_TOKEN='it'\"'\"'s secret'", text)
        self.assertIn('\nBUILD_TYPE=""', text)
        self.assertEqual(app.scan_script(), SCRIPT.read_text())

    def test_saved_script_sends_scan(self):
        path = self.tmp / "pcscan.sh"
        path.write_text(app.scan_script(self.url, TOKEN).replace('BUILD_TYPE=""', 'BUILD_TYPE="sbc"', 1))
        out = self.run_script([str(path)])
        self.assertEqual(out.returncode, 0, out.stderr)
        scans = self.client.scans()
        self.assertEqual(len(scans), 1)
        self.assertEqual(self.client.fetch_scan(scans[0]["id"])["computer"]["type"], "Single-board computer")

    def test_over_ssh_style_stdin_with_options(self):
        """ssh user@host 'bash -s -- --url … --token … --type … --name …' < pcscan.sh"""
        out = self.run_script(["-s", "--", "--url", self.url.replace("http://", ""), "--token", TOKEN,
                               "--type", "mini-pc", "--name", "Living room box"], stdin=SCRIPT.read_text())
        self.assertEqual(out.returncode, 0, out.stderr)
        scan = self.client.fetch_scan(self.client.scans()[0]["id"])
        self.assertEqual((scan["computer"]["type"], scan["computer"]["build_name"]), ("Mini PC", "Living room box"))

    def test_print_and_bad_options(self):
        out = self.run_script([str(SCRIPT), "--url", self.url, "--print"])
        self.assertTrue(out.stdout.startswith("#PCSCAN-RAW"))
        self.assertEqual(self.client.scans(), [])  # --print doesn't send
        self.assertEqual(self.run_script([str(SCRIPT), "--type", "toaster"]).returncode, 2)
        self.assertEqual(self.run_script([str(SCRIPT), "--frobnicate"]).returncode, 2)

    def test_bad_token(self):
        out = self.run_script([str(SCRIPT), "--url", self.url, "--token", "wrong"])
        self.assertEqual(out.returncode, 1)
        self.assertIn("Couldn't send", out.stderr)

    def test_old_app_command_still_works(self):
        out = subprocess.run(["bash", "-c", self.client.scan_command()], capture_output=True, text=True,
                             timeout=120, env=self.env)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(len(self.client.scans()), 1)


if __name__ == "__main__":
    unittest.main()
