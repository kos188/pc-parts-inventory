"""Add from Listing: reading specs out of text pasted from a store page."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pc_listing
from pc_inventory import DEFAULT_FIELDS, reviewed_part, scan_rows

# Ctrl+A, Ctrl+C on an Amazon RAM listing (trimmed). Values in "Technical Details" carry invisible
# left-to-right marks, and the page is full of rows that aren't about the part.
AMAZON_RAM = """Skip to main content
Delivering to Seattle 98101
Update location
Hello, sign in
Account & Lists
Returns
& Orders
Electronics›Computers & Accessories›Computer Components›Memory
CORSAIR Vengeance LPX DDR4 RAM 32GB (2x16GB) 3200MHz CL16-20-20-38 1.35V Intel AMD Desktop Computer Memory - Black (CMK32GX4M2E3200C16)
Visit the Corsair Store
4.8 4.8 out of 5 stars    (98,765)
10K+ bought in past month
-20% $69.99
List Price: $87.99
Brand\tCORSAIR
Computer Memory Size\t32 GB
RAM Memory Technology\tDDR4
Memory Speed\t3200 MHz
Compatible Devices\tDesktop
About this item
Hand-sorted memory chips ensure high performance with generous overclocking headroom
Technical Details
Brand\t‎CORSAIR
Series\t‎Vengeance LPX
Item model number\t‎CMK32GX4M2E3200C16
Hardware Platform\t‎PC
Item Weight\t‎2.08 ounces
Color\t‎Black
Additional Information
ASIN\tB0143UM4TC
Customer Reviews\t4.8 4.8 out of 5 stars    98,765 ratings
Best Sellers Rank\t#1 in Computer Memory
Date First Available\tJuly 29, 2015
Ships from\tAmazon.com
Sold by\tAmazon.com
"""

# Firefox copies Amazon's newer spec layout with each label and value on their own lines.
AMAZON_SSD = """Samsung 990 PRO SSD NVMe M.2 PCIe Gen4, M.2 2280 Internal Solid State Hard Drive, Seq. Read Speeds Up to 7,450 MB/s
Brand: Samsung
Digital Storage Capacity
2 TB
Hard Disk Interface
NVMe
Hard Disk Form Factor
2.5 Inches
Item model number
MZ-V9P2T0B/AM
Special Feature
Heat Sink
"""

# What the Copy Specs bookmark puts on the clipboard.
BOOKMARK_GPU = """Title: GIGABYTE Radeon RX 9070 XT GAMING OC 16G Graphics Card, 16GB 256-bit GDDR6, GV-R9070XTGAMING OC-16GD
Brand: GIGABYTE
Graphics Coprocessor: AMD Radeon RX 9070 XT
Graphics Card Ram Size: 16 GB
Item model number: GV-R9070XTGAMING OC-16GD
Price: 699.99
"""

CPU = """AMD Ryzen™ 7 9800X3D 8-Core, 16-Thread Desktop Processor
Brand\tAMD
CPU Model\tRyzen 7
CPU Speed\t4.7 GHz
CPU Socket\tSocket AM5
Item model number\t100-100001084WOF
"""

PSU = "CORSAIR RM850e (2023) Fully Modular Low-Noise ATX Power Supply - 850 Watts, ATX 3.0 & PCIe 5.0 Compliant"

COOLER = "Thermalright Peerless Assassin 120 SE CPU Air Cooler, 6 Heat Pipes, AM4/AM5/LGA1700 Compatible"


def other(part):
    return {label: (value, use) for label, value, use in part["other"]}


class Pairs(unittest.TestCase):
    def test_formats(self):
        pairs = pc_listing.find_pairs("Brand\tCORSAIR\nColor: Black\nHard Disk Interface\nNVMe\nnot a spec line\n")
        self.assertEqual(pairs, [("Brand", "CORSAIR"), ("Color", "Black"), ("Hard Disk Interface", "NVMe")])

    def test_marks_and_junk(self):
        pairs = dict(pc_listing.find_pairs("Brand\t‎CORSAIR\nCustomer Reviews\t4.8 out of 5\nSold by\tX\n"))
        self.assertEqual(pairs, {"Brand": "CORSAIR"})

    def test_kits(self):
        self.assertEqual(pc_listing.ram_kit("32GB (2x16GB) 3200MHz"), (2, "16 GB"))
        self.assertEqual(pc_listing.ram_kit("4 x 8GB"), (4, "8 GB"))
        self.assertIsNone(pc_listing.ram_kit("16GB 1x16GB"))


class Amazon(unittest.TestCase):
    def test_ram_whole_page(self):
        p = pc_listing.parse_listing(AMAZON_RAM, "https://www.amazon.com/dp/B0143UM4TC?th=1")
        self.assertEqual(p["category"], "RAM")
        self.assertEqual(p["manufacturer"], "Corsair")
        self.assertEqual(p["name"], "Vengeance LPX DDR4 RAM 32GB (2x16GB) 3200MHz CL16-20-20-38 1.35V Intel AMD Desktop Computer Memory")
        self.assertEqual(p["model"], "CMK32GX4M2E3200C16")
        self.assertEqual(p["quantity"], 2)  # a kit of two 16 GB sticks
        self.assertEqual(p["extra"], {"capacity": "16 GB", "ram_type": "DDR4", "ram_speed": 3200, "ram_module": "DIMM"})
        self.assertEqual(p["price"], "87.99")
        o = other(p)
        self.assertEqual(o["Listing"], ("https://www.amazon.com/dp/B0143UM4TC?th=1", True))
        self.assertEqual(o["ASIN"][0], "B0143UM4TC")
        self.assertEqual([x[0] for x in p["other"]].count("ASIN"), 1)  # in the link and the table: listed once
        self.assertEqual(o["Series"], ("Vengeance LPX", False))  # unmatched specs start unticked
        for junk in ("Customer Reviews", "Best Sellers Rank", "Ships from", "Sold by"):
            self.assertNotIn(junk, o)
        self.assertNotIn("Memory Speed", o)  # used for a field, so not repeated as text
        self.assertNotIn("Item model number", o)

    def test_ssd_label_lines(self):
        p = pc_listing.parse_listing(AMAZON_SSD)
        self.assertEqual((p["category"], p["manufacturer"], p["model"]), ("Storage", "Samsung", "MZ-V9P2T0B/AM"))
        self.assertEqual(p["name"], "990 PRO SSD NVMe M.2 PCIe Gen4")
        self.assertEqual(p["extra"], {"capacity": "2 TB", "storage_type": "NVMe SSD", "storage_form_factor": "M.2 2280"})

    def test_bookmark_gpu(self):
        p = pc_listing.parse_listing(BOOKMARK_GPU)
        self.assertEqual((p["category"], p["manufacturer"]), ("GPU", "Gigabyte"))
        self.assertEqual(p["extra"], {"chipset": "Radeon RX 9070 XT", "vram": "16 GB", "gpu_form_factor": "PCIe"})
        self.assertEqual(p["price"], "699.99")

    def test_cpu(self):
        p = pc_listing.parse_listing(CPU)
        self.assertEqual((p["category"], p["manufacturer"], p["name"]), ("CPU", "AMD", "Ryzen 7 9800X3D 8-Core"))
        self.assertEqual(p["extra"], {"cores": 8, "threads": 16, "base_clock": "4.7", "socket": "AM5"})

    def test_title_only(self):
        psu = pc_listing.parse_listing(PSU)
        self.assertEqual((psu["category"], psu["extra"]), ("PSU", {"wattage": 850, "psu_form_factor": "ATX"}))
        cooler = pc_listing.parse_listing(COOLER)
        self.assertEqual((cooler["category"], cooler["extra"]), ("CPU Cooler", {"cooler_type": "Air"}))

    def test_empty(self):
        with self.assertRaises(ValueError):
            pc_listing.parse_listing("   \n  ")


class Review(unittest.TestCase):
    def test_review_rows(self):
        p = pc_listing.parse_listing(AMAZON_RAM, "https://www.amazon.com/dp/B0143UM4TC")
        rows = scan_rows(p, DEFAULT_FIELDS)
        by_key = {r["label"]: r for r in rows}
        self.assertFalse(by_key["Price paid (each)"]["use"])  # the store price isn't what you paid unless you say so
        self.assertFalse(by_key["Series"]["use"])
        ram_fields = [f for f in DEFAULT_FIELDS if "RAM" in f["categories"]]
        data, err = reviewed_part("RAM", rows, DEFAULT_FIELDS, ram_fields)
        self.assertIsNone(err)
        self.assertIsNone(data["price"])
        self.assertEqual(data["specs"], "Listing: https://www.amazon.com/dp/B0143UM4TC")
        self.assertEqual(data["quantity"], 2)
        by_key["Price paid (each)"]["use"] = True
        by_key["Series"]["use"] = True
        data, err = reviewed_part("RAM", rows, DEFAULT_FIELDS, ram_fields)
        self.assertEqual(data["price"], 87.99)
        self.assertIn("Series: Vengeance LPX", data["specs"])
        by_key["Price paid (each)"]["value"] = "cheap"
        self.assertIn("Price", reviewed_part("RAM", rows, DEFAULT_FIELDS, ram_fields)[1])


class Bookmarklet(unittest.TestCase):
    def test_one_line(self):
        code = pc_listing.COPY_SPECS_BOOKMARKLET
        self.assertTrue(code.startswith("javascript:(()=>{"))
        self.assertNotIn("\n", code)
        self.assertNotIn("%", code)  # would be decoded as a URL escape


if __name__ == "__main__":
    unittest.main()
