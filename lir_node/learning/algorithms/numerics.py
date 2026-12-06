"""提供 OSMD 对数更新和统一探索策略；实际概率保护由 probabilities 模块完成。"""
import math

EXPLORATION_MASS = 0.001  # 全部候选路径共享的探索质量，不是每路径下限。
SAMPLING_MASS = 1 << 52  # 固定二进制网格，确保实际概率能由 double 精确保存。

LEARNING_POLICY = {
    "version": "osmd_path_floor_v2",
    "total_exploration_mass": EXPLORATION_MASS,
    "path_probability_floor_rule": "total_exploration_mass / candidate_path_count",
    "flow_projection": "uniform_path_mixing",
    "candidate_flow_projection": "kl_with_path_floor",
    "importance_correction": "loss / actual_sending_probability",
    "sampling": "integer_mass_52bit",
    "numerical_failure": "raise",
}


def validate_edge_flow_floor(edge_flow_floor):
    """初始化时校验工程近似使用的边流下限。"""
    if (type(edge_flow_floor) not in (int, float) or not math.isfinite(edge_flow_floor) or
            not 0 < edge_flow_floor < 1):
        raise ValueError("edge_flow_floor must be finite and in (0, 1)")


def uses_edge_flow_approx(simulator):
    """普通 DAG 自动 fixed-batch regret 固定使用工程近似，不提供模式切换。"""
    if not getattr(getattr(simulator, "simulator_params", None), "oracle_tracking", False):
        return False
    graph = simulator.sim_graph
    return graph.candidate_flow is None and graph.padded_flow is None


def learning_policy(path_count, simulator=None):
    """在现有摘要中记录候选数、理论下限和舍入后的实际下限。"""
    from learning.algorithms.probabilities import minimum_probability
    if uses_edge_flow_approx(simulator):
        return dict(version="osmd_edge_flow_approx_v1",
                    candidate_path_count=path_count, total_exploration_mass=0.0,
                    edge_flow_floor=simulator.simulator_params.edge_flow_floor,
                    flow_projection="edge_floor_then_residual_decomposition",
                    importance_correction="loss / historical_approximate_edge_marginal",
                    denominator_source="(initial_edge_flow - residual_edge_flow) / decomposed_total",
                    path_probability_floor_rule="one_integer_mass_per_candidate_path",
                    path_probability_floor=1 / SAMPLING_MASS,
                    effective_path_probability_floor=1 / SAMPLING_MASS, min_path_integer_mass=1,
                    sampling="integer_mass_52bit", exact_sending_marginals=False,
                    numerical_failure="raise")
    floor = minimum_probability(path_count)
    return dict(LEARNING_POLICY, candidate_path_count=path_count,
                path_probability_floor=EXPLORATION_MASS / path_count,
                effective_path_probability_floor=floor)


def logsumexp(values):
    """稳定计算对数权重之和；空集合和全零质量以负无穷表示。"""
    values = list(values)
    if any(math.isnan(value) or value == math.inf for value in values):
        raise ValueError("invalid OSMD log mass")
    peak = max(values, default=-math.inf)
    if peak == -math.inf:
        return peak
    return peak + math.log(math.fsum(math.exp(value - peak) for value in values))


def projection_log_terms(values):
    """一次生成投影两遍递推共用的移位项与归一化项，保持原求和顺序。"""
    values = tuple(values)
    if any(math.isnan(value) or value == math.inf for value in values):
        raise ValueError("invalid OSMD log mass")
    peak = max(values, default=-math.inf)
    if peak == -math.inf:
        return peak, (), -math.inf
    shifted = tuple(value - peak for value in values)
    normalizer = math.log(math.fsum(math.exp(value) for value in shifted))
    return peak + normalizer, shifted, normalizer


def unprotected_flow_from_log(log_probability):
    """仅转换投影中间流；极小值可归零，随后按所用模型施加边流下限或路径探索保护。

    此结果不能直接用于采样、发送快照或下一轮对数状态。
    """
    if not math.isfinite(log_probability) or log_probability > 1e-12:
        raise ValueError(f"invalid OSMD log probability: {log_probability}")
    return math.exp(min(0.0, log_probability))


def mirror_log_weight(log_probability, learning_rate, loss):
    """直接在对数域执行镜像更新，不从可能下溢的历史权重恢复学习状态。"""
    if (log_probability is None or not math.isfinite(log_probability) or not math.isfinite(learning_rate)
            or learning_rate < 0 or not math.isfinite(loss) or loss < 0):
        raise ValueError("invalid OSMD log probability, learning rate or loss")
    value = log_probability - learning_rate * loss
    if not math.isfinite(value):
        raise FloatingPointError("OSMD log weight overflow; loss was not clipped")
    return value
