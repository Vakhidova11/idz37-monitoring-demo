from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent import ITEMS, encode_batch, flush_outbox
from outbox import SampleRejected, open_outbox, timestamped_batch

DESTINATION = ("127.0.0.1", 10051, "debian-idz37")
PAYLOAD = encode_batch(dict.fromkeys(ITEMS, 0))


class OutboxTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "queue.sqlite3"

    def test_fifo_reopens_with_original_timestamps(self):
        with open_outbox(self.path, DESTINATION, 3) as queue:
            queue.put(1_700_000_000_123_456_789, PAYLOAD)
            queue.put(1_700_000_001_000_000_005, PAYLOAD)
        with open_outbox(self.path, DESTINATION, 3) as queue:
            rows = queue.oldest(2)
            self.assertEqual(list(timestamped_batch(rows))[0],
                             "- idz.cpu.busy_pct 1700000000 123456789 0\n")
            self.assertEqual(rows[1], (1_700_000_001_000_000_005, PAYLOAD))

    def test_overflow_preserves_pending_data(self):
        with open_outbox(self.path, DESTINATION, 1) as queue:
            queue.put(1, PAYLOAD)
            with self.assertRaisesRegex(SampleRejected, "full"):
                queue.put(2, PAYLOAD)
            self.assertEqual(queue.oldest(2), [(1, PAYLOAD)])
            queue.acknowledge([(1, PAYLOAD)])
            queue.put(2, PAYLOAD)
            self.assertEqual(queue.oldest(2), [(2, PAYLOAD)])

    def test_ack_failure_and_success(self):
        args = SimpleNamespace()
        with open_outbox(self.path, DESTINATION, 50) as queue:
            for i in range(1, 13):
                queue.put(i, PAYLOAD)
            with patch("agent.send", side_effect=RuntimeError("partial acknowledgement")):
                with self.assertRaises(RuntimeError):
                    flush_outbox(args, queue)
            self.assertEqual(len(queue), 12)
            with patch("agent.send", return_value="OK") as sender:
                flush_outbox(args, queue)
                self.assertEqual(sender.call_args.args[2], 230)
                self.assertEqual(sender.call_args.kwargs, {"timestamped": True})
            self.assertEqual([clock for clock, _ in queue.oldest(20)], [11, 12])

    def test_old_clock_cannot_follow_acknowledged_clock(self):
        with open_outbox(self.path, DESTINATION, 3) as queue:
            queue.put(99, PAYLOAD)
            queue.acknowledge(queue.oldest(3))
        with open_outbox(self.path, DESTINATION, 3) as queue:
            with self.assertRaisesRegex(SampleRejected, "clock"):
                queue.put(98, PAYLOAD)

    def test_destination_mismatch_and_double_writer_rejected(self):
        with open_outbox(self.path, DESTINATION, 3):
            with self.assertRaisesRegex(RuntimeError, "already in use"):
                with open_outbox(self.path, DESTINATION, 3):
                    self.fail("duplicate writer")
        with self.assertRaisesRegex(RuntimeError, "destination"):
            with open_outbox(self.path, ("other", 10051, DESTINATION[2]), 3):
                self.fail("wrong destination")
