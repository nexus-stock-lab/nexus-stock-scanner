import unittest
from strategy_rules import rebound_entry_clear


class ReboundEntryClearTests(unittest.TestCase):
    def test_boundary(self):
        self.assertTrue(rebound_entry_clear(97.01, 100))
        self.assertFalse(rebound_entry_clear(97, 100))
        self.assertFalse(rebound_entry_clear(96.99, 100))

    def test_eght(self):
        self.assertFalse(rebound_entry_clear(1.92, 2.00))

    def test_invalid(self):
        for price in (0, -1, float('nan'), True, None):
            with self.assertRaises((ValueError, TypeError)):
                rebound_entry_clear(price, 100)
