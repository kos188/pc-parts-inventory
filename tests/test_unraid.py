"""Tests for scanning an Unraid server: the scan script, its parsing, and the sync server's /api/scans.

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
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "server"))

import pc_inventory as app  # noqa: E402
import pc_scan  # noqa: E402
import sync_server  # noqa: E402

TOKEN = "test-token"
SCRIPT = ROOT / "server" / "scan_unraid.sh"
sync_server.Handler.log_message = lambda *a: None


def section(name, body):
    return f"\n#PCSCAN-SECTION {name}\n{body}\n"


LSBLK = {"blockdevices": [
    {"name": "sda", "model": "Cruzer Fit", "serial": "4C530001230517109582", "size": 32015679488, "rota": True,
     "tran": "usb", "type": "disk", "vendor": "SanDisk ", "rev": "1.00"},
    {"name": "sdb", "model": "WDC WD140EDGZ-11B2DA2", "serial": "9MGAAAAA", "size": 14000519643136, "rota": True,
     "tran": "sata", "type": "disk", "vendor": "ATA     ", "rev": "85.00A85"},
    {"name": "sdc", "model": "ST8000VN004-2M2101", "serial": "WSD0AAAA", "size": 8001563222016, "rota": True,
     "tran": "sas", "type": "disk", "vendor": "ATA     ", "rev": "SC60"},
    {"name": "sdd", "model": "ST8000VN004-2M2101", "serial": "WSD0BBBB", "size": 8001563222016, "rota": True,
     "tran": "sas", "type": "disk", "vendor": "ATA     ", "rev": "SC60"},
    {"name": "sde", "model": "Samsung SSD 870 EVO 1TB", "serial": "S6PTNX0T000000A", "size": 1000204886016,
     "rota": False, "tran": "sata", "type": "disk", "vendor": "ATA     ", "rev": "SVT02B6Q"},
    {"name": "nvme0n1", "model": "Samsung SSD 970 EVO Plus 1TB", "serial": "S4EWNX0R000000B", "size": 1000204886016,
     "rota": False, "tran": "nvme", "type": "disk", "vendor": None, "rev": "2B2QEXM7"},
    {"name": "loop0", "model": None, "serial": None, "size": 123, "rota": False, "tran": None, "type": "loop"},
]}

DISKS_INI = """["parity"]
idx="0"
name="parity"
device="sdb"
type="Parity"
["disk1"]
idx="1"
name="disk1"
device="sdc"
type="Data"
["disk2"]
idx="2"
name="disk2"
device="sdd"
type="Data"
["disk3"]
idx="3"
name="disk3"
device=""
type="Data"
["cache"]
idx="30"
name="cache"
device="nvme0n1"
type="Cache"
["flash"]
idx="54"
name="flash"
device="sda"
type="Flash"
"""

LSPCI = """00:00.0 "Host bridge [0600]" "Intel Corporation [8086]" "8th Gen Core Processor Host Bridge/DRAM Registers [3ec6]" -r0a "Super Micro Computer Inc [15d9]" "Device [1b0b]"
00:02.0 "Display controller [0380]" "Intel Corporation [8086]" "CoffeeLake-S GT2 [UHD Graphics P630] [3e96]" "Super Micro Computer Inc [15d9]" "Device [1b0b]"
01:00.0 "VGA compatible controller [0300]" "NVIDIA Corporation [10de]" "GP106GL [Quadro P2000] [1c30]" -ra1 "NVIDIA Corporation [10de]" "GP106GL [Quadro P2000] [11b3]"
02:00.0 "Serial Attached SCSI controller [0107]" "Broadcom / LSI [1000]" "SAS2308 PCI-Express Fusion-MPT SAS-2 [0086]" -r05 "Broadcom / LSI [1000]" "9207-8i SAS2.1 HBA [3020]"
03:00.0 "Ethernet controller [0200]" "Intel Corporation [8086]" "82599ES 10-Gigabit SFI/SFP+ Network Connection [10fb]" -r01 "Intel Corporation [8086]" "Ethernet Server Adapter X520-2 [0003]"
03:00.1 "Ethernet controller [0200]" "Intel Corporation [8086]" "82599ES 10-Gigabit SFI/SFP+ Network Connection [10fb]" -r01 "Intel Corporation [8086]" "Ethernet Server Adapter X520-2 [0003]"
05:00.0 "Ethernet controller [0200]" "Intel Corporation [8086]" "I210 Gigabit Network Connection [1533]" -r03 "Super Micro Computer Inc [15d9]" "Device [1533]"
06:00.0 "VGA compatible controller [0300]" "ASPEED Technology, Inc. [1a03]" "ASPEED Graphics Family [2000]" -r41 "Super Micro Computer Inc [15d9]" "Device [1b0b]"
"""

DMIDECODE = """Handle 0x0040, DMI type 17, 40 bytes
Memory Device
	Size: 32 GB
	Form Factor: DIMM
	Locator: DIMMA1
	Type: DDR4
	Speed: 2666 MT/s
	Manufacturer: Samsung
	Serial Number: 0000AAAA
	Part Number: M391A4G43MB1-CTD

Handle 0x0041, DMI type 17, 40 bytes
Memory Device
	Size: 32 GB
	Form Factor: DIMM
	Locator: DIMMB1
	Type: DDR4
	Speed: 2666 MT/s
	Manufacturer: Samsung
	Serial Number: 0000BBBB
	Part Number: M391A4G43MB1-CTD

Handle 0x0042, DMI type 17, 40 bytes
Memory Device
	Size: No Module Installed
	Locator: DIMMA2
"""

CPUINFO = "\n\n".join(f"""processor	: {i}
vendor_id	: GenuineIntel
model name	: Intel(R) Xeon(R) E-2278G CPU @ 3.40GHz
physical id	: 0
cpu cores	: 8""" for i in range(16))

UNRAID = ("#PCSCAN-RAW 1" + section("hostname", "Tower")
          + section("os_release", 'NAME=Slackware\nVERSION="15.0+"\nPRETTY_NAME="Slackware 15.0 x86_64"')
          + section("unraid_version", 'version="6.12.10"')
          + section("cpuinfo", CPUINFO) + section("meminfo", "MemTotal:       65681612 kB")
          + section("dmi.board_vendor", "Supermicro") + section("dmi.board_name", "X11SCH-F")
          + section("dmi.board_serial", "ZM000000000") + section("dmi.board_version", "1.02")
          + section("dmi.sys_vendor", "Supermicro") + section("dmi.product_name", "Super Server")
          + section("dmi.product_serial", "0123456789") + section("dmi.bios_version", "2.1")
          + section("lsblk", json.dumps(LSBLK)) + section("boot", "/dev/sda1")
          + section("lspci", LSPCI) + section("dmidecode", DMIDECODE) + section("disks_ini", DISKS_INI)
          + section("nvidia_smi", "Quadro P2000, 5120 MiB, 0324118000000, 00000000:01:00.0"))


def by_category(parts):
    out = {}
    for p in parts:
        out.setdefault(p["category"], []).append(p)
    return out


def other(p, label):
    return next((v for k, v, *_ in p["other"] if k == label), None)


class Parse(unittest.TestCase):
    def setUp(self):
        self.scan = pc_scan.scan_from_raw(UNRAID)
        self.p = by_category(self.scan["parts"])

    def test_computer(self):
        c = self.scan["computer"]
        self.assertEqual((c["os"], c["hostname"], c["maker"]), ("Unraid 6.12.10", "Tower", "Supermicro"))
        self.assertEqual(self.scan["format"], pc_scan.SCAN_FORMAT)
        self.assertEqual(self.scan["warnings"], [])

    def test_cpu_board_ram(self):
        cpu, = self.p["CPU"]
        self.assertEqual((cpu["name"], cpu["extra"]["cores"], cpu["extra"]["threads"]), ("Xeon E-2278G", 8, 16))
        self.assertEqual(self.p["Motherboard"][0]["name"], "X11SCH-F")
        ram, = self.p["RAM"]
        self.assertEqual((ram["quantity"], ram["extra"]["capacity"], ram["model"]), (2, "32 GB", "M391A4G43MB1-CTD"))

    def test_slots_and_flash(self):
        drives = {d["serial"]: d for d in self.p["Storage"]}
        self.assertEqual(len(drives), 6)  # not the loop device
        self.assertEqual(other(drives["9MGAAAAA"], "Unraid slot"), "Parity")
        self.assertEqual(other(drives["WSD0AAAA"], "Unraid slot"), "Array disk 1")
        self.assertEqual(other(drives["WSD0BBBB"], "Unraid slot"), "Array disk 2")
        self.assertEqual(other(drives["S4EWNX0R000000B"], "Unraid slot"), "Cache pool")
        self.assertIsNone(other(drives["S6PTNX0T000000A"], "Unraid slot"))  # unassigned
        flash = drives["4C530001230517109582"]
        self.assertIn("boot flash", other(flash, "Note"))
        self.assertEqual(flash["manufacturer"], "SanDisk")
        self.assertEqual(flash["extra"]["storage_type"], "USB / External")
        self.assertEqual(drives["9MGAAAAA"]["manufacturer"], "Western Digital")
        self.assertEqual(drives["WSD0AAAA"]["manufacturer"], "Seagate")
        self.assertEqual(other(drives["WSD0AAAA"], "Interface"), "SAS")

    def test_gpus(self):
        names = [g["name"] for g in self.p["GPU"]]
        self.assertEqual(len(names), 2, names)  # not the ASPEED management chip
        quadro = next(g for g in self.p["GPU"] if "P2000" in g["name"])
        self.assertEqual((quadro["extra"]["vram"], quadro["serial"]), ("5 GB", "0324118000000"))
        igpu = next(g for g in self.p["GPU"] if g is not quadro)
        self.assertEqual(igpu["extra"]["gpu_form_factor"], "Integrated")

    def test_cards(self):
        cards = {other(c, "Type"): c for c in self.p["Other"]}
        self.assertEqual(len(self.p["Other"]), 2)  # the X520's two ports are one card; onboard I210 left out
        hba = cards["Storage controller (HBA / RAID)"]
        self.assertEqual(hba["name"], "9207-8i SAS2.1 HBA")
        self.assertIn("SAS2308", other(hba, "Chip"))
        nic = cards["Network card"]
        self.assertEqual(nic["name"], "Ethernet Server Adapter X520-2")
        self.assertIn("10-Gigabit", other(nic, "Chip"))
        self.assertEqual(nic["manufacturer"], "Intel")

    def test_review_rows(self):
        drive = next(d for d in self.p["Storage"] if d["serial"] == "9MGAAAAA")
        data, error = app.reviewed_part("Storage", app.scan_rows(drive, app.DEFAULT_FIELDS), app.DEFAULT_FIELDS,
                                        app.DEFAULT_FIELDS)
        self.assertIsNone(error)
        self.assertIn("Unraid slot: Parity", data["specs"])

    def test_helpers(self):
        self.assertEqual(pc_scan.disk_of_partition("/dev/nvme0n1p1"), "nvme0n1")
        self.assertEqual(pc_scan.disk_of_partition("/dev/sdab1"), "sdab")
        self.assertEqual(pc_scan.unraid_slot_label("cache2", "Cache"), "Cache2 pool")
        self.assertEqual(pc_scan.unraid_slot_label("parity2", "Parity"), "Parity 2")
        with self.assertRaises(ValueError):
            pc_scan.parse_raw_bundle("hello")

    def test_raw_text_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "pcscan.txt"
            path.write_text(UNRAID.replace("\n", "\r\n") if os.name == "nt" else UNRAID)
            self.assertEqual(len(pc_scan.read_scan_file(path)["parts"]), len(self.scan["parts"]))


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class Script(unittest.TestCase):
    def test_runs_locally(self):
        out = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, timeout=120,
                             env={**os.environ, "PCSYNC_URL": ""})
        self.assertEqual(out.returncode, 0, out.stderr)
        raw = pc_scan.parse_raw_bundle(out.stdout)
        self.assertIn("cpuinfo", raw)
        self.assertIn("board_name", raw["dmi"])


class Server(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.server = sync_server.make_server("127.0.0.1", 0, self.tmp, TOKEN)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def call(self, method, path, body=None, token=TOKEN):
        req = urllib.request.Request(self.url + path, data=body, method=method)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def test_upload_list_fetch(self):
        status, body = self.call("POST", "/api/scans", UNRAID.encode())
        self.assertEqual(status, 200, body)
        sid = json.loads(body)["id"]
        scans = json.loads(self.call("GET", "/api/scans")[1])["scans"]
        self.assertEqual([(s["id"], s["host"]) for s in scans], [(sid, "Tower")])
        scan = json.loads(self.call("GET", f"/api/scans/{sid}")[1])
        self.assertEqual(scan["text"], UNRAID)

    def test_auth_and_validation(self):
        self.assertEqual(self.call("POST", "/api/scans", UNRAID.encode(), token="wrong")[0], 401)
        self.assertEqual(self.call("GET", "/api/scans", token="")[0], 401)
        self.assertEqual(self.call("GET", "/api/scan-script", token="")[0], 401)
        self.assertEqual(self.call("POST", "/api/scans", b"not a scan")[0], 400)
        self.assertEqual(self.call("GET", "/api/scans/../../sync.db")[0], 404)
        self.assertEqual(self.call("GET", "/api/scans/20260101T000000Z-abcdef")[0], 404)
        self.assertEqual(self.call("POST", "/api/builds", b"{}")[0], 404)

    def test_too_large(self):
        big = ("#PCSCAN-RAW 1\n" + "x" * (sync_server.MAX_BODY + 10)).encode()
        try:
            status = self.call("POST", "/api/scans", big)[0]
        except (ConnectionError, urllib.error.URLError):
            return  # the server may hang up before the whole body is sent: also a refusal
        self.assertEqual(status, 413)

    def test_keeps_recent(self):
        store = self.server.RequestHandlerClass.store
        for _ in range(sync_server.KEEP_SCANS + 5):
            store.add_scan(UNRAID)
        self.assertEqual(len(store.scans()), sync_server.KEEP_SCANS)

    def test_script_download(self):
        status, body = self.call("GET", "/api/scan-script")
        self.assertEqual(status, 200)
        self.assertEqual(body, SCRIPT.read_text())

    def test_health_api(self):
        client = app.SyncClient(":memory:", self.url, TOKEN)
        self.assertGreaterEqual(client.server_api(), 3)

    def test_command(self):
        client = app.SyncClient(":memory:", "http://tower:8765/", "a b'c")
        cmd = client.scan_command()
        self.assertTrue(cmd.startswith("curl -fsSL -H 'Authorization: Bearer a b'\"'\"'c' "), cmd)
        self.assertIn("http://tower:8765/api/scan-script | PCSYNC_URL=http://tower:8765 PCSYNC_TOKEN=", cmd)
        self.assertNotIn("Authorization", app.SyncClient(":memory:", "tower:8765", "").scan_command())

    @unittest.skipUnless(shutil.which("bash") and shutil.which("curl"), "needs bash and curl")
    def test_end_to_end(self):
        """The command the app shows, run for real: download the script, run it, send the scan back."""
        client = app.SyncClient(":memory:", self.url, TOKEN)
        env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}  # straight to localhost
        out = subprocess.run(["bash", "-c", client.scan_command()], capture_output=True, text=True, timeout=120,
                             env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("sent to the sync server", out.stdout)
        scans = client.scans()
        self.assertEqual(len(scans), 1)
        scan = client.fetch_scan(scans[0]["id"])
        self.assertTrue(scan["parts"])
        self.assertEqual(scan["scanned_at"], scans[0]["received_at"])


if __name__ == "__main__":
    unittest.main()
