from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent import cpu_percent, cpu_ticks, encode_batch, ITEMS, parse_meminfo, read_disk, read_net, send


class AgentTest(unittest.TestCase):
    def test_cpu_pct_uses_deltas_and_excludes_io_and_steal(self):
        before = (10, 0, 4, 50, 0, 0, 0, 0)
        after = (40, 0, 14, 90, 10, 1, 4, 5)
        self.assertEqual(cpu_percent(before, after), (45.0, 10.0, 5.0))

    def test_cpu_rejects_counter_reset(self):
        with self.assertRaises(ValueError):
            cpu_percent((2,)*8, (1,)*8)

    def test_memory_kib(self):
        self.assertEqual(parse_meminfo("MemTotal: 12 kB\nHugePages_Total: 0"), {"MemTotal": 12288})

    def test_network_columns(self):
        self.assertEqual(read_net(" veth0: " + " ".join(map(str, range(16))), "veth0"),
                         (0, 8, 3, 11))

    def test_network_unknown(self):
        with self.assertRaises(ValueError):
            read_net("", "missing")

    def test_disk_512_byte_sectors(self):
        self.assertEqual(read_disk("1 2 vda 0 0 16 0 0 0 8 0 0 0 0", "vda"), (8192, 4096))

    def test_batch_has_one_line_per_item(self):
        self.assertEqual(len(encode_batch(dict.fromkeys(ITEMS, 0)).splitlines()), len(ITEMS))

    def test_incomplete_batch_rejected(self):
        with self.assertRaises(ValueError):
            encode_batch({})


    def test_empty_proc_stat(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "stat").touch()
            with patch("agent.PROC", Path(directory)), self.assertRaises(ValueError):
                cpu_ticks()

    def test_disk_unknown(self):
        with self.assertRaises(ValueError):
            read_disk("", "missing")

    def test_invalid_numeric_data(self):
        for bad in (-1, float("nan"), float("inf")):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                values = dict.fromkeys(ITEMS, 0)
                values["idz.cpu.busy_pct"] = bad
                encode_batch(values)

    def test_sender_partial_acknowledgement_is_failure(self):
        args = SimpleNamespace(server="127.0.0.1", port=10051, host="test")
        for code in (0, 2):
            result = subprocess.CompletedProcess([], code, "processed: 22; failed: 1; total: 23", "")
            with self.subTest(code=code), patch("agent.subprocess.run", return_value=result):
                with self.assertRaisesRegex(RuntimeError, "failed: 1"):
                    send(args, "batch", 23)

    def test_sender_timeout_is_visible_to_retry_loop(self):
        args = SimpleNamespace(server="127.0.0.1", port=10051, host="test")
        with patch("agent.subprocess.run", side_effect=subprocess.TimeoutExpired("sender", 8)):
            with self.assertRaises(subprocess.TimeoutExpired):
                send(args, "batch", 23)


if __name__ == "__main__":
    unittest.main()
