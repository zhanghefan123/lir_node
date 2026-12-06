"""发送收尾的离线回归；只在显式运行时执行，不连接内核或套接字。"""
import ast
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from learning.sender_bridge import sender_diagnostics


def load_helpers():
    tree = ast.parse((ROOT / "learning/auto_batch.py").read_text(encoding="utf-8"))
    tree.body = [node for node in tree.body if not isinstance(node, (ast.Import, ast.ImportFrom))]
    scope = {}
    exec(compile(tree, "auto-batch-offline", "exec"), scope)
    return scope


def load_traffic():
    tree = ast.parse((ROOT / "learning/batch_traffic.py").read_text(encoding="utf-8"))
    tree.body = [node for node in tree.body if isinstance(node, ast.ClassDef)]
    scope = dict(NativeMabTraffic=object, json=json, time=time)
    exec(compile(tree, "traffic-offline", "exec"), scope)
    return scope["KernelBatchTraffic"]


def native_fixture():
    status = dict(stopped=0, batches=1, sampled=59, cutoff=0, rejected=0, pending=0,
                  error=0, tx_diag=1, pending_tx=0, pending_flow=0, pending_rx=7,
                  queued_bytes=1000, local_drops=1)
    status.update({"tx_drop_" + reason: 0 for reason in load_helpers()["TX_DROP_REASONS"]})
    status["tx_drop_queue_full"] = 1
    return status


def traffic_fixture():
    cls = load_traffic()
    traffic = cls.__new__(cls)
    traffic.native_status = native_fixture()
    traffic.native_status_at = time.monotonic()
    traffic.sender_finished, traffic.finished = True, False
    traffic.submitted, traffic.completed_events, traffic.batch_count = 60, 0, 1
    return traffic


class DrainTests(unittest.TestCase):
    def test_status_rejects_missing_or_inconsistent_diagnostics(self):
        parse = load_helpers()["parse_batch_status"]
        status = native_fixture()
        encode = lambda row: " ".join(f"{key}={value}" for key, value in row.items())
        self.assertEqual(parse(encode(status)), status)
        for changed in (dict(status, local_drops=0), dict(status, pending=1),
                        dict(status, tx_diag=0), dict(status, tx_drop_queue_full=-1)):
            with self.assertRaises(RuntimeError):
                parse(encode(changed))
        del status["tx_drop_queue_full"]
        with self.assertRaises(RuntimeError):
            parse(encode(status))

    def test_known_device_drop_does_not_erase_application_deficit(self):
        traffic = traffic_fixture()
        diagnostic = sender_diagnostics(traffic)
        self.assertEqual(diagnostic["counter_deficit"], 1)
        self.assertIn("packet_counts", diagnostic["waiting_for"])
        self.assertIn("batch_records", diagnostic["waiting_for"])
        self.assertNotIn("kernel_tx_queues", diagnostic["waiting_for"])
        # ACK 接收队列与本地发送排空条件分开报告。
        self.assertEqual(diagnostic["native"]["pending_rx"], 7)
        traffic.native_status["local_drops"] = 2
        self.assertEqual(diagnostic["native"]["local_drops"], 1)

    def test_missing_sender_report_is_unknown_not_zero(self):
        traffic = traffic_fixture()
        traffic.sender_finished = False
        diagnostic = sender_diagnostics(traffic)
        self.assertIsNone(diagnostic["submitted_packets"])
        self.assertIsNone(diagnostic["counter_deficit"])
        self.assertIn("sender_final_counters", diagnostic["waiting_for"])

    def test_local_drop_fails_without_waiting_for_drain_deadline(self):
        traffic = traffic_fixture()
        traffic.read_native_events = Mock(return_value=[])
        with self.assertRaisesRegex(RuntimeError, "automatic sender local TX drop"):
            traffic.receive_events()
        traffic.read_native_events.assert_called_once()

    def test_failure_cleanup_can_receive_final_counters_without_losing_cause(self):
        traffic = traffic_fixture()
        traffic.sender_finished = False
        traffic.failure = "automatic sender local TX drop"
        traffic.commands = Mock()
        traffic.commands.poll.return_value = True
        traffic.commands.recv.return_value = dict(kind="finished", state=dict(submitted=60, failure=None))
        traffic.receive_sender_state()
        self.assertTrue(traffic.sender_finished)
        self.assertEqual(traffic.submitted, 60)
        self.assertEqual(traffic.failure, "automatic sender local TX drop")


if __name__ == "__main__":
    unittest.main()
