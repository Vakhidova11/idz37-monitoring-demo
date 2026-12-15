import unittest
from agent import ITEMS
from zabbix_setup import RATES, TRIGGERS


class RateConfigurationTest(unittest.TestCase):
    def test_rate_items_are_distinct_and_use_unsigned_byte_counters(self):
        self.assertEqual(len(RATES), 4)
        self.assertFalse(RATES.keys() & ITEMS.keys())
        for _, master in RATES.values():
            self.assertEqual(ITEMS[master][1:], (3, "B"))

    def test_existing_triggers_remain_independent_of_throughput(self):
        self.assertEqual(len(TRIGGERS), 4)
        for expression, _ in TRIGGERS.values():
            self.assertTrue(all(rate not in expression for rate in RATES))
