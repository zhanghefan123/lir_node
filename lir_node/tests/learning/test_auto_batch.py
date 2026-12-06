"""自动切批的离线回归：绝对时间补发、概率精确传递、历史版本及尾批登记。

仅在用户显式运行测试时执行；不创建 Netlink 通道或真实套接字。
"""
import ast
from pathlib import Path
import struct
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from learning import pacing
from learning.batching.ledger import SendingProbabilities
from learning.algorithms.probabilities import prepare_discrete
from learning.sender_bridge import apply_batch_record


def load_auto_helpers():
    """跳过真实网络控制模块的导入，保留原函数定义和纯数值模块。"""
    tree = ast.parse((ROOT / "learning/auto_batch.py").read_text(encoding="utf-8"))
    tree.body = [node for node in tree.body if not (
        isinstance(node, ast.ImportFrom) and node.module == "network.native.control")]
    scope = {"_command": Mock()}
    exec(compile(tree, "auto-batch-offline", "exec"), scope)
    return scope


class Clock:
    def __init__(self):
        self.ns = 0

    def monotonic_ns(self):
        self.ns += 1000
        return self.ns

    def wait(self, seconds):
        self.ns += round(seconds * 1e9)


class CatchupPacerTests(unittest.TestCase):
    def test_scheduler_stall_catches_up_then_resumes_original_schedule(self):
        clock, starts = Clock(), []
        state = dict(submitted=0, send_errors=0, first_send=None, last_send=None,
                     late_count=0, late_sum=0.0, late_max=0.0)
        stop = SimpleNamespace(wait=clock.wait)

        def submit(*args):
            starts.append(clock.ns)
            return True

        with patch.object(pacing.time, "monotonic_ns", clock.monotonic_ns), \
                patch.object(pacing, "submit_datagram", submit):
            pacer = pacing.AbsolutePacer(0, 1, 0.0001, state,
                lambda deadline: clock.ns >= deadline * 1e9, stop)
            self.assertTrue(pacer.send(None, b"x", None))
            clock.ns += 5_000_000
            for _ in range(60):
                self.assertTrue(pacer.send(None, b"x", None))
            # 暂停后的几包立即补发，但任何包都不能早于原计划；追上后恢复等待。
            self.assertTrue(all(b - a < 100_000 for a, b in zip(starts[1:4], starts[2:5])))
            self.assertTrue(all(at >= index * 100_000 for index, at in enumerate(starts)))
            self.assertLess(starts[-1] - 60 * 100_000, 10_000)
            self.assertGreater(state["late_max"], 0.004)
            # 截止时即使还有落后的计划包，也不延长实验窗口补发。
            clock.ns = 1_000_000_000
            self.assertFalse(pacer.send(None, b"x", None))
            self.assertEqual(state["submitted"], 61)


class PolicyTests(unittest.TestCase):
    def test_prepared_snapshot_is_reused(self):
        helpers = load_auto_helpers()
        masses = (1 << 50, 3 << 50)
        snapshot = dict(state_id=7, weights=(0.25, 0.75), masses=masses)
        self.assertIs(helpers['kernel_snapshot'](snapshot), snapshot)

    def test_policy_preserves_tiny_protected_probabilities_exactly(self):
        helpers = load_auto_helpers()
        _, weights = prepare_discrete((1e-80, 0.2, 0.8))
        result = helpers["kernel_snapshot"](dict(state_id=7, weights=weights))
        self.assertEqual(tuple(mass / (1 << 52) for mass in result["masses"]), weights)
        self.assertEqual(sum(result["masses"]), 1 << 52)
        self.assertGreater(result["masses"][0], 0)

    def test_failed_complete_request_is_not_retried(self):
        helpers = load_auto_helpers()
        control = Mock()
        control.publish_mab_policy.side_effect = RuntimeError("reply lost")
        with self.assertRaises(RuntimeError):
            helpers["publish_policy"](control, dict(state_id=7, masses=(1 << 51, 1 << 51)))
        control.publish_mab_policy.assert_called_once()
        helpers["_command"].assert_not_called()

    def test_commit_uses_kernel_timestamp_not_reply_time(self):
        helpers = load_auto_helpers()
        control = Mock()
        control.publish_mab_policy.return_value = "published_us=12345000"
        self.assertEqual(helpers["publish_policy"](control, dict(state_id=1, masses=(1 << 52,))), 12.345)

    def test_complete_binary_distribution_preserves_every_mass(self):
        helpers = load_auto_helpers()
        for count in (1, 256, 4096):
            control = Mock()
            control.publish_mab_policy.return_value = "published_us=1"
            _, weights = prepare_discrete([1e-80] * (count - 1) + [1.0])
            snapshot = helpers["kernel_snapshot"](dict(state_id=0xffffffff, weights=weights))
            helpers["publish_policy"](control, snapshot)
            control.publish_mab_policy.assert_called_once()
            payload = control.publish_mab_policy.call_args.args[0]
            self.assertEqual(len(payload), 16 + 8 * count)
            self.assertEqual(struct.unpack_from("<4I", payload), (1, 0xffffffff, count, 0))
            self.assertEqual(struct.unpack_from(f"<{count}Q", payload, 16), snapshot["masses"])
        helpers["_command"].assert_not_called()

    def test_invalid_policy_is_rejected_before_any_request(self):
        helpers, control = load_auto_helpers(), Mock()
        invalid = [dict(state_id=-1, masses=(1 << 52,)),
                   dict(state_id=1 << 32, masses=(1 << 52,)),
                   dict(state_id=True, masses=(1 << 52,))]
        invalid += [dict(state_id=1, masses=masses) for masses in (
            (), (0,), (-1, (1 << 52) + 1), (float(1 << 52),), (1 << 52,) + (0,) * 4096)]
        for snapshot in invalid:
            with self.assertRaises(ValueError):
                helpers["publish_policy"](control, snapshot)
        control.publish_mab_policy.assert_not_called()

    def test_malformed_commit_reply_is_not_accepted_or_retried(self):
        helpers = load_auto_helpers()
        for reply in (None, "OK", "published_us=-1", "published_us=1 extra", "published_us=1=2"):
            control = Mock()
            control.publish_mab_policy.return_value = reply
            with self.assertRaises(RuntimeError):
                helpers["publish_policy"](control, dict(state_id=1, masses=(1 << 52,)))
            control.publish_mab_policy.assert_called_once()


class NetlinkPolicyTests(unittest.TestCase):
    def make_client(self):
        tree = ast.parse((ROOT / "network/kernel/netlink.py").read_text(encoding="utf-8"))
        tree.body = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "NetlinkClient"]
        scope = dict(GenericNetlinkSocket=object, NetlinkMessageFormat=dict, VERSION_NR=1,
                     NLM_F_REQUEST=1, threading=threading,
                     tm=SimpleNamespace(NetlinkMessageType=SimpleNamespace(CMD_NATIVE_TRANSPORT=37)))
        exec(compile(tree, "netlink-policy-offline", "exec"), scope)
        cls = scope["NetlinkClient"]
        client = cls.__new__(cls)
        client._request_lock = threading.Lock()
        client.prid = 101
        client.nlm_request = Mock()
        return client

    def test_single_request_carries_command_binary_and_exact_length(self):
        client = self.make_client()
        reply = Mock()
        reply.get_attr.return_value = "published_us=123"
        client.nlm_request.return_value = [reply]
        payload = struct.pack("<4IQ", 1, 0, 1, 0, 1 << 52)
        self.assertEqual(client.publish_mab_policy(payload), "published_us=123")
        client.nlm_request.assert_called_once()
        message = client.nlm_request.call_args.args[0]
        self.assertEqual(message["cmd"], 37)
        self.assertEqual(dict(message["attrs"]), dict(RLINK_ATTR_STR="mab-auto-policy",
                         RLINK_ATTR_DATA=payload, RLINK_ATTR_LEN=24))

    def test_error_or_ambiguous_response_has_no_second_request(self):
        for response in ([], [Mock(), Mock()], RuntimeError("reply lost")):
            client = self.make_client()
            if isinstance(response, Exception):
                client.nlm_request.side_effect = response
            else:
                client.nlm_request.return_value = response
            with self.assertRaises(RuntimeError):
                client.publish_mab_policy(b"payload")
            client.nlm_request.assert_called_once()


class LedgerTests(unittest.TestCase):
    def test_delayed_record_uses_historical_model_and_partial_tail_is_not_learned(self):
        paths = [SimpleNamespace(path_id=1), SimpleNamespace(path_id=2)]
        sm = SimpleNamespace(epoch_base=0, sync_monotonic=10.0, sync_timestamp=1000000,
            sim_graph=SimpleNamespace(available_paths=paths), results=Mock(),
            record_fixed_batch=Mock(), path_probability_observer=None,
            simulator_params=SimpleNamespace(sampling_mode="independent"))
        old = dict(state_id=3, feedback_epoch=2, probabilities=(0.25, 0.75), weights=(0.25, 0.75))
        old['sending_probabilities'] = SendingProbabilities({'path1': 0.25, 'path2': 0.75})
        traffic = SimpleNamespace(simulator=sm, snapshots={3: old}, path_bandit=True, dynamic=False,
                                  completed_events=0, complete_batches=0, batch_size=60)
        row = dict(epoch=1, path_index=1, state_id=3, sampled=60,
                   start_us=10001000, end_us=10006900, selection_us=0)
        apply_batch_record(traffic, row)
        self.assertEqual(sm.record_fixed_batch.call_args.kwargs["model_version"], 3)
        self.assertIs(sm.record_fixed_batch.call_args.args[1], old['sending_probabilities'])
        apply_batch_record(traffic, dict(row, epoch=2, sampled=17, start_us=10007000))
        self.assertEqual(sm.record_fixed_batch.call_count, 1)
        self.assertEqual((traffic.complete_batches, traffic.completed_events), (1, 2))
        self.assertEqual(sm.results.record_sampling.call_args.args, (2, 17, 17, 0, False))


if __name__ == "__main__":
    unittest.main()
