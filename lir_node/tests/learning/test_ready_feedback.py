"""就绪顺序反馈的离线回归；仅显式运行时执行，不创建真实网络通道。"""
import json
from pathlib import Path
import struct
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from dataclasses import FrozenInstanceError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from learning.batching.ledger import BatchLedger, SendingProbabilities
from learning.results.recorder import ResultRecorder
from network.kernel.feedback_codec import decode_reply, decode_timing, MabFeedbackError


def response(epochs=(156, 150), *, version=2, strategy=0, timing_epochs=None, oracle_epochs=None):
    """生成不同顺序的计数及扩展，检查跨载荷的 epoch 对应关系。"""
    data = struct.pack("<I", len(epochs))
    for epoch in epochs:
        data += struct.pack("<5I", epoch, 6000, 1, 10, 10)
    timing = b""
    for epoch in epochs if timing_epochs is None else timing_epochs:
        timing += struct.pack("<6I3Q5I", 2, epoch, 1, 1, 0, 0, 1000, 900, 100, 100, 100, 80, 10, 1)
    attrs = dict(RLINK_ATTR_MAB_VERSION=version, RLINK_ATTR_MAB_STATUS=0,
                 RLINK_ATTR_MAB_STRATEGY=strategy, RLINK_ATTR_MAB_EPOCH=epochs[0],
                 RLINK_ATTR_MAB_REASON=0, RLINK_ATTR_MAB_WAIT_US=0,
                 RLINK_ATTR_LEN=len(data), RLINK_ATTR_DATA=data, RLINK_ATTR_MAB_TIMING=timing)
    if strategy == 0:
        oracle = struct.pack("<2I", 1, len(epochs)) + b"a" * 32 + b"b" * 64
        for epoch in epochs if oracle_epochs is None else oracle_epochs:
            oracle += struct.pack("<4I", epoch, 1, 1, 10)
        attrs["RLINK_ATTR_MAB_ORACLE"] = oracle
    return SimpleNamespace(get_attr=attrs.get)


class ReadyReplyTests(unittest.TestCase):
    def test_fixed_and_path_accept_noncontiguous_decreasing_epochs(self):
        for strategy in (0, 2):
            reply = decode_reply(response(strategy=strategy), strategy, ready_order=True)
            self.assertEqual(list(reply.timings), [156, 150])
            if strategy == 0:
                self.assertEqual(list(reply.oracle), [156, 150])

    def test_versions_cannot_silently_change_order(self):
        with self.assertRaises(MabFeedbackError):
            decode_reply(response(), 0)
        with self.assertRaises(MabFeedbackError):
            decode_reply(response(version=1), 0, ready_order=True)
        with self.assertRaises(MabFeedbackError):
            decode_reply(response(version=1), 0)
        self.assertEqual(decode_reply(response((150, 151), version=1), 0).epoch, 150)

    def test_duplicate_and_misaligned_extensions_are_rejected(self):
        for message in (response((150, 150)), response(timing_epochs=(150, 156)),
                        response(oracle_epochs=(150, 156))):
            with self.assertRaises(MabFeedbackError):
                decode_reply(message, 0, ready_order=True)


class RtoTimingTests(unittest.TestCase):
    """校验内核双向 RTO 调整契约，同时保留历史标记和实际超时边界检查。"""
    @staticmethod
    def payload(reason, final, history=1, settled=1000001):
        return struct.pack("<6I3Q5I", 2, 156, reason, 1, 0 if reason == 1 else 1,
                           0, 1000000, settled, 100, 100000, final, 50000, 10, history)

    def test_rto_can_decrease_stay_equal_or_increase(self):
        for reason in (1, 2, 4):
            for final in (80000, 100000, 120000):
                for history in (0, 1):
                    with self.subTest(reason=reason, final=final, history=history):
                        timing = decode_timing(self.payload(reason, final, history), 156, 1,
                                               segment_level=reason == 4)[156]
                        self.assertEqual(timing['rto_initial_us'], [100000])
                        self.assertEqual(timing['rto_final_us'], [final])

    def test_invalid_history_flag_is_still_rejected(self):
        with self.assertRaisesRegex(MabFeedbackError, 'history flag'):
            decode_timing(self.payload(2, 80000, history=2), 156, 1)

    def test_timeout_must_still_follow_actual_deadline(self):
        for settled in (999999, 1000000):
            with self.subTest(settled=settled), self.assertRaises(MabFeedbackError):
                decode_timing(self.payload(2, 80000, settled=settled), 156, 1)


class ReadyLedgerTests(unittest.TestCase):
    def test_batches_share_frozen_model_but_new_version_cannot_change_history(self):
        source = {'edge': 0.2}
        old = SendingProbabilities(source)
        source['edge'] = 0.8
        with self.assertRaises(TypeError):
            old['edge'] = 0.8
        with self.assertRaises(FrozenInstanceError):
            old._values = source
        ledger = BatchLedger(ready_order=True)
        for epoch, snapshot in ((1, old), (2, old), (3, SendingProbabilities(source))):
            batch = ledger.begin(epoch, object(), 10, snapshot)
            self.assertIs(batch.probabilities, snapshot)
            ledger.complete(epoch, 10, 10)
        for epoch, expected in ((3, 0.8), (2, 0.2), (1, 0.2)):
            item = SimpleNamespace(epoch_id=epoch)
            ledger.settle(item)
            self.assertEqual(item.send_probabilities['edge'], expected)
        for invalid in ({}, {'edge': 0}, {'edge': -0.1}, {'edge': float('nan')}, {'edge': 1.1}):
            with self.assertRaises(ValueError):
                SendingProbabilities(invalid)

    def test_historical_snapshot_and_exactly_once_retirement(self):
        ledger = BatchLedger(ready_order=True)
        first, second = object(), object()
        for epoch, path, probability in ((1, first, 0.2), (2, second, 0.8)):
            snapshot = {"edge": probability}
            ledger.begin(epoch, path, 10, snapshot)
            snapshot["edge"] = 0.5
            ledger.complete(epoch, 10, 10)
        later = SimpleNamespace(epoch_id=2)
        ledger.settle(later)
        self.assertIs(later.retrieved_epoch_selected_path, second)
        self.assertEqual(later.send_probabilities["edge"], 0.8)
        self.assertEqual(list(ledger.pending), [1])
        with self.assertRaises(RuntimeError):
            ledger.settle(later)
        earlier = SimpleNamespace(epoch_id=1)
        ledger.settle(earlier)
        self.assertEqual(earlier.send_probabilities["edge"], 0.2)
        self.assertEqual((ledger.settled, ledger.pending_packets), (2, 0))

    def test_legacy_ledger_keeps_order_and_ready_mode_rejects_unsent(self):
        for ready in (False, True):
            ledger = BatchLedger(ready_order=ready)
            ledger.begin(1, object(), 10, {"edge": 1.0})
            ledger.complete(1, 10, 10)
            ledger.begin(2, object(), 10, {"edge": 1.0})
            with self.assertRaises(RuntimeError):
                ledger.ready(2)
            ledger.complete(2, 10, 10)
            if ready:
                self.assertEqual(ledger.ready(2).epoch, 2)
            else:
                with self.assertRaises(RuntimeError):
                    ledger.ready(2)


def recorder_fixture():
    edge = SimpleNamespace(description="edge", explore_probabilities=[1.0])
    path = SimpleNamespace(path_id=1, edges=[edge], validate_feedback=lambda *args: None)
    sm = SimpleNamespace(batches=BatchLedger(ready_order=True), sim_graph=SimpleNamespace(edges=[edge]),
                         simulator_params=SimpleNamespace(oracle_tracking=False, sampling_mode="independent"), sync_monotonic=0.0)
    recorder = ResultRecorder(sm)
    recorder.initialize()
    for epoch in (1, 2):
        recorder.begin_batch(epoch, path, 1.0, target_samples=10, selection_at_seconds=0.0)
    return recorder, path


def feedback(epoch):
    return SimpleNamespace(epoch_id=epoch, expected_ack_counts=[10], retrieved_ack_counts=[10],
                           number_of_sample_nodes=1, sending_time_elapsed=1000)


class ReadyResultTests(unittest.TestCase):
    def test_path_json_and_column_names_reuse_without_changing_output(self):
        recorder, path = recorder_fixture()
        self.assertEqual(recorder.batches[1]['path_edges'], ('edge',))
        self.assertIs(recorder.batches[1]['path_edges'], recorder.batches[2]['path_edges'])
        with patch('learning.results.recorder.json.dumps', side_effect=AssertionError):
            recorder.begin_batch(3, path, 2.0, target_samples=10, selection_at_seconds=1.0)
        self.assertEqual(recorder.learning[0]['probability_edge_edge'], 1.0)
        self.assertIn('probability_edge_edge', recorder._learning_columns())
        # 同编号的另一条路径对象不能误用前一次图对象的编码。
        replacement = SimpleNamespace(path_id=path.path_id, edges=[SimpleNamespace(description='other')])
        recorder.begin_batch(4, replacement, 2.0, target_samples=10, selection_at_seconds=1.0)
        self.assertEqual(recorder.batches[4]['path_edges'], ('other',))
        self.assertEqual(recorder.batches[1]['path_edges'], ('edge',))

    def test_model_state_increases_when_feedback_epoch_decreases(self):
        recorder, path = recorder_fixture()
        for epoch in (2, 1):
            recorder.receive_feedback(feedback(epoch), path)
            recorder.update([(epoch, {"edge": 0.0})], 0.001)
        self.assertEqual(recorder.applied_feedbacks, {1, 2})
        self.assertEqual((recorder.state_id, recorder.last_feedback_epoch), (2, 1))
        self.assertEqual([list(row["feedback_epochs"]) for row in recorder.learning], [[], [2], [1]])
        # 内核账本晚到，仍可以引用更新前的已发布模型，其最后反馈编号大于当前最后编号。
        recorder.begin_batch(3, path, 2.0, target_samples=10, model_state=(1, 2), selection_at_seconds=1.0)
        with self.assertRaises(ValueError):
            recorder.begin_batch(4, path, 2.0, target_samples=10, model_state=(1, 1), selection_at_seconds=1.0)
        with self.assertRaises(ValueError):
            recorder.receive_feedback(feedback(2), path)
        with self.assertRaises(ValueError):
            recorder.update([(2, {"edge": 0.0})], 0.001)

    def test_older_unlearned_feedback_can_be_archived(self):
        recorder, path = recorder_fixture()
        recorder.receive_feedback(feedback(2), path)
        recorder.update([(2, {"edge": 0.0})], 0.001)
        recorder.receive_feedback(feedback(1), path)
        recorder.archive_feedback(1)
        self.assertEqual(recorder.archived_feedbacks, {1})
        with self.assertRaises(ValueError):
            recorder.update([(1, {"edge": 0.0})], 0.001)
        with self.assertRaises(ValueError):
            recorder.archive_feedback(2)


if __name__ == "__main__":
    unittest.main()
