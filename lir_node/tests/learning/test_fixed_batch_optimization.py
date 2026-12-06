"""验证优化后的分解顺序、微小概率和反馈兼容接口；仅显式运行时执行。"""
import ast
from dataclasses import dataclass
from itertools import product
import math
from pathlib import Path
import random
import struct
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from learning.models.flow_index import get_flow_index
from learning.algorithms import osmd
from learning.algorithms import probabilities as pm
from learning.algorithms.probabilities import (
    mix_uniform, mix_uniform_sparse_masses, minimum_mass, prepare_discrete)
from learning.algorithms.numerics import SAMPLING_MASS, logsumexp, projection_log_terms
from learning.algorithms.numerics import learning_policy, validate_edge_flow_floor
from learning.algorithms import link_feedback
from learning.feedback import oracle, link
from learning.models import types as model_types
from learning.sender_bridge import model_snapshot
from network.kernel import feedback
from network.kernel.feedback_codec import FeedbackReader, FeedbackReply, FeedbackStatus, MabFeedbackError


@dataclass(eq=False)
class Edge:
    source: object
    current_edge_probability: float


def graph_for_layers(layers):
    """按候选顺序构造平行边链；同值路径次序会影响最终路径分布。"""
    groups = [[Edge(node, value) for value in values] for node, values in enumerate(layers)]
    paths = [SimpleNamespace(description=str(index), edges=edges)
             for index, edges in enumerate(product(*groups))]
    return SimpleNamespace(edges=[edge for group in groups for edge in group], available_paths=paths)


def reference_decomposition(graph):
    """保留优化前的全路径扫描作为回归参照，不使用新索引或剪枝逻辑。"""
    mapping = {}
    active_edges = sum(edge.current_edge_probability > 0 for edge in graph.edges)
    while active_edges:
        selected, smallest = None, math.inf
        for path in graph.available_paths:
            if not path.edges:
                continue
            value = min(edge.current_edge_probability for edge in path.edges)
            if 0 < value < smallest:
                selected, smallest = path, value
        if selected is None:
            break
        mapping[selected.description] = mapping.get(selected.description, 0.0) + smallest
        for edge in selected.edges:
            previous = edge.current_edge_probability
            edge.current_edge_probability -= smallest
            active_edges -= int(previous > 0 and edge.current_edge_probability == 0)
    total = math.fsum(mapping.values())
    if not math.isfinite(total) or abs(total - 1.0) > 1e-7:
        raise ValueError("invalid reference flow")
    return {path: value / total for path, value in mapping.items()}


class FlowIndexTests(unittest.TestCase):
    def test_ties_across_edges_choose_candidate_order_not_edge_order(self):
        graph = graph_for_layers([[0.5, 0.5], [0.5, 0.5]])
        graph.available_paths.reverse()
        self.assertEqual(get_flow_index(graph).decompose_sparse(), {0: 0.5, 3: 0.5})

    def test_edge_outside_available_paths_does_not_choose_flow(self):
        graph = graph_for_layers([[1.0], [1.0]])
        graph.edges.insert(0, Edge(99, 0.125))
        self.assertEqual(get_flow_index(graph).decompose_sparse(), {0: 1.0})
        self.assertEqual(graph.edges[0].current_edge_probability, 0.125)

    def test_equal_flows_preserve_candidate_tie_order(self):
        graph = graph_for_layers([[0.5, 0.5], [0.5, 0.5]])
        self.assertEqual(get_flow_index(graph).decompose_sparse(), {0: 0.5, 3: 0.5})

    def test_small_positive_path_is_not_pruned(self):
        tiny = 2.0 ** -80
        graph = graph_for_layers([[tiny, 1.0], [0.5, 0.5]])
        self.assertEqual(get_flow_index(graph).decompose_sparse()[0], tiny)

    def test_layered_flows_match_original_order_and_residuals(self):
        rng = random.Random(9017)
        for _ in range(64):
            layers = []
            for _ in range(4):
                counts = [rng.randrange(1, 1024) for _ in range(4)]
                layers.append([value / sum(counts) for value in counts])
            graph, original = graph_for_layers(layers), graph_for_layers(layers)
            actual = get_flow_index(graph).decompose_sparse()
            expected = {int(path): value for path, value in reference_decomposition(original).items()}
            self.assertEqual(list(actual.items()), list(expected.items()))
            self.assertEqual([edge.current_edge_probability for edge in graph.edges],
                             [edge.current_edge_probability for edge in original.edges])

    def test_index_reuses_structure_but_reads_new_batch_flow(self):
        graph = graph_for_layers([[0.5, 0.5], [0.5, 0.5]])
        index = get_flow_index(graph)
        index.decompose_sparse()
        for edge, value in zip(graph.edges, [0.25, 0.75, 0.5, 0.5]):
            edge.current_edge_probability = value
        self.assertIs(get_flow_index(graph), index)
        self.assertEqual(index.decompose_sparse(), {0: 0.25, 2: 0.25, 3: 0.5})
        graph._flow_index = None
        self.assertIsNot(get_flow_index(graph), index)

    def test_marginals_preserve_parallel_edges(self):
        graph = graph_for_layers([[0.5, 0.5], [0.5, 0.5]])
        self.assertEqual(get_flow_index(graph).marginals((0.125, 0.375, 0.25, 0.25)),
                         (0.5, 0.5, 0.375, 0.625))
        with self.assertRaises(ValueError):
            get_flow_index(graph).marginals((1.0,))

    def test_invalid_flow_still_fails(self):
        with self.assertRaises(ValueError):
            get_flow_index(graph_for_layers([[0.2], [0.3]])).decompose_sparse()


class SparseProbabilityTests(unittest.TestCase):
    def check_distribution(self, count, sparse):
        expected = mix_uniform([sparse.get(index, 0.0) for index in range(count)])
        masses = mix_uniform_sparse_masses(count, sparse)
        actual = tuple(mass / SAMPLING_MASS for mass in masses)
        self.assertEqual(actual, expected)
        self.assertEqual(masses, tuple(int(value * SAMPLING_MASS) for value in expected))
        self.assertEqual(sum(masses), SAMPLING_MASS)
        self.assertGreaterEqual(min(masses), minimum_mass(count))
        self.assertEqual(prepare_discrete(actual)[1], actual)

    def test_ties_subnormal_values_and_floor_adjustments_match_dense(self):
        for count in (1, 3, 16, 256, 4096):
            self.check_distribution(count, {count - 1: 1.0})
            self.check_distribution(count, dict(reversed([(index, 1.0) for index in range(count)])))
            if count > 1:
                self.check_distribution(count, {count - 1: 1.0, 0: float.fromhex('0x0.0000000000001p-1022')})
                self.check_distribution(count, {count - 1: 0.5, 0: 0.5})

    def test_random_sparse_flows_match_dense_bit_for_bit(self):
        rng = random.Random(44321)
        for _ in range(64):
            indices = rng.sample(range(256), rng.randrange(1, 17))
            self.check_distribution(256, {index: math.ldexp(rng.random(), rng.randrange(-1000, 1000))
                                          for index in indices})

    def test_invalid_sparse_weights_fail(self):
        for sparse in ({}, {0: 0.0}, {-1: 1.0}, {4: 1.0}, {0: -1.0},
                       {0: math.nan}, {0: math.inf}, {0.5: 1.0}):
            with self.assertRaises(ValueError):
                mix_uniform_sparse_masses(4, sparse)


class ProjectionReuseTests(unittest.TestCase):
    def test_cached_terms_match_both_original_passes_exactly(self):
        cases = [(), (-math.inf,), (0.0, -math.inf), (-1e12, -1e12 - 40), (0.0, -1000.0), (2.0, 2.0)]
        rng = random.Random(721)
        cases += [tuple(rng.uniform(-1000, 0) for _ in range(4)) for _ in range(100)]
        for values in cases:
            potential, shifted, normalizer = projection_log_terms(values)
            self.assertEqual(potential, logsumexp(values))
            if math.isfinite(potential):
                old_shifted = tuple(value - max(values) for value in values)
                self.assertEqual(shifted, old_shifted)
                self.assertEqual(normalizer, logsumexp(old_shifted))
        for invalid in ((math.nan,), (math.inf,), (0.0, math.nan)):
            with self.assertRaises(ValueError):
                projection_log_terms(invalid)

    def test_projection_matches_original_flows_and_recomputes_next_round(self):
        graph = graph_for_layers([[0.5, 0.5]] * 4)
        graph.candidate_flow = graph.padded_flow = None
        graph.topology_order = tuple(range(5))
        for index, edge in enumerate(graph.edges):
            edge.target = edge.source + 1
            edge.description = str(index)
            edge.explore_probabilities = []
        sm = SimpleNamespace(sim_graph=graph)
        outgoing = get_flow_index(graph).outgoing
        rng = random.Random(884)
        for _ in range(8):
            for edge in graph.edges:
                edge.log_weight = rng.uniform(-100, 0)
            # 独立保留优化前的两遍递推，比较分解前的每条边流，含浮点运算顺序。
            potentials = {node: -math.inf for node in graph.topology_order}
            potentials[4] = 0.0
            for node in reversed(graph.topology_order[:-1]):
                potentials[node] = logsumexp(edge.log_weight + potentials[edge.target]
                                             for edge in outgoing[node])
            flows = {node: -math.inf for node in graph.topology_order}
            flows[0] = 0.0
            expected = {}
            for node in graph.topology_order[:-1]:
                values = [edge.log_weight + potentials[edge.target] for edge in outgoing[node]]
                shifted = [value - max(values) for value in values]
                normalizer = logsumexp(shifted)
                for edge, value in zip(outgoing[node], shifted):
                    log_probability = flows[node] + value - normalizer
                    expected[edge] = math.exp(min(0.0, log_probability))
                    flows[edge.target] = logsumexp((flows[edge.target], log_probability))

            def decompose(current):
                self.assertEqual([edge.current_edge_probability for edge in graph.edges],
                                 [expected[edge] for edge in graph.edges])
                return get_flow_index(current.sim_graph).decompose_sparse()

            with patch.object(osmd, '_decompose_unprotected_flow', side_effect=decompose):
                osmd.projection_back_to_legal_plane(sm, 0, 4)
            self.assertEqual(sum(graph.sampling_distribution.masses), SAMPLING_MASS)


class FeedbackReuseTests(unittest.TestCase):
    def fixture(self):
        path = SimpleNamespace(edges=[SimpleNamespace(description='edge')], validate_feedback=Mock())
        feedback = SimpleNamespace(expected_ack_counts=[10], retrieved_ack_counts=[8],
                                   number_of_sample_nodes=1, retrieved_epoch_selected_path=path,
                                   send_probabilities={'edge': 1.0},
                                   oracle=dict(run_id='run', plan_hash='plan', version_packet_counts={1: 4, 2: 6}))
        sm = SimpleNamespace(run_id='run', fault_plan_owner='run', results=None,
            rectified_loss_calculating_type=model_types.RectifiedLossCalculateType.TYPE_SCALING,
            simulator_params=SimpleNamespace(oracle_tracking=True, minimum_delivery_ratio=0.9,
                                             learning_loss_source='sampled'),
            fault_plan=dict(hash='plan', snapshots=[dict(edges=[dict(edge_id='edge', drop_ppm=d, corrupt_ppm=c)])
                                                   for d, c in ((200000, 300000), (0, 0))]))
        return sm, feedback, path

    def test_oracle_and_learning_parse_once_and_keep_integer_weighting(self):
        sm, feedback, path = self.fixture()
        with patch.object(link_feedback, 'parse_link_feedback', wraps=link_feedback.parse_link_feedback) as parse:
            feedback.loss_diagnostics = oracle.loss_diagnostics(sm, feedback, path)
            with patch.object(link, 'update_link_model') as update:
                link.update_fixed_batch_feedback(sm, feedback)
            self.assertEqual(parse.call_count, 1)
        self.assertEqual(update.call_args.args[1], {'edge': 1 - 8 / 10})
        expected = (4 * (200000 * 1000000 + 800000 * 300000)) / (10 * 1000000000000)
        self.assertEqual(feedback.loss_diagnostics['oracle_failure_rates'], {'edge': expected})
        old_cache = sm.oracle_policy_cache
        oracle.loss_diagnostics(sm, feedback, path)
        self.assertIs(sm.oracle_policy_cache, old_cache)
        sm.fault_plan = dict(hash='new', snapshots=[dict(edges=[dict(edge_id='edge', drop_ppm=1000000, corrupt_ppm=0)])])
        feedback.oracle.update(plan_hash='new', version_packet_counts={1: 10})
        self.assertEqual(oracle.loss_diagnostics(sm, feedback, path)['oracle_failure_rates'], {'edge': 1.0})
        self.assertIsNot(sm.oracle_policy_cache, old_cache)

    def test_changed_counts_and_path_invalidate_observation_cache(self):
        _, feedback, path = self.fixture()
        first = link_feedback.feedback_observations(feedback, path)
        self.assertIs(link_feedback.feedback_observations(feedback, path), first)
        feedback.retrieved_ack_counts[0] = 5
        self.assertEqual(link_feedback.feedback_observations(feedback, path), {'edge': 0.5})
        other = SimpleNamespace(edges=[SimpleNamespace(description='other')], validate_feedback=Mock())
        self.assertEqual(link_feedback.feedback_observations(feedback, other), {'other': 0.5})


class PreparedSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.graph = graph_for_layers([[0.5, 0.5], [0.5, 0.5]])
        self.graph.candidate_flow = self.graph.padded_flow = None
        for index, edge in enumerate(self.graph.edges):
            edge.description = str(index)
            edge.explore_probabilities = []
        self.simulator = SimpleNamespace(sim_graph=self.graph)

    def commit(self, sparse):
        masses = mix_uniform_sparse_masses(len(self.graph.available_paths), sparse)
        probabilities = tuple(mass / SAMPLING_MASS for mass in masses)
        osmd._commit_edge_distribution(self.graph, probabilities, masses=masses)
        return masses, probabilities

    def test_snapshot_reuses_exact_tuples_without_requantization_or_marginal_sum(self):
        masses, probabilities = self.commit({0: 0.25, 3: 0.75})
        marginals = get_flow_index(self.graph).marginals(probabilities)
        with patch('learning.algorithms.probabilities.prepare_discrete', side_effect=AssertionError), \
                patch.object(get_flow_index(self.graph), 'marginals', side_effect=AssertionError), \
                patch.object(osmd, 'edge_sampling_marginals', side_effect=AssertionError):
            snapshot = model_snapshot(self.simulator, False, 7, 19)
        self.assertIs(snapshot['masses'], masses)
        self.assertIs(snapshot['weights'], probabilities)
        self.assertIs(snapshot['probabilities'], self.graph.sampling_distribution.edge_probabilities)
        self.assertEqual(snapshot['probabilities'], marginals)
        self.assertEqual((snapshot['state_id'], snapshot['feedback_epoch']), (7, 19))
        self.assertEqual(dict(snapshot['sending_probabilities']),
                         {edge.description: p for edge, p in zip(self.graph.edges, marginals)})

    def test_next_commit_keeps_old_snapshot_and_sending_denominator(self):
        self.commit({0: 0.25, 3: 0.75})
        old = model_snapshot(self.simulator, False, 7, 19)
        saved = dict(old)
        self.commit({0: 0.75, 3: 0.25})
        current = model_snapshot(self.simulator, False, 8, 16)
        self.assertEqual(old, saved)
        for name in ('masses', 'weights', 'probabilities'):
            self.assertIsNot(old[name], current[name])
            self.assertNotEqual(old[name], current[name])
        self.assertEqual(old['probabilities'], get_flow_index(self.graph).marginals(old['weights']))

    def test_missing_replaced_or_changed_state_cannot_publish_stale_snapshot(self):
        with self.assertRaises(ValueError):
            model_snapshot(self.simulator, False, 0, 0)
        self.commit({0: 1.0})
        self.graph.sampling_path_probabilities = tuple(list(self.graph.sampling_path_probabilities))
        with self.assertRaises(ValueError):
            model_snapshot(self.simulator, False, 1, 1)
        self.commit({0: 1.0})
        self.graph.edges[0].explore_probabilities[-1] *= 0.5
        with self.assertRaises(FloatingPointError):
            model_snapshot(self.simulator, False, 1, 1)

    def test_dimension_or_uncovered_edge_failure_invalidates_prepared_distribution(self):
        for probabilities, masses in (((0.25,) * 4, (SAMPLING_MASS,)),
                                      ((1.0,), (SAMPLING_MASS,)),
                                      ((1.0, 0.0, 0.0, 0.0), (SAMPLING_MASS, 0, 0, 0))):
            with self.subTest(probabilities=probabilities, masses=masses):
                self.commit({0: 1.0})
                with self.assertRaises(ValueError):
                    osmd._commit_edge_distribution(self.graph, probabilities, masses=masses)
                self.assertIsNone(self.graph.sampling_distribution)

    def test_path_bandit_and_special_flow_keep_previous_snapshot_conversion(self):
        weights = prepare_discrete((0.1, 0.2, 0.3, 0.4))[1]
        for path, probability in zip(self.graph.available_paths, weights):
            path.explore_probabilities = [probability]
        snapshot = model_snapshot(self.simulator, True, 3, 4)
        self.assertEqual(snapshot['weights'], weights)
        self.assertEqual(snapshot['probabilities'], weights)
        for model in ('candidate_flow', 'padded_flow'):
            with self.subTest(model=model):
                setattr(self.graph, model, object())
                mapping = {path.description: p for path, p in zip(self.graph.available_paths, weights)}
                with patch.object(osmd, 'set_current_edges_probability') as reset, \
                        patch.object(osmd, 'decompose_to_get_path_probabilities', return_value=mapping), \
                        patch.object(osmd, 'edge_sampling_marginals', return_value=(0.3, 0.7, 0.4, 0.6)) as marginal:
                    snapshot = model_snapshot(self.simulator, False, 3, 4)
                reset.assert_called_once_with(self.simulator)
                marginal.assert_called_once_with(self.graph, weights)
                self.assertEqual(snapshot['probabilities'], (0.3, 0.7, 0.4, 0.6))
                setattr(self.graph, model, None)


def mab_commands_without_runtime():
    """只加载命令类，避免导入节点配置和创建实际 Netlink 通道。"""
    tree = ast.parse((ROOT / "network/kernel/mab.py").read_text(encoding="utf-8"))
    definition = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "MabCommands")
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, definition], type_ignores=[]))
    namespace = dict(FeedbackStatus=FeedbackStatus, FeedbackReader=FeedbackReader,
                     MabFeedbackError=MabFeedbackError, rfm=feedback)
    exec(compile(module, "mab-command-regression", "exec"), namespace)
    return namespace["MabCommands"]()


class EdgeFlowApproximationTests(unittest.TestCase):
    def simulator(self):
        graph = graph_for_layers([[0.5, 0.5], [0.5, 0.5]])
        graph.candidate_flow = graph.padded_flow = None
        graph.topology_order = (0, 1, 2)
        for index, edge in enumerate(graph.edges):
            edge.target = edge.source + 1
            edge.description = str(index)
            edge.explore_probabilities = []
        return SimpleNamespace(sim_graph=graph, path_probability_observer=None,
                               simulator_params=SimpleNamespace(edge_flow_floor=1e-6, oracle_tracking=True))

    def test_nonunit_flow_normalization_and_residual_marginals(self):
        graph = graph_for_layers([[0.6, 0.6], [1.2]])
        mapping, marginals = get_flow_index(graph).decompose_edge_flow()
        self.assertEqual(mapping, {0: 0.5, 1: 0.5})
        self.assertEqual(marginals, (0.5, 0.5, 1.0))
        with self.assertRaises(ValueError):
            get_flow_index(graph_for_layers([[0.6, 0.6], [1.2]])).decompose_sparse()
        graph = graph_for_layers([[0.6, 0.6], [0.5, 0.5]])
        mapping, marginals = get_flow_index(graph).decompose_edge_flow()
        for actual, expected in zip(marginals, (0.6, 0.4, 0.5, 0.5)):
            self.assertAlmostEqual(actual, expected)
        self.assertAlmostEqual(sum(edge.current_edge_probability for edge in graph.edges), 0.2)
        # 这是离线回归参照，运行中的近似分支不做此重算。
        actual = get_flow_index(graph).marginals(tuple(mapping.get(i, 0.0) for i in range(4)))
        for left, right in zip(marginals, actual):
            self.assertAlmostEqual(left, right)

    def test_one_unit_floor_and_tie_order_without_uniform_mixture(self):
        self.assertEqual(pm.quantize_sparse_masses(4, {2: 1.0}), (1, 1, SAMPLING_MASS - 3, 1))
        third = SAMPLING_MASS // 3
        self.assertEqual(pm.quantize_sparse_masses(3, {2: 1.0, 1: 1.0, 0: 1.0}),
                         (third + 1, third, third))
        for count in (1, 3, 256, 4096):
            masses = pm.quantize_sparse_masses(count, {0: 1.0, count - 1: 1e-300})
            self.assertEqual(sum(masses), SAMPLING_MASS)
            self.assertTrue(all(type(value) is int and value >= 1 for value in masses))
        for bad in ({}, {0: 0.0}, {-1: 1.0}, {4: 1.0}, {0: -1.0}, {0: math.nan}):
            with self.assertRaises(ValueError):
                pm.quantize_sparse_masses(4, bad)

    def test_projection_initial_selection_and_snapshot_do_not_reapply_strict_floor(self):
        sm = self.simulator()
        index = get_flow_index(sm.sim_graph)
        with patch.object(index, 'marginals', side_effect=AssertionError), \
                patch.object(pm, 'mix_uniform_sparse_masses', side_effect=AssertionError), \
                patch.object(pm, 'prepare_discrete', side_effect=AssertionError):
            osmd.init_all_edges_probabilities(sm)
            initial = model_snapshot(sm, False, 0, 0)
            for edge, weight in zip(sm.sim_graph.edges, (0.0, -2000.0, 0.0, -2000.0)):
                edge.log_weight = weight
            osmd.projection_back_to_legal_plane(sm, 0, 2)
            current = model_snapshot(sm, False, 1, 7)
            self.assertEqual(min(current['masses']), 1)
            self.assertEqual(sum(current['masses']), SAMPLING_MASS)
            self.assertTrue(all(0 < p <= 1 for p in current['probabilities']))
            with patch.object(pm.random, 'randrange', return_value=SAMPLING_MASS - 1):
                selected = osmd.determine_current_epoch_selected_path(sm, {}, notify=False)
            self.assertIs(selected, sm.sim_graph.available_paths[-1])
            self.assertEqual(initial['probabilities'], (0.5,) * 4)
            self.assertEqual(dict(initial['sending_probabilities']), {str(i): 0.5 for i in range(4)})
            self.assertNotEqual(initial['probabilities'], current['probabilities'])

    def test_zero_or_invalid_denominators_fail_without_fallback(self):
        sm = self.simulator()
        osmd.init_all_edges_probabilities(sm)
        with patch.object(get_flow_index(sm.sim_graph), 'marginals', side_effect=AssertionError):
            for invalid in (0.0, -1.0, math.nan, math.inf, 1.1):
                with self.assertRaises(ValueError):
                    osmd._commit_edge_distribution(sm.sim_graph, (0.25,) * 4,
                        masses=(SAMPLING_MASS // 4,) * 4, marginals=(invalid, 0.5, 0.5, 0.5))
                self.assertIsNone(sm.sim_graph.sampling_distribution)

    def test_automatic_scope_validation_and_summary_label(self):
        sm = self.simulator()
        policy = learning_policy(4, sm)
        self.assertEqual(policy['version'], 'osmd_edge_flow_approx_v1')
        self.assertFalse(policy['exact_sending_marginals'])
        self.assertEqual(policy['effective_path_probability_floor'], 1 / SAMPLING_MASS)
        self.assertEqual(learning_policy(4)['version'], 'osmd_path_floor_v2')
        for floor in (0, -1, 1, math.nan, math.inf, True):
            with self.assertRaises(ValueError):
                validate_edge_flow_floor(floor)
        for attribute in ('candidate_flow', 'padded_flow'):
            model = Mock()
            setattr(sm.sim_graph, attribute, model)
            self.assertEqual(learning_policy(4, sm)['version'], 'osmd_path_floor_v2')
            osmd.init_all_edges_probabilities(sm)
            model.initialize.assert_called_once_with()
            setattr(sm.sim_graph, attribute, None)
        sm.simulator_params.oracle_tracking = False
        self.assertEqual(learning_policy(4, sm)['version'], 'osmd_path_floor_v2')
        with patch.object(pm, 'prepare_discrete', wraps=pm.prepare_discrete) as prepare:
            osmd.init_all_edges_probabilities(sm)
            prepare.assert_called_once()


class FeedbackDecodeTests(unittest.TestCase):
    def test_ready_records_retain_epoch_and_counts(self):
        commands = mab_commands_without_runtime()
        reply = FeedbackReply(FeedbackStatus.READY, 7, 0, struct.pack("=6I", 1, 7, 500, 1, 8, 10))
        for decode in (commands.decode_fixed_feedback, commands.decode_path_feedback):
            records, status, wait = decode(reply, 7)
            self.assertEqual((status, wait, records[0].epoch_id), (FeedbackStatus.READY, 0, 7))
            with self.assertRaises(MabFeedbackError):
                decode(reply, 8)


if __name__ == "__main__":
    unittest.main()
