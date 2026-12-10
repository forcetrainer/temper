import unittest

from calc.legacy import old_total


class LegacyTests(unittest.TestCase):
    def test_old_total(self):
        self.assertEqual(old_total([1, 2, 3]), 6)


if __name__ == "__main__":
    unittest.main()
