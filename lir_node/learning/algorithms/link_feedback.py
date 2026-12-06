"""将真实路径的 ACK 计数转换为已观测边损失。

调用关系：
    各策略更新函数 → record_link_feedback → SimPath.validate_feedback；返回边标识到观测非法率的映射。
"""
from typing import Dict


def parse_link_feedback(path, expected, received, sample_nodes=None) -> Dict[str, float]:
    """纯解析：按实际采样数推算段损失，不修改任何目标的模型。"""
    path.validate_feedback(expected, received, sample_nodes)
    observed_losses = {}
    for index, edge in enumerate(path.edges):
        if expected[index] == 0:
            continue
        if index > 0 and (expected[index - 1] == 0 or received[index - 1] == 0):
            continue

        delivery_ratio = received[index] / expected[index]
        if index > 0:
            delivery_ratio /= received[index - 1] / expected[index - 1]
        observed_losses[edge.description] = 1 - min(delivery_ratio, 1.0)

    return observed_losses


def feedback_observations(feedback, path):
    """同份 ACK 的诊断与学习共用解析；路径或计数变化时重新校验和解析。"""
    mode = getattr(feedback, "sampling_mode", "independent")
    if mode == "full_correlated":
        from learning.algorithms.full_correlated import observations
        inputs = (mode, tuple(feedback.expected_ack_counts), tuple(feedback.retrieved_ack_counts),
                  feedback.number_of_sample_nodes, feedback.business_packets, feedback.sampled_data_packets)
        cached = getattr(feedback, "_parsed_correlated_feedback", None)
        if cached is None or cached[0] is not path or cached[1] != inputs:
            parsed, rows = observations(feedback, path)
            feedback._parsed_correlated_feedback = (path, inputs, parsed, rows)
        else:
            parsed, rows = cached[2:]
        feedback.correlated_rows = rows
        return parsed
    inputs = (tuple(feedback.expected_ack_counts), tuple(feedback.retrieved_ack_counts),
              feedback.number_of_sample_nodes)
    cached = getattr(feedback, "_parsed_link_feedback", None)
    if cached is None or cached[0] is not path or cached[1] != inputs:
        observations = parse_link_feedback(path, *inputs)
        feedback._parsed_link_feedback = (path, inputs, observations)
        return observations
    return cached[2]  # 内部只读；记录器与学习器均不修改观测映射。


def record_observations(graph, observed_losses):
    """把观测登记到指定目标，缺席段记录 None。"""
    for edge in graph.edges:
        loss = observed_losses.get(edge.description)
        edge.illegal_ratios.append(loss)


def record_link_feedback(graph, path, expected, received, sample_nodes=None) -> Dict[str, float]:
    """动态策略沿用解析并登记接口；固定批次和共享模型可分别调用两个步骤。"""
    observations = parse_link_feedback(path, expected, received, sample_nodes)
    record_observations(graph, observations)
    return observations
