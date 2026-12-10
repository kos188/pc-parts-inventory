"""Scan This PC: the parsers (with sample Windows / macOS / Linux output), review rules and saving."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pc_scan
from pc_inventory import DEFAULT_FIELDS, Inventory, reviewed_part, scan_row_is_field, scan_rows


def by_category(parts):
    out = {}
    for p in parts:
        out.setdefault(p["category"], []).append(p)
    return out


# What the PowerShell script returns on a typical gaming PC (trimmed). One CPU comes back as an object, not a list.
WINDOWS = {
    "system": {"Manufacturer": "To Be Filled By O.E.M.", "Model": "To Be Filled By O.E.M."},
    "os": {"Caption": "Microsoft Windows 11 Pro", "Version": "10.0.26100"},
    "bios": {"SerialNumber": "Default string", "SMBIOSBIOSVersion": "2613"},
    "cpu": {"Name": "AMD Ryzen 7 7800X3D 8-Core Processor           ", "Manufacturer": "AuthenticAMD",
            "NumberOfCores": 8, "NumberOfLogicalProcessors": 16, "MaxClockSpeed": 4201, "SocketDesignation": "AM5"},
    "board": {"Manufacturer": "ASUSTeK COMPUTER INC.", "Product": "ROG STRIX B650E-F GAMING WIFI",
              "SerialNumber": "230912345600123", "Version": "Rev 1.xx"},
    "memory": {"value": [  # PowerShell 5.1's wrapped list
        {"Manufacturer": "G Skill Intl", "PartNumber": "F5-6000J3038F16G    ", "SerialNumber": "00000000",
         "Capacity": 17179869184, "Speed": 6000, "ConfiguredClockSpeed": 6000, "SMBIOSMemoryType": 34, "FormFactor": 8},
        {"Manufacturer": "G Skill Intl", "PartNumber": "F5-6000J3038F16G    ", "SerialNumber": "00000000",
         "Capacity": 17179869184, "Speed": 6000, "ConfiguredClockSpeed": 6000, "SMBIOSMemoryType": 34, "FormFactor": 8},
    ], "Count": 2},
    "gpu": [
        {"Name": "NVIDIA GeForce RTX 4070", "AdapterCompatibility": "NVIDIA", "AdapterRAM": 4293918720,
         "PNPDeviceID": "PCI\\VEN_10DE&DEV_2786&SUBSYS_88EE1043&REV_A1\\4&1234", "DriverVersion": "32.0.15.6094"},
        {"Name": "AMD Radeon(TM) Graphics", "AdapterCompatibility": "Advanced Micro Devices, Inc.",
         "AdapterRAM": 536870912, "PNPDeviceID": "PCI\\VEN_1002&DEV_164E&SUBSYS_88771043&REV_C1\\4&5678"},
        {"Name": "Microsoft Basic Display Adapter", "AdapterCompatibility": "(Standard display types)"},
        {"Name": "Parsec Virtual Display Adapter", "AdapterCompatibility": "Parsec Cloud, Inc."},
    ],
    "vram": [{"DriverDesc": "NVIDIA GeForce RTX 4070", "Bytes": 12884901888}],
    "disks": [
        {"FriendlyName": "Samsung SSD 990 PRO 2TB", "Model": "Samsung SSD 990 PRO 2TB",
         "SerialNumber": "S73WNJ0W123456X", "Size": 2000398934016, "MediaType": 4, "BusType": 17,
         "FirmwareVersion": "4B2QJXD7"},
        {"FriendlyName": "ST4000DM004-2U9104", "Model": "ST4000DM004-2U9104", "SerialNumber": "ZFN1ABCD",
         "Size": 4000787030016, "MediaType": 3, "BusType": 11},
        {"FriendlyName": "Msft Virtual Disk", "Model": "Virtual Disk", "Size": 1073741824, "BusType": 15},
    ],
    "monitors": [
        {"ManufacturerName": [71, 83, 77, 0, 0], "UserFriendlyName": [76, 71, 32, 85, 76, 84, 82, 65, 71, 69, 65, 82, 0],
         "SerialNumberID": [49, 48, 52, 78, 84, 70, 65, 49, 50, 51, 52, 53, 0], "YearOfManufacture": 2021},
        {"ManufacturerName": [66, 79, 69, 0], "UserFriendlyName": [0, 0], "SerialNumberID": [48]},
    ],
}

MAC_APPLE_SILICON = {
    "SPHardwareDataType": [{"machine_name": "MacBook Air", "machine_model": "Mac14,2", "chip_type": "Apple M2",
                            "number_processors": "proc 8:4:4", "physical_memory": "16 GB",
                            "serial_number": "C02XYZ123ABC"}],
    "SPSoftwareDataType": [{"os_version": "macOS 15.2 (24C101)"}],
    "SPDisplaysDataType": [{"_name": "Apple M2", "sppci_model": "Apple M2", "sppci_cores": "10",
                            "spdisplays_vendor": "sppci_vendor_Apple", "spdisplays_ndrvs": [
                                {"_name": "Color LCD", "spdisplays_connection_type": "spdisplays_internal"},
                                {"_name": "DELL U2723QE", "_spdisplays_display-serial-number": "5ABC123",
                                 "_spdisplays_resolution": "3840 x 2160"}]}],
    "SPMemoryDataType": [{"SPMemoryDataType": "16 GB", "dimm_manufacturer": "Micron", "dimm_type": "LPDDR5"}],
    "SPNVMeDataType": [{"_name": "Apple SSD Controller", "_items": [
        {"_name": "APPLE SSD AP0512Z", "device_model": "APPLE SSD AP0512Z", "device_serial": "0ba0123456789abc",
         "size_in_bytes": 500277790720, "device_revision": "532.140"}]}],
    "SPSerialATADataType": [],
    "sysctl": {"hw.physicalcpu": "8", "hw.logicalcpu": "8"},
}

MAC_INTEL = {
    "SPHardwareDataType": [{"machine_name": "iMac", "machine_model": "iMac20,1", "cpu_type": "6-Core Intel Core i5",
                            "current_processor_speed": "3.3 GHz", "number_processors": 6, "physical_memory": "32 GB"}],
    "SPDisplaysDataType": [{"sppci_model": "AMD Radeon Pro 5300", "spdisplays_vram": "4 GB",
                            "spdisplays_vendor": "sppci_vendor_amd", "sppci_bus": "spdisplays_pcie_device"}],
    "SPMemoryDataType": [{"_items": [
        {"_name": "DIMM Bank 0/ChannelA-DIMM0", "dimm_size": "16 GB", "dimm_speed": "2667 MHz", "dimm_type": "DDR4",
         "dimm_manufacturer": "0x80CE", "dimm_part_number": "M471A2K43DB1-CTD", "dimm_serial_number": "0x12345678"},
        {"_name": "DIMM Bank 1/ChannelB-DIMM0", "dimm_size": "16 GB", "dimm_speed": "2667 MHz", "dimm_type": "DDR4",
         "dimm_manufacturer": "0x80CE", "dimm_part_number": "M471A2K43DB1-CTD", "dimm_serial_number": "0x87654321"},
        {"_name": "DIMM Bank 2", "dimm_size": "empty"}]}],
    "SPNVMeDataType": [],
    "SPSerialATADataType": [{"_name": "SATA Controller", "_items": [
        {"_name": "APPLE SSD SM0512L", "device_model": "APPLE SSD SM0512L", "device_serial": "S3XYZ",
         "size_in_bytes": 500277790720, "spsata_medium_type": "Solid State"}]}],
    "sysctl": {"machdep.cpu.brand_string": "Intel(R) Core(TM) i5-10600 CPU @ 3.30GHz",
               "hw.physicalcpu": "6", "hw.logicalcpu": "12"},
}

LINUX = {
    "cpuinfo": "processor\t: 0\nvendor_id\t: GenuineIntel\nmodel name\t: 13th Gen Intel(R) Core(TM) i7-13700K\n"
               "physical id\t: 0\ncpu cores\t: 16\n\nprocessor\t: 1\nvendor_id\t: GenuineIntel\n"
               "model name\t: 13th Gen Intel(R) Core(TM) i7-13700K\nphysical id\t: 0\ncpu cores\t: 16\n",
    "meminfo": "MemTotal:       32562148 kB\n",
    "os_release": 'PRETTY_NAME="Fedora Linux 41"\n',
    "dmi": {"board_vendor": "Micro-Star International Co., Ltd.", "board_name": "MAG Z790 TOMAHAWK WIFI (MS-7D91)",
            "board_serial": "", "sys_vendor": "Micro-Star International Co., Ltd.", "product_name": "MS-7D91"},
    "lsblk": json.dumps({"blockdevices": [
        {"name": "nvme0n1", "model": "WD_BLACK SN850X 1000GB", "serial": "23123A456789", "size": 1000204886016,
         "rota": False, "tran": "nvme", "type": "disk"},
        {"name": "sda", "model": "CT1000MX500SSD1", "serial": "2234E1234567", "size": 1000204886016,
         "rota": False, "tran": "sata", "type": "disk"},
        {"name": "loop0", "model": None, "size": 4096, "rota": False, "type": "loop"}]}),
    "lspci": '01:00.0 "VGA compatible controller [0300]" "NVIDIA Corporation [10de]" "AD104 [GeForce RTX 4070] [2786]" '
             '-ra1 "Micro-Star International Co., Ltd. [MSI] [1462]" "Device [5136]"\n'
             '00:02.0 "VGA compatible controller [0300]" "Intel Corporation [8086]" "Raptor Lake-S GT1 [UHD Graphics 770] [a780]" '
             '-r04 "Micro-Star International Co., Ltd. [MSI] [1462]" "Device [7d91]"\n',
    "dmidecode": "",
}


class Helpers(unittest.TestCase):
    def test_clean(self):
        self.assertEqual(pc_scan.clean("Intel(R) Core(TM) i7 "), "Intel Core i7")
        for junk in ("To Be Filled By O.E.M.", "Default string", "00000000", "None", "  "):
            self.assertEqual(pc_scan.clean(junk), "", junk)

    def test_serials(self):
        self.assertEqual(pc_scan.clean_serial("0025_3881_1234_5678."), "")  # NVMe EUI, not the label serial
        self.assertEqual(pc_scan.clean_serial(" S73WNJ0W123456X. "), "S73WNJ0W123456X")

    def test_vendor(self):
        self.assertEqual(pc_scan.vendor("ASUSTeK COMPUTER INC."), "ASUS")
        self.assertEqual(pc_scan.vendor("80CE000080CE"), "Samsung")
        self.assertEqual(pc_scan.vendor("Acme Widgets Co., Ltd."), "Acme Widgets")

    def test_sizes(self):
        self.assertEqual(pc_scan.drive_size(2000398934016), "2 TB")
        self.assertEqual(pc_scan.drive_size(500107862016), "500 GB")
        self.assertEqual(pc_scan.memory_size(17179869184), "16 GB")
        self.assertEqual(pc_scan.memory_size(536870912), "512 MB")

    def test_cpu_names(self):
        self.assertEqual(pc_scan.clean_cpu_name("AMD Ryzen 7 7800X3D 8-Core Processor"), "AMD Ryzen 7 7800X3D")
        self.assertEqual(pc_scan.clean_cpu_name("13th Gen Intel(R) Core(TM) i7-13700K"), "Intel Core i7-13700K")
        self.assertEqual(pc_scan.clean_cpu_name("Intel(R) Core(TM) i7-8700K CPU @ 3.70GHz"), "Intel Core i7-8700K")
        self.assertEqual(pc_scan.clean_cpu_name("AMD Ryzen 7 5700G with Radeon Graphics"), "AMD Ryzen 7 5700G")
        self.assertEqual(pc_scan.cpu_socket("CPU 1"), "")
        self.assertEqual(pc_scan.cpu_socket("LGA 1700"), "LGA1700")


class Naming(unittest.TestCase):
    """Fixes from the first real scan (an MSI X870E board, TeamGroup and HGST drives)."""

    def test_board_code_moves_to_model(self):
        self.assertEqual(pc_scan.split_board_code("MAG X870E TOMAHAWK WIFI (MS-7E59)"),
                         ("MAG X870E TOMAHAWK WIFI", "MS-7E59"))
        self.assertEqual(pc_scan.split_board_code("ROG STRIX B650E-F GAMING WIFI"),
                         ("ROG STRIX B650E-F GAMING WIFI", "ROG STRIX B650E-F GAMING WIFI"))

    def test_brand_not_repeated(self):
        drive = pc_scan.storage_part("TEAM TM8FP4004T", "X1", 4000787030016, "NVMe", "ssd", "", "test")
        self.assertEqual((drive["manufacturer"], drive["name"]), ("TeamGroup", "TM8FP4004T"))

    def test_drive_prefixes(self):
        drive = pc_scan.storage_part("HUH721212ALE600", "X2", 12000138625024, "SATA", "hdd", "", "test")
        self.assertEqual((drive["manufacturer"], drive["extra"]["capacity"]), ("HGST", "12 TB"))
        self.assertEqual(pc_scan.storage_part("HGST HUH721212ALE600", "", 1, "SATA", "hdd", "", "t")["manufacturer"],
                         "HGST")


class Windows(unittest.TestCase):
    def setUp(self):
        self.computer, parts = pc_scan.parse_windows(WINDOWS)
        self.parts = by_category(parts)

    def test_computer(self):
        self.assertEqual(self.computer["os"], "Microsoft Windows 11 Pro")
        self.assertEqual(self.computer["model"], "")  # O.E.M. placeholder dropped

    def test_cpu(self):
        cpu, = self.parts["CPU"]
        self.assertEqual((cpu["manufacturer"], cpu["name"]), ("AMD", "Ryzen 7 7800X3D"))
        self.assertEqual(cpu["extra"], {"cores": 8, "threads": 16, "base_clock": 4.2, "socket": "AM5"})

    def test_board(self):
        board, = self.parts["Motherboard"]
        self.assertEqual(board["manufacturer"], "ASUS")
        self.assertEqual(board["serial"], "230912345600123")
        self.assertEqual(board["extra"], {"chipset": "B650E", "ram_type": "DDR5", "socket": "AM5"})

    def test_ram_grouped(self):
        ram, = self.parts["RAM"]
        self.assertEqual(ram["quantity"], 2)
        self.assertEqual(ram["manufacturer"], "G.Skill")
        self.assertEqual(ram["model"], "F5-6000J3038F16G")
        self.assertEqual(ram["serial"], "")  # placeholder serials dropped, not counted
        self.assertEqual(ram["extra"], {"capacity": "16 GB", "ram_type": "DDR5", "ram_speed": 6000, "ram_module": "DIMM"})

    def test_gpus(self):
        dgpu, igpu = self.parts["GPU"]  # basic display and Parsec adapters skipped
        self.assertEqual((dgpu["manufacturer"], dgpu["name"]), ("ASUS", "GeForce RTX 4070"))
        self.assertEqual(dgpu["extra"]["vram"], "12 GB")  # from the registry, not the 4 GB-capped AdapterRAM
        self.assertEqual(dgpu["extra"]["gpu_form_factor"], "PCIe")
        self.assertEqual(igpu["extra"]["gpu_form_factor"], "Integrated")
        self.assertEqual(igpu["manufacturer"], "AMD")  # not ASUS, the board maker in its subsystem id
        self.assertNotIn("vram", igpu["extra"])

    def test_storage(self):
        nvme, hdd = self.parts["Storage"]  # the virtual disk is skipped
        self.assertEqual(nvme["manufacturer"], "Samsung")
        self.assertEqual(nvme["extra"], {"capacity": "2 TB", "storage_type": "NVMe SSD", "storage_form_factor": "M.2 2280"})
        self.assertEqual(nvme["serial"], "S73WNJ0W123456X")
        self.assertEqual((hdd["manufacturer"], hdd["extra"]["storage_type"], hdd["extra"]["capacity"]),
                         ("Seagate", "HDD", "4 TB"))

    def test_monitor(self):
        mon, = self.parts["Monitor"]  # the nameless built-in panel is skipped
        self.assertEqual((mon["manufacturer"], mon["name"], mon["serial"]), ("LG", "ULTRAGEAR", "104NTFA12345"))

    def test_empty(self):
        self.assertEqual(pc_scan.parse_windows({})[1], [])


class Mac(unittest.TestCase):
    def test_apple_silicon(self):
        computer, parts = pc_scan.parse_macos(MAC_APPLE_SILICON)
        p = by_category(parts)
        self.assertEqual(computer["model"], "MacBook Air Mac14,2")
        self.assertEqual((p["CPU"][0]["name"], p["CPU"][0]["extra"]["cores"]), ("M2", 8))
        self.assertEqual(p["GPU"][0]["extra"]["gpu_form_factor"], "Integrated")
        self.assertEqual(p["RAM"][0]["extra"], {"capacity": "16 GB", "ram_type": "LPDDR5", "ram_module": "Soldered"})
        drive, = p["Storage"]
        self.assertEqual((drive["manufacturer"], drive["extra"]["capacity"]), ("Apple", "500 GB"))
        monitor, = p["Monitor"]  # the built-in screen is skipped
        self.assertEqual((monitor["manufacturer"], monitor["serial"]), ("Dell", "5ABC123"))

    def test_intel(self):
        _, parts = pc_scan.parse_macos(MAC_INTEL)
        p = by_category(parts)
        self.assertEqual(p["CPU"][0]["name"], "Core i5-10600")
        self.assertEqual(p["CPU"][0]["extra"], {"cores": 6, "threads": 12, "base_clock": 3.3})
        self.assertEqual(p["GPU"][0]["extra"], {"chipset": "Radeon Pro 5300", "gpu_form_factor": "PCIe", "vram": "4 GB"})
        ram, = p["RAM"]
        self.assertEqual((ram["manufacturer"], ram["quantity"]), ("Samsung", 2))
        self.assertEqual(ram["serial"], "0x12345678, 0x87654321")
        self.assertEqual(len(p["Storage"]), 1)


class Linux(unittest.TestCase):
    def test_parse(self):
        _, parts, warnings = pc_scan.parse_linux(LINUX)
        p = by_category(parts)
        self.assertEqual(p["CPU"][0]["name"], "Core i7-13700K")
        self.assertEqual(p["Motherboard"][0]["manufacturer"], "MSI")
        self.assertEqual(p["Motherboard"][0]["extra"]["chipset"], "Z790")
        self.assertEqual(p["RAM"][0]["extra"]["capacity"], "32 GB")
        self.assertTrue(warnings)
        dgpu, igpu = p["GPU"]
        self.assertEqual((dgpu["manufacturer"], dgpu["name"]), ("MSI", "GeForce RTX 4070"))
        self.assertEqual(igpu["extra"]["gpu_form_factor"], "Integrated")
        self.assertEqual([d["extra"]["storage_type"] for d in p["Storage"]], ["NVMe SSD", "SATA SSD"])


class Review(unittest.TestCase):
    def setUp(self):
        _, parts = pc_scan.parse_windows(WINDOWS)
        self.parts = by_category(parts)

    def review(self, scanned, category=None, **changes):
        rows = scan_rows(scanned, DEFAULT_FIELDS)
        for row in rows:
            if row["key"] in changes:
                change = changes[row["key"]]
                if change is False:
                    row["use"] = False
                else:
                    row["value"] = change
        cat = category or scanned["category"]
        cat_fields = [f for f in DEFAULT_FIELDS if cat in f["categories"]]
        return reviewed_part(cat, rows, DEFAULT_FIELDS, cat_fields)

    def test_accept_as_scanned(self):
        data, err = self.review(self.parts["Storage"][0])
        self.assertIsNone(err)
        self.assertEqual(data["extra"], {"capacity": "2 TB", "storage_type": "NVMe SSD", "storage_form_factor": "M.2 2280"})
        self.assertIn("Interface: NVMe", data["specs"])
        self.assertEqual(data["serial"], "S73WNJ0W123456X")

    def test_untick_and_edit(self):
        data, err = self.review(self.parts["Storage"][0], **{"serial": False, "extra:storage_form_factor": False,
                                                              "other:0": False, "manufacturer": "SAMSUNG"})
        self.assertIsNone(err)
        self.assertEqual(data["serial"], "")
        self.assertNotIn("storage_form_factor", data["extra"])
        self.assertNotIn("Interface", data["specs"])
        self.assertEqual(data["manufacturer"], "SAMSUNG")

    def test_name_cant_be_unticked(self):
        data, err = self.review(self.parts["CPU"][0], name=False)
        self.assertEqual(data["name"], "Ryzen 7 7800X3D")

    def test_serials_must_match_quantity(self):
        _, err = self.review(self.parts["RAM"][0], serial="AAA")
        self.assertIn("serial", err)
        data, err = self.review(self.parts["RAM"][0], serial="AAA; BBB")
        self.assertEqual((data["serial"], data["quantity"]), ("AAA, BBB", 2))

    def test_bad_field_value(self):
        _, err = self.review(self.parts["CPU"][0], **{"extra:cores": "eight"})
        self.assertIn("Cores", err)

    def test_change_category_moves_fields_to_specs(self):
        scanned = self.parts["CPU"][0]
        data, err = self.review(scanned, category="Other")
        self.assertIsNone(err)
        self.assertEqual(data["extra"], {})
        self.assertIn("Cores: 8", data["specs"])
        self.assertFalse(scan_row_is_field({"key": "extra:cores"}, []))


class CoreParts(unittest.TestCase):
    def test_cooler_is_core(self):
        from pc_inventory import build_summary
        rows = [{"category": c, "quantity": 1, "price": None, "status": "Installed"}
                for c in ("CPU", "Motherboard", "RAM", "Storage", "PSU", "Case")]
        self.assertEqual(build_summary(rows)[2], ["CPU Cooler"])
        self.assertEqual(build_summary(rows + [{**rows[0], "category": "CPU Cooler"}])[2], [])


class Saving(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = Inventory(os.path.join(self.dir.name, "inventory.db"))

    def tearDown(self):
        self.db.conn.close()
        self.dir.cleanup()

    def test_add_scanned_in_build(self):
        parts = [{"category": "CPU", "name": "Ryzen 7 7800X3D", "manufacturer": "AMD", "quantity": 1,
                  "extra": {"cores": 8}},
                 {"category": "Storage", "name": "990 PRO", "serial": "S1", "quantity": 1, "extra": {}}]
        build_id, ids = self.db.add_scanned(parts, "DESKTOP-1", "Used", "Office", "Added from a scan.")
        self.assertEqual(self.db.get_build(build_id)["name"], "DESKTOP-1")
        rows = self.db.build_parts(build_id)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["status"] == "Installed" and r["condition"] == "Used" and r["location"] == "Office"
                            for r in rows))
        self.assertEqual(json.loads(self.db.get(ids[0])["extra"]), {"cores": 8})
        # a second scan of the same PC gets its own build name and finds the serial
        build2, _ = self.db.add_scanned(parts[:1], "DESKTOP-1")
        self.assertEqual(self.db.get_build(build2)["name"], "DESKTOP-1 (2)")
        self.assertEqual(self.db.find_serials(["s1", "nope"])["s1"]["id"], ids[1])

    def test_spares(self):
        build_id, ids = self.db.add_scanned([{"category": "RAM", "name": "16 GB DDR5", "quantity": 1}])
        self.assertIsNone(build_id)
        self.assertEqual(self.db.get(ids[0])["status"], "In Stock")

    def test_serial_inside_list(self):
        self.db.save({"category": "RAM", "name": "Stick", "quantity": 2, "serial": "AAA, BBB"})
        self.assertIn("BBB", self.db.find_serials(["BBB"]))


class ScanFile(unittest.TestCase):
    def test_round_trip(self):
        _, parts = pc_scan.parse_windows(WINDOWS)
        data = {"format": pc_scan.SCAN_FORMAT, "version": 1, "computer": {"hostname": "PC"}, "parts": parts}
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.pcscan")
            pc_scan.write_scan_file(data, path)
            self.assertEqual(pc_scan.read_scan_file(path)["parts"], parts)
            with open(path, "w") as f:
                json.dump({"format": "something-else", "parts": []}, f)
            with self.assertRaises(ValueError):
                pc_scan.read_scan_file(path)


if __name__ == "__main__":
    unittest.main()
