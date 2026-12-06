"""实现链路级和路径级 OSMD 的概率、损失及投影操作。

调用关系：
    strategies 调用这些函数完成“概率分布 → 选路 → 反馈损失 → 权重更新 → 投影”；本模块不发包。
"""
from __future__ import annotations
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from learning.models import sim_path as sppm
    from learning import context as sem

from learning.models import types as tm
from typing import Dict
import math
from learning.algorithms import probabilities as pm
from learning.algorithms.numerics import logsumexp, mirror_log_weight, projection_log_terms, unprotected_flow_from_log
from learning.algorithms.numerics import uses_edge_flow_approx, validate_edge_flow_floor
from learning.results.timing import stage
from learning.models.flow_index import ProjectedDistribution, get_flow_index


def recalculate_score_and_find_best_path(sm: sem.Simulator) -> sppm.SimPath:
    """按故障真值重算路径分数与排名，并返回最低分路径；这是 regret 参照，不是发送选路。"""
    for sim_path in sm.sim_graph.available_paths:
        sim_path.calculate_score()
    sorted_paths = sorted(sm.sim_graph.available_paths, key=lambda current_sim_path: current_sim_path.score)
    current_score = -1
    current_regret = -1
    for sorted_path in sorted_paths:
        if sorted_path.score > current_score:
            current_regret += 1
            sorted_path.regret_value = current_regret
            current_score = sorted_path.score
        else:
            sorted_path.regret_value = current_regret
    return sorted_paths[0]


def calculate_rectified_loss(sm: sem.Simulator, illegal_ratio: float, link_explore_prob: float) -> float:
    """按配置将非法率转为损失，再除以该动作发送时的探索概率进行重要性校正。"""
    if not math.isfinite(link_explore_prob) or link_explore_prob <= 0:
        raise ValueError("observed action requires a finite positive sending probability")
    rectified_loss = calculate_observed_loss(sm, illegal_ratio) / link_explore_prob
    if not math.isfinite(rectified_loss):
        raise FloatingPointError("importance-weighted loss overflow; sending probability was not clipped")
    return rectified_loss


def calculate_observed_loss(sm, illegal_ratio):
    """损失变换与概率校正分离；共享质量估计不能套用另一目标的采样概率。"""
    if sm.rectified_loss_calculating_type == tm.RectifiedLossCalculateType.TYPE_DELIVERY_RATIO:
        return 1 - get_estimated_gain(sm, 1 - illegal_ratio)
    return float(illegal_ratio > (1 - sm.simulator_params.minimum_delivery_ratio))


def get_estimated_gain(sm: sem.Simulator, delivery_ratio: float) -> float:
    """将交付率截断到配置下限与 1 之间，再按对数函数换算增益。"""
    min_dr = sm.simulator_params.minimum_delivery_ratio

    # 1. 处理边界：防止 deliveryRatio 为 0 或负数导致 NaN/Inf
    effective_dr = max(delivery_ratio, min_dr)

    # 2. 处理 deliveryRatio 超过 1.0 的情况
    effective_dr = min(effective_dr, 1.0)

    # 3. 计算增益
    return 1 - math.log(effective_dr) / math.log(min_dr)


def init_all_edges_probabilities(sm: sem.Simulator):
    """初始化链路边际探索概率，优先委托候选路径流或补齐流模型。"""
    approximate = uses_edge_flow_approx(sm)
    if approximate:
        validate_edge_flow_floor(sm.simulator_params.edge_flow_floor)
    if sm.sim_graph.candidate_flow is not None:
        sm.sim_graph.candidate_flow.initialize()
    elif sm.sim_graph.padded_flow is not None:
        sm.sim_graph.padded_flow.initialize()
    else:
        number_of_paths = len(sm.sim_graph.available_paths)
        if not number_of_paths:
            raise ValueError("OSMD requires at least one candidate path")
        if approximate:
            masses = pm.quantize_sparse_masses(number_of_paths, dict.fromkeys(range(number_of_paths), 1.0))
            probabilities = tuple(mass / pm.SAMPLING_MASS for mass in masses)
            marginals = tuple(len(paths) / number_of_paths for paths in get_flow_index(sm.sim_graph).edge_paths)
            _commit_edge_distribution(sm.sim_graph, probabilities, masses=masses, marginals=marginals)
        else:
            probabilities = pm.prepare_discrete([1.0] * number_of_paths)[1]
            _commit_edge_distribution(sm.sim_graph, probabilities)
    from learning.algorithms.window_sum import initialize_window
    initialize_window(sm, sm.sim_graph.edges)


def _commit_edge_distribution(graph, probabilities, *, masses=None, marginals=None):
    """一次保存已保护的整数质量、路径概率和边际；发布快照不再重复推导。"""
    # 新分布未完成时禁止继续取旧快照；成功后才整体替换。
    graph.sampling_distribution = None
    probabilities = tuple(probabilities)
    masses = (tuple(int(p * pm.SAMPLING_MASS) for p in probabilities)
              if masses is None else tuple(masses))
    # 内部生成器负责探索下限与整数网格；发布边界另行校验，不在每批重复扫描。
    if len(masses) != len(probabilities) or len(probabilities) != len(graph.available_paths):
        raise ValueError("projected distribution does not match candidate paths")
    marginals = get_flow_index(graph).marginals(probabilities) if marginals is None else tuple(marginals)
    if len(marginals) != len(graph.edges):
        raise ValueError("projected marginals do not match graph edges")
    for probability in marginals:
        if not math.isfinite(probability) or not 0 < probability <= 1:
            raise ValueError("OSMD edge requires a finite positive marginal in (0, 1]")
    for edge, probability in zip(graph.edges, marginals):
        edge.log_probability = math.log(probability)
        edge.explore_probabilities.append(probability)
    graph.sampling_path_probabilities = probabilities
    graph.sampling_distribution = ProjectedDistribution(masses, probabilities, marginals)


def prepared_edge_distribution(graph):
    """校验保存的边状态后复用同版分布，不重新整数化或遍历路径计算边际。"""
    distribution = getattr(graph, "sampling_distribution", None)
    if (distribution is None or distribution.path_probabilities is not graph.sampling_path_probabilities or
            len(distribution.path_probabilities) != len(graph.available_paths) or
            len(distribution.edge_probabilities) != len(graph.edges)):
        raise ValueError("OSMD prepared distribution is missing or stale")
    for edge, probability in zip(graph.edges, distribution.edge_probabilities):
        if not math.isclose(probability, edge.explore_probabilities[-1], rel_tol=1e-7, abs_tol=0.0):
            raise FloatingPointError(f"prepared OSMD marginal changed: {edge.description}")
    return distribution


def determine_current_epoch_selected_path(sm: sem.Simulator, path_mapping: Dict[str, float], notify=True) -> sppm.SimPath:
    """按给定路径分布独立抽取一条路径，并按需通知概率历史观察器。"""
    if uses_edge_flow_approx(sm):
        distribution = prepared_edge_distribution(sm.sim_graph)
        selected_path_index = pm.sample_masses(distribution.masses)
        path_probabilities, marginals = distribution.path_probabilities, distribution.edge_probabilities
    else:
        path_probabilities = [path_mapping.get(path.description, 0.0) for path in sm.sim_graph.available_paths]
        selected_path_index, path_probabilities = pm.sample_with_probabilities(path_probabilities)
        marginals = edge_sampling_marginals(sm.sim_graph, path_probabilities)
    # 严格模式保存实际边际；近似模式首批也必须沿用该版本的近似分母。
    for edge, probability in zip(sm.sim_graph.edges, marginals):
        edge.sampling_probability = probability
    # dynamic-batch 同一时刻仅有一个学习批次；首批准备和后续选路均在此保存快照。
    sm.dynamic_sending_probabilities = {edge.description: edge.sampling_probability
                                        for edge in sm.sim_graph.edges}
    if notify and sm.path_probability_observer is not None:
        sm.path_probability_observer(path_probabilities)
    return sm.sim_graph.available_paths[selected_path_index]


def edge_sampling_marginals(graph, path_probabilities):
    """由实际采样分布还原段边际概率，并校验流分解没有丢失小概率分支。"""
    if len(path_probabilities) != len(graph.available_paths):
        raise ValueError("sampling distribution does not match candidate paths")
    marginals = get_flow_index(graph).marginals(path_probabilities)
    for edge, probability in zip(graph.edges, marginals):
        if (probability <= 0 or not math.isclose(probability, edge.explore_probabilities[-1],
                                               rel_tol=1e-7, abs_tol=0.0)):
            raise FloatingPointError(f"path decomposition lost OSMD marginal: {edge.description}")
    return marginals


def set_current_edges_probability(sm: sem.Simulator):
    """同步边剩余流字段；选路读取已保护的路径分布，不消耗这些字段。"""
    if sm.sim_graph.candidate_flow is not None:
        sm.sim_graph.candidate_flow.reset_flow()
        return
    if sm.sim_graph.padded_flow is not None:
        sm.sim_graph.padded_flow.reset_flow()
        return
    for sim_abs_link in sm.sim_graph.edges:
        sim_abs_link.current_edge_probability = sim_abs_link.explore_probabilities[-1]


def decompose_to_get_path_probabilities(sm: sem.Simulator) -> Dict[str, float]:
    """返回投影时已保护的完整路径分布；不重新分解而丢失各路径探索质量。"""
    if sm.sim_graph.candidate_flow is not None:
        return sm.sim_graph.candidate_flow.decompose()
    if sm.sim_graph.padded_flow is not None:
        return sm.sim_graph.padded_flow.decompose()
    probabilities = sm.sim_graph.sampling_path_probabilities
    if len(probabilities) != len(sm.sim_graph.available_paths):
        raise ValueError("OSMD sampling distribution is not initialized")
    return {path.description: p for path, p in zip(sm.sim_graph.available_paths, probabilities)}


def _decompose_unprotected_flow(sm):
    """只在投影内部消耗未保护边流；返回后必须对全部候选路径补足探索。"""
    return get_flow_index(sm.sim_graph).decompose_sparse()


def update_edge_weights(sm, learning_rate, loss_attribute="rectified_losses", *, edge_learning_rates=None):
    """根据校正损失和学习率在对数空间更新边权重，并保存对应权重历史。"""
    if not math.isfinite(learning_rate) or learning_rate < 0:
        raise ValueError("invalid OSMD learning rate")
    if sm.simulator_params.osmd_mode == "window_sum":
        from learning.algorithms.window_sum import window_weights
        contributions = []
        for edge in sm.sim_graph.edges:
            loss = getattr(edge, loss_attribute)[-1]
            rate = learning_rate if edge_learning_rates is None else edge_learning_rates.get(edge.description, 0.0)
            if not math.isfinite(rate) or rate < 0 or not math.isfinite(loss) or loss < 0:
                raise ValueError("invalid window loss or learning rate")
            contributions.append(rate * loss)
        weights = window_weights(sm, sm.sim_graph.edges, contributions)
        for edge, weight in zip(sm.sim_graph.edges, weights):
            edge.log_weight = weight
            edge.weights.append(math.exp(weight))
        return
    for edge in sm.sim_graph.edges:
        loss = getattr(edge, loss_attribute)[-1]
        rate = learning_rate if edge_learning_rates is None else edge_learning_rates.get(edge.description, 0.0)
        edge.log_weight = mirror_log_weight(edge.log_probability, rate, loss)
        # 仅用于调试导出；即使展示权重下溢，后续投影仍读取 log_weight。
        edge.weights.append(math.exp(edge.log_weight))


def projection_back_to_legal_plane(sm: sem.Simulator, source, destination):
    """将更新后的边权重投影回源到目的的合法流约束，并追加探索概率。"""
    if sm.sim_graph.candidate_flow is not None:
        with stage(sm, "candidate_projection"):
            sm.sim_graph.candidate_flow.project()
        return
    if sm.sim_graph.padded_flow is not None:
        with stage(sm, "padded_projection"):
            sm.sim_graph.padded_flow.project()
        return
    approximate = uses_edge_flow_approx(sm)
    # 在对数域递推潜力，避免小权重沿长路径连乘下溢。
    order = sm.sim_graph.topology_order
    potentials = {node: -math.inf for node in order}
    potentials[destination] = 0.0
    outgoing = get_flow_index(sm.sim_graph).outgoing
    transitions = {}  # 仅本轮投影有效；下一批权重改变后重新计算。
    for node in reversed(order):
        if node is destination:
            continue
        potential, shifted, normalizer = projection_log_terms(
            edge.log_weight + potentials[edge.target] for edge in outgoing.get(node, ()))
        potentials[node] = potential
        transitions[node] = (shifted, normalizer)
    if not math.isfinite(potentials[source]):
        raise ValueError("OSMD source has no finite path to destination")
    log_flows = {node: -math.inf for node in order}
    log_flows[source] = 0.0
    projected = []
    for node in order:
        edges = outgoing.get(node, ())
        if not edges:
            continue
        if node not in transitions:  # 兼容目的节点仍有出边的图，保留原递推行为。
            _, shifted, normalizer = projection_log_terms(
                edge.log_weight + potentials[edge.target] for edge in edges)
        else:
            shifted, normalizer = transitions[node]
        if not shifted:
            raise ValueError("invalid OSMD log mass")
        for edge, value in zip(edges, shifted):
            log_probability = log_flows[node] + value - normalizer
            probability = unprotected_flow_from_log(log_probability)
            log_flows[edge.target] = logsumexp((log_flows[edge.target], log_probability))
            projected.append((edge, probability))
    for edge, probability in projected:
        edge.current_edge_probability = max(probability, sm.simulator_params.edge_flow_floor) if approximate else probability
    with stage(sm, "flow_decomposition"):
        if approximate:
            mapping, marginals = get_flow_index(sm.sim_graph).decompose_edge_flow()
        else:
            mapping, marginals = _decompose_unprotected_flow(sm), None
    with stage(sm, "probability_protection"):
        quantize = pm.quantize_sparse_masses if approximate else pm.mix_uniform_sparse_masses
        masses = quantize(len(sm.sim_graph.available_paths), mapping)
        probabilities = tuple(mass / pm.SAMPLING_MASS for mass in masses)
    with stage(sm, "marginal_commit"):
        _commit_edge_distribution(sm.sim_graph, probabilities, masses=masses, marginals=marginals)


def init_all_paths_probabilities(sm: sem.Simulator):
    """为 path_mab 的每条候选路径初始化等权重和均匀探索概率。"""
    number_of_paths = len(sm.sim_graph.available_paths)
    if not number_of_paths:
        raise ValueError("path MAB requires at least one path")
    cumulative, probabilities = pm.prepare_discrete([1.0] * number_of_paths)
    _save_path_distribution(sm, cumulative, probabilities)
    for sim_path, probability in zip(sm.sim_graph.available_paths, probabilities):
        sim_path.weights.append(1.0)
        sim_path.log_probability = math.log(probability)
        sim_path.explore_probabilities.append(probability)
    from learning.algorithms.window_sum import initialize_window
    initialize_window(sm, sm.sim_graph.available_paths)


def determine_current_epoch_selected_path_direct(sm: sem.Simulator, notify=True) -> sppm.SimPath:
    """直接按路径级探索概率选路，用于整条路径作为动作的 path_mab。"""
    path_probabilities = [sim_path.explore_probabilities[-1] for sim_path in sm.sim_graph.available_paths]
    selected_path_index, path_probabilities = pm.sample_with_probabilities(path_probabilities)
    for path, probability in zip(sm.sim_graph.available_paths, path_probabilities):
        path.sampling_probability = probability
    if notify and sm.path_probability_observer is not None:
        sm.path_probability_observer(path_probabilities)
    return sm.sim_graph.available_paths[selected_path_index]


def projection_paths_to_simplex(sm: sem.Simulator):
    """归一化路径权重并追加路径级探索概率，保证分布位于概率单纯形上。"""
    paths = sm.sim_graph.available_paths
    if not paths:
        raise ValueError("path MAB requires at least one path")
    weights = [path.log_weight for path in paths]
    if any(weight is None or not math.isfinite(weight) for weight in weights):
        raise ValueError("invalid path MAB log weight")
    cumulative, probabilities = pm.from_log_weights_distribution(weights)
    _save_path_distribution(sm, cumulative, probabilities)
    for path, probability in zip(paths, probabilities):
        path.log_probability = math.log(probability)
        path.explore_probabilities[:] = [probability]


def _save_path_distribution(sm, cumulative, probabilities):
    """保存投影已产生的整数分布，快照/内核发布不再往返转换浮点概率。"""
    previous = (0,) + cumulative[:-1]
    sm.sim_graph.path_distribution = (tuple(end - start for start, end in zip(previous, cumulative)), probabilities)
