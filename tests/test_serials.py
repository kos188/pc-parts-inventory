import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from pc_inventory import split_serials


class SplitSerials(unittest.TestCase):
    def test_one_per_unit(self):
        self.assertEqual(split_serials("A1, B2;C3\nD4"), ["A1", "B2", "C3", "D4"])

    def test_blank(self):
        self.assertEqual(split_serials(" , "), [])
        self.assertEqual(split_serials(None), [])


if __name__ == "__main__":
    unittest.main()
