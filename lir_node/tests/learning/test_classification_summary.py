"""二元标签汇总的口径回归；仅显式运行时执行。"""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from learning.results.classification import summarize_classification
from learning.results.recorder import ResultRecorder


def batch(sampled, oracle, *, complete=True):
    return dict(path_edges=tuple(oracle), sampled_losses=sampled, oracle_losses=oracle,
                sampling_complete=complete)


class ClassificationSummaryTests(unittest.TestCase):
    def test_confusion_and_missing_observations_have_distinct_denominators(self):
        rows = {1: batch(dict(a=1.0, b=0, c=1, d=0), dict(a=0, b=1, c=1, d=0, e=1))}
        result = summarize_classification(rows, {1}, oracle_tracking=True)
        counts = result['counts']
        self.assertEqual([counts[k] for k in ('tp', 'tn', 'fp', 'fn')], [1, 1, 1, 1])
        self.assertEqual(counts['errors'], 2)
        self.assertEqual(counts['compared_segments'], 4)
        self.assertEqual(counts['eligible_segments'], 5)
        self.assertEqual(counts['missing_sampled_labels'], 1)
        self.assertEqual(result['rates'], dict(error_rate=0.5, false_positive_rate=0.5,
                                             false_negative_rate=0.5, comparison_coverage=0.8))

    def test_only_complete_applied_batches_are_included(self):
        rows = {1: batch(dict(a=1), dict(a=0)),
                2: batch(dict(a=1), dict(a=0), complete=False),
                3: batch(dict(a=1), dict(a=0))}
        # for_learning 只是接收意图，不能替代实际 applied 集合。
        rows[3]['feedback_used_for_learning'] = True
        result = summarize_classification(rows, {1, 2}, oracle_tracking=True)
        counts = result['counts']
        self.assertEqual(counts['fp'], 1)
        self.assertEqual(counts['included_batches'], 1)
        self.assertEqual(counts['excluded_incomplete_batches'], 1)
        self.assertEqual(counts['excluded_not_applied_batches'], 1)
        self.assertIsNone(result['rates']['false_negative_rate'])

    def test_unavailable_invalid_and_empty_are_not_zero_error_evidence(self):
        disabled = summarize_classification({}, set(), oracle_tracking=False)
        self.assertFalse(disabled['available'])
        self.assertEqual(disabled['reason'], 'oracle_tracking_disabled')
        self.assertIsNone(disabled['counts'])
        rows = {1: batch(dict(a=0.5, b=0, c=0), dict(a=0, b=float('nan'), c=None, d=1))}
        result = summarize_classification(rows, {1}, oracle_tracking=True)
        self.assertFalse(result['available'])
        self.assertEqual(result['counts']['invalid_labels'], 2)
        self.assertEqual(result['counts']['missing_oracle_labels'], 1)
        self.assertEqual(result['counts']['missing_sampled_labels'], 1)
        self.assertIsNone(result['rates']['error_rate'])
        empty = summarize_classification({}, set(), oracle_tracking=True)
        self.assertEqual(empty['reason'], 'no_comparable_labels')
        self.assertIsNone(empty['rates']['comparison_coverage'])
        json.dumps(result, allow_nan=False)

    def test_export_stores_sampled_errors_even_when_learning_uses_oracle(self):
        recorder = ResultRecorder.__new__(ResultRecorder)
        recorder.sm = SimpleNamespace(
            simulator_params=SimpleNamespace(learning_loss_source='oracle', oracle_tracking=True,
                                             minimum_delivery_ratio=0.9475, feedback_update_mode='batch_level',
                                             sampling_mode='independent', fixed_batch_packets=0,
                                             full_correlated_samples_per_batch=0),
            sim_graph=SimpleNamespace(available_paths=[]))
        recorder.batches = {1: batch(dict(a=0), dict(a=1))}
        recorder.batches[1]['learning_losses'] = dict(a=1)
        recorder.applied_feedbacks, recorder.archived_feedbacks = {1}, set()
        recorder.feedbacks = {1: {}}
        recorder.probabilities, recorder.learning = None, []
        recorder.ready_order, recorder.debug = True, False
        recorder.probability_columns = {}
        with TemporaryDirectory() as output, patch('learning.algorithms.numerics.learning_policy', return_value={}):
            for _ in range(2):
                recorder.write(output, partial=True)
                summary = json.loads((Path(output) / 'experiment_summary.json').read_text(encoding='utf-8'))
                self.assertTrue(summary['learning_loss']['partial'])
                self.assertEqual(summary['learning_loss']['classification']['counts']['fn'], 1)


if __name__ == '__main__':
    unittest.main()
