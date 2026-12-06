"""公共 UDP 窗口的离线回归；仅在显式执行时运行，不连接内核或实际套接字。"""
import ast
import errno
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(seconds, 0.000001)


class Socket:
    def __init__(self):
        self.sent = 0
        self.block_once = False

    def sendto(self, payload, address):
        if self.block_once:
            self.block_once = False
            raise BlockingIOError(errno.EAGAIN, "temporarily not writable")
        self.sent += 1
        return len(payload)


def fixture():
    # 保留实际类与方法，只替换环境依赖；不执行应用导入及 Netlink 构造器。
    clock = Clock()
    tree = ast.parse((ROOT / "traffic/queue_monitor.py").read_text(encoding="utf-8"))
    tree.body = [n for n in tree.body if not isinstance(n, (ast.Import, ast.ImportFrom))]
    scope = dict(time=clock, threading=threading)
    exec(compile(tree, "queue-monitor-offline", "exec"), scope)
    window = scope["UDPSubmitWindow"].__new__(scope["UDPSubmitWindow"])
    window.gate = threading.Lock()
    window.submitted = window.completed = 0
    window.failure = None
    window.stats = dict(progress_queries=0, progress_query_seconds=0.0, credit_waits=0,
                        credit_wait_seconds=0.0, submitted_datagrams=0, max_outstanding_packets=0)
    window.result = dict(send_backpressure=window.stats, sender_queue_drained=False)
    state = dict(accepted=0, completed=0, transmitted=0, local_drops=0, pending_packets=0,
                 pending_bytes=0, stops=0, wakes=0, busy=0, stopped_ns=0)
    window.base = dict(state)
    window.last_counts = {k: state[k] for k in ("accepted", "completed", "transmitted", "local_drops")}
    window.snapshot = lambda: dict(state)
    window.qdisc_base = dict(kind="pfifo", handle="1:", limit=256, drops=0, backlog=0, qlen=0)
    scope["qdisc_snapshot"] = lambda: dict(window.qdisc_base)
    return window, state, clock, scope


def fill(window, sock):
    for _ in range(256):
        if not window.submit(sock, b"data", ("127.0.0.1", 1), 1):
            raise AssertionError("initial window unexpectedly blocked")


class SubmitWindowTests(unittest.TestCase):
    def test_writable_socket_cannot_bypass_full_window(self):
        window, state, clock, _ = fixture()
        sock = Socket()
        fill(window, sock)
        self.assertFalse(window.submit(sock, b"data", ("127.0.0.1", 1), 0.001))
        self.assertEqual(sock.sent, 256)
        self.assertEqual(window.stats["max_outstanding_packets"], 256)

    def test_qdisc_packets_are_charged_even_before_native_admission(self):
        window, state, clock, _ = fixture()
        sock = Socket()
        fill(window, sock)
        # native 只接收了 128 个，但其余已提交数据报仍占额度。
        state["accepted"] = 128
        self.assertFalse(window.submit(sock, b"data", ("127.0.0.1", 1), 0.001))
        self.assertEqual(sock.sent, 256)

    def test_refill_waits_for_a_batch_of_completions(self):
        window, state, clock, _ = fixture()
        sock = Socket()
        fill(window, sock)
        state.update(accepted=256, completed=63, transmitted=63)
        self.assertFalse(window.submit(sock, b"data", ("127.0.0.1", 1), 0.001))
        state.update(completed=64, transmitted=64)
        self.assertTrue(window.submit(sock, b"data", ("127.0.0.1", 1), clock.now + 1))
        self.assertEqual(window.submitted, 257)
        self.assertEqual(window.completed, 64)

    def test_query_crossing_deadline_does_not_submit_more(self):
        window, state, clock, _ = fixture()
        sock = Socket()
        fill(window, sock)
        state.update(accepted=256, completed=256, transmitted=256)

        def slow_snapshot():
            clock.now = 2
            return dict(state)

        window.snapshot = slow_snapshot
        self.assertFalse(window.submit(sock, b"data", ("127.0.0.1", 1), 1))
        self.assertEqual(sock.sent, 256)

    def test_eagain_does_not_consume_a_submission(self):
        window, state, clock, _ = fixture()
        sock = Socket()
        sock.block_once = True
        with patch("traffic.transports.udp.datagram.wait_writable", lambda *args: clock.sleep(0.0002)):
            self.assertTrue(window.submit(sock, b"data", ("127.0.0.1", 1), 1))
        self.assertEqual(window.submitted, 1)
        self.assertEqual(sock.sent, 1)

    def test_other_sender_or_reset_latches_failure(self):
        window, state, clock, _ = fixture()
        sock = Socket()
        fill(window, sock)
        state.update(accepted=257, completed=257, transmitted=257)
        with self.assertRaisesRegex(RuntimeError, "another sender"):
            window.submit(sock, b"data", ("127.0.0.1", 1), 1)
        state.update(accepted=256, completed=256, transmitted=256)
        with self.assertRaises(RuntimeError):
            window.submit(sock, b"data", ("127.0.0.1", 1), 1)
        self.assertEqual(sock.sent, 256)

    def test_two_senders_share_one_window(self):
        window, state, clock, _ = fixture()
        sockets = [Socket(), Socket()]
        for i in range(256):
            self.assertTrue(window.submit(sockets[i % 2], b"data", ("127.0.0.1", 1), 1))
        self.assertFalse(window.submit(sockets[1], b"data", ("127.0.0.1", 1), 0.001))
        self.assertEqual(sum(sock.sent for sock in sockets), 256)

    def test_concurrent_streams_cannot_each_claim_256_slots(self):
        from concurrent.futures import ThreadPoolExecutor
        window, state, clock, _ = fixture()
        sockets = [Socket(), Socket()]
        start = threading.Barrier(2)

        def send(sock):
            start.wait()
            for _ in range(200):
                if not window.submit(sock, b"data", ("127.0.0.1", 1), 0.002):
                    break

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(send, sockets))
        self.assertEqual(sum(sock.sent for sock in sockets), 256)
        self.assertLessEqual(window.stats["max_outstanding_packets"], 256)

    def test_empty_queues_do_not_hide_missing_submissions(self):
        window, state, clock, _ = fixture()
        fill(window, Socket())
        state.update(accepted=250, completed=250, transmitted=250)
        with self.assertRaisesRegex(RuntimeError, "do not reconcile"):
            window.finish()
        self.assertFalse(window.result["sender_queue_drained"])

    def test_qdisc_loss_remains_failure_after_drain(self):
        window, state, clock, scope = fixture()
        fill(window, Socket())
        state.update(accepted=255, completed=255, transmitted=255)
        scope["qdisc_snapshot"] = lambda: dict(window.qdisc_base, drops=1)
        with self.assertRaisesRegex(RuntimeError, "dropped packets"):
            window.finish()
        self.assertEqual(window.result["native_tx_progress"]["qdisc_drops"], 1)
        self.assertFalse(window.result["sender_queue_drained"])


if __name__ == "__main__":
    unittest.main()
