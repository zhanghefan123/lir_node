"""Full 的纯估计与解码边界；本次只编写，不运行。"""
import ast
from pathlib import Path
import struct
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from learning.algorithms.full_correlated import observations
from learning.algorithms.link_feedback import feedback_observations
from learning.algorithms.sampling import validate_options, batch_packets, sampled_packets
from network.kernel.feedback_codec import decode_reply, FeedbackReader, FeedbackStatus, MabFeedbackError
from network.kernel.feedback import RetrievedFixedBatchFeedback, RetrievedDynamicBatchFeedback
from learning.sender_bridge import apply_batch_record


def params(**changes):
    values = dict(sampling_mode="full_correlated", fixed_batch_packets=120,
                  full_correlated_samples_per_batch=30,
                  number_of_pkts_per_link_or_batch_size=30, feedback_update_mode="batch_level",
                  osmd_mode="standard", learning_rate_mode="constant", learning_loss_source="sampled")
    values.update(changes)
    return SimpleNamespace(**values)


def make_feedback(values, n=30, business=120):
    return SimpleNamespace(sampling_mode="full_correlated", expected_ack_counts=[n]*len(values),
        retrieved_ack_counts=values, number_of_sample_nodes=len(values), business_packets=business,
        sampled_data_packets=n)


def path(nodes):
    return SimpleNamespace(edges=[SimpleNamespace(description=f"e{i}") for i in range(nodes)])


class FullCorrelatedTests(unittest.TestCase):
    def test_budget_is_data_not_ack_count(self):
        validate_options(params(), automatic_fixed=True)
        self.assertEqual(batch_packets(params(), 4), 120)
        self.assertEqual(sampled_packets(params(), 4), 30)
        # 全业务采样合法，不强行限制 ACK 请求数等于业务包数。
        validate_options(params(full_correlated_samples_per_batch=120), automatic_fixed=True)
        with self.assertRaises(ValueError):
            validate_options(params(), automatic_fixed=False)
        for changes in (dict(full_correlated_samples_per_batch=121), dict(sampling_mode="unsupported"),
                        dict(feedback_update_mode="segment_level"), dict(full_correlated_samples_per_batch=True)):
            with self.assertRaises(ValueError):
                validate_options(params(**changes), automatic_fixed=True)

    def test_shared_prefix_and_internal_loss(self):
        result, _ = observations(make_feedback([18]*4), path(4))
        self.assertEqual(result, dict(e0=0.4, e1=0.0, e2=0.0, e3=0.0))
        result, _ = observations(make_feedback([30, 24, 24, 24]), path(4))
        self.assertAlmostEqual(result["e1"], 0.2)
        self.assertEqual(result["e2"], 0.0)
        f, p = make_feedback([27, 24, 23, 23]), path(4)
        self.assertIs(feedback_observations(f, p), feedback_observations(f, p))

    def test_dynamic_uses_threshold_not_fixed_quota(self):
        p = params(fixed_batch_packets=0, full_correlated_samples_per_batch=0,
                   min_ack_for_rtt_estimation=30)
        validate_options(p, automatic_fixed=False, automatic_dynamic=True)
        # 相同的零配额不能误用在 Fixed，动态也不能带上固定 B/N。
        with self.assertRaises(ValueError):
            validate_options(p, automatic_fixed=True)
        with self.assertRaises(ValueError):
            validate_options(params(), automatic_fixed=False, automatic_dynamic=True)
        for threshold in (0, True, 60001):
            p.min_ack_for_rtt_estimation = threshold
            with self.assertRaises(ValueError):
                validate_options(p, automatic_fixed=False, automatic_dynamic=True)

    def test_dynamic_shared_counts_do_not_multiply_sample_packets(self):
        tree = ast.parse((ROOT / "network/kernel/mab.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MabCommands")
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "decode_dynamic_feedback")
        method.decorator_list = []
        scope = dict(FeedbackReader=FeedbackReader, FeedbackStatus=FeedbackStatus, MabFeedbackError=MabFeedbackError,
                     rfm=SimpleNamespace(RetrievedDynamicBatchFeedback=RetrievedDynamicBatchFeedback))
        exec(compile(ast.Module(body=[method], type_ignores=[]), "dynamic-full-decoder", "exec"), scope)
        # n=30 是停采阈值，最终 N=40、ACK 请求=80；收尾业务不受 N 的 60000 上限限制。
        data = struct.pack('<10I', 9, 100, 200, 40, 70000, 2, 40, 40, 30, 40)
        attrs = dict(RLINK_ATTR_MAB_VERSION=1, RLINK_ATTR_MAB_STATUS=0, RLINK_ATTR_MAB_STRATEGY=1,
                     RLINK_ATTR_MAB_EPOCH=9, RLINK_ATTR_MAB_REASON=0, RLINK_ATTR_MAB_WAIT_US=0,
                     RLINK_ATTR_LEN=len(data), RLINK_ATTR_DATA=data)
        reply = decode_reply(SimpleNamespace(get_attr=attrs.get), 1, full_correlated=True)
        feedback = scope['decode_dynamic_feedback'](reply)
        self.assertEqual(feedback.sampled_data_packets, 40)
        self.assertEqual(sum(feedback.expected_ack_counts), 80)
        self.assertEqual(feedback.business_packets, 70040)
        self.assertEqual(observations(feedback, path(2))[0], dict(e0=0.0, e1=0.25))
        # 相同载荷在 independent 下必须拒绝；每目标期望数不同也必须拒绝。
        independent = decode_reply(SimpleNamespace(get_attr=attrs.get), 1)
        with self.assertRaises(MabFeedbackError):
            scope['decode_dynamic_feedback'](independent)
        attrs['RLINK_ATTR_DATA'] = struct.pack('<10I', 9, 100, 200, 40, 70000, 2, 40, 40, 30, 35)
        malformed = decode_reply(SimpleNamespace(get_attr=attrs.get), 1, full_correlated=True)
        with self.assertRaises(MabFeedbackError):
            scope['decode_dynamic_feedback'](malformed)

    def test_dynamic_ledger_accepts_actual_sample_count_below_cap(self):
        route = path(2)
        route.path_id = 1
        recorder = Mock()
        recorder.batches = {}
        recorder.begin_batch.side_effect = lambda epoch, *args, **kwargs: recorder.batches.setdefault(epoch, {})
        sm = SimpleNamespace(epoch_base=0, sync_monotonic=10.0, sync_timestamp=1000000,
            sim_graph=SimpleNamespace(available_paths=[route]), results=recorder,
            record_fixed_batch=Mock(), path_probability_observer=None,
            simulator_params=params(fixed_batch_packets=0, full_correlated_samples_per_batch=0))
        snapshot = dict(state_id=0, feedback_epoch=0, weights=(1.0,), sending_probabilities={'e0': 1.0, 'e1': 1.0})
        traffic = SimpleNamespace(simulator=sm, snapshots={0: snapshot}, dynamic=True,
                                  completed_events=0, complete_batches=0, batch_size=60000)
        row = dict(epoch=1, path_index=0, state_id=0, sampled=40, sample_packets=40, ack_requests=80,
                   start_us=10001000, end_us=10006900, selection_us=0)
        apply_batch_record(traffic, row)
        self.assertEqual(recorder.batches[1]['sample_packets'], 40)
        self.assertEqual(recorder.batches[1]['ack_requests'], 80)
        self.assertIsNone(recorder.begin_batch.call_args.args[4])
        self.assertEqual(traffic.complete_batches, 1)
        with self.assertRaises(RuntimeError):
            apply_batch_record(traffic, dict(row, epoch=2, ack_requests=40))

    def test_zero_invalid_tail_single_and_long_paths(self):
        result, rows = observations(make_feedback([0]*4), path(4))
        self.assertEqual(result, dict(e0=1.0))
        self.assertEqual([r["state"] for r in rows], ["observed"]+["unknown"]*3)
        result, rows = observations(make_feedback([10, 12, 0, 0]), path(4))
        self.assertNotIn("e1", result)
        self.assertEqual(rows[1]["state"], "invalid")
        self.assertEqual(observations(make_feedback([0]*4, n=0, business=3), path(4))[0], {})
        self.assertEqual(observations(make_feedback([3], n=4, business=7), path(1))[0], dict(e0=0.25))
        self.assertEqual(len(observations(make_feedback([1]*254, n=1), path(254))[0]), 254)
        f = make_feedback([20]*4)
        f.expected_ack_counts[2] = 29
        with self.assertRaises(ValueError):
            observations(f, path(4))

    def test_wire_shared_counts_and_mode_isolation(self):
        body = struct.pack("<6I", 1, 9, 12000, 4, 120, 30)
        body += struct.pack("<8I", *([30, 30]*4))
        timing = struct.pack("<6I3Q", 2, 9, 1, 4, 0, 0, 1000, 2000, 500)
        timing += struct.pack("<5I", 100, 100, 50, 30, 0)*4
        attrs = dict(RLINK_ATTR_MAB_VERSION=2, RLINK_ATTR_MAB_STATUS=0, RLINK_ATTR_MAB_STRATEGY=0,
                     RLINK_ATTR_MAB_EPOCH=9, RLINK_ATTR_MAB_REASON=0, RLINK_ATTR_MAB_WAIT_US=0,
                     RLINK_ATTR_LEN=len(body), RLINK_ATTR_DATA=body, RLINK_ATTR_MAB_TIMING=timing)
        reply = decode_reply(SimpleNamespace(get_attr=attrs.get), 0, ready_order=True, full_correlated=True)
        tree = ast.parse((ROOT / "network/kernel/mab.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MabCommands")
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "decode_fixed_feedback")
        method.decorator_list = []
        scope = dict(FeedbackReader=FeedbackReader, FeedbackStatus=FeedbackStatus, MabFeedbackError=MabFeedbackError,
                     rfm=SimpleNamespace(RetrievedFixedBatchFeedback=RetrievedFixedBatchFeedback))
        exec(compile(ast.Module(body=[method], type_ignores=[]), "full-decoder", "exec"), scope)
        records, _, _ = scope["decode_fixed_feedback"](reply, ready_order=True)
        self.assertEqual(records[0].sampling_mode, "full_correlated")
        self.assertEqual((records[0].business_packets, records[0].sampled_data_packets), (120, 30))
        self.assertEqual(sum(records[0].expected_ack_counts), 120)
        with self.assertRaises(MabFeedbackError):
            decode_reply(SimpleNamespace(get_attr=attrs.get), 0, ready_order=True, segment_level=True, full_correlated=True)
        records[0].expected_ack_counts[1] = 29
        with self.assertRaises(ValueError):
            observations(records[0], path(4))


if __name__ == "__main__":
    unittest.main()
