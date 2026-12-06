"""共用段反馈更新；实验采用发送时概率校正，共享质量模式显式省略该校正。"""
import time
import math
from learning.algorithms import osmd
from learning.algorithms.learning_rate import feedback_learning_rates
from learning.algorithms.link_feedback import feedback_observations, record_observations
from learning.results.timing import stage


def estimate_link_losses(sm, observations, send_probabilities=None, *, losses=None):
    """纯计算本批完整段梯度；历史分母来自发送快照，缺席分量为零但不伪造观测。"""
    estimates = {}
    for edge in sm.sim_graph.edges:
        if losses is not None:
            loss = losses.get(edge.description, 0.0)
            if not math.isfinite(loss) or not 0 <= loss <= 1:
                raise ValueError("invalid precomputed segment loss")
            if edge.description in losses:
                probability = send_probabilities[edge.description]
                if not math.isfinite(probability) or probability <= 0:
                    raise ValueError("invalid sending probability for Oracle loss")
                loss /= probability
                if not math.isfinite(loss):
                    raise FloatingPointError("importance-weighted loss overflow")
        elif edge.description in observations:
            if send_probabilities is None:
                loss = osmd.calculate_observed_loss(sm, observations[edge.description])
            else:
                loss = osmd.calculate_rectified_loss(sm, observations[edge.description],
                                                     send_probabilities[edge.description])
        else:
            loss = 0.0
        estimates[edge.description] = loss
    return estimates


def update_link_model(sm, observations, send_probabilities=None, *, losses=None, edge_learning_rates=None):
    """生成本次梯度后按所选 OSMD 模式更新；共享质量模型仍无重要性校正。"""
    with stage(sm, "loss_estimation"):
        record_observations(sm.sim_graph, observations)
        estimates = estimate_link_losses(sm, observations, send_probabilities, losses=losses)
        for edge in sm.sim_graph.edges:
            edge.rectified_losses.append(estimates[edge.description])
    with stage(sm, "weight_update"):
        osmd.update_edge_weights(sm, sm.simulator_params.learning_rate, "rectified_losses",
                                 edge_learning_rates=edge_learning_rates)
    nodes = sm.sim_graph.sim_abstract_nodes_mapping
    endpoints = sm.sim_graph.graph_params.source_dest_params
    with stage(sm, "projection"):
        osmd.projection_back_to_legal_plane(sm, nodes[endpoints.source], nodes[endpoints.destination])


def update_fixed_batch_feedback(sm, feedback, send_probabilities=None):
    """普通 fixed-batch 使用批次账本附带的实际概率，保持原损失和投影口径。"""
    started = time.monotonic()
    probabilities = send_probabilities if send_probabilities is not None else feedback.send_probabilities
    with stage(sm, "loss_parsing"):
        observations = feedback_observations(feedback, feedback.retrieved_epoch_selected_path)
    diagnostics = getattr(feedback, "loss_diagnostics", None)
    if sm.simulator_params.oracle_tracking and diagnostics is None:
        from learning.feedback.oracle import loss_diagnostics
        with stage(sm, "oracle_diagnostics"):
            diagnostics = loss_diagnostics(sm, feedback, feedback.retrieved_epoch_selected_path)
    labels = None
    if sm.simulator_params.learning_loss_source == "oracle":
        if diagnostics is None or not diagnostics["oracle_losses"]:
            raise ValueError("Oracle loss cannot update an empty or untracked batch")
        labels = diagnostics["oracle_losses"]
    rates = feedback_learning_rates(sm.simulator_params, feedback.retrieved_epoch_selected_path,
                                    feedback.expected_ack_counts, feedback.retrieved_ack_counts)
    update_link_model(sm, observations, probabilities, losses=labels, edge_learning_rates=rates)
    if diagnostics is not None and sm.results is not None:
        used = diagnostics["oracle_losses"] if labels is not None else diagnostics["sampled_losses"]
        with stage(sm, "loss_record"):
            sm.results.batches[feedback.epoch_id]["learning_losses"] = dict(used)
    elapsed = time.monotonic() - started
    if sm.results is not None:
        with stage(sm, "model_record"):
            sm.results.update([(feedback.epoch_id, observations)], elapsed, edge_learning_rates=rates)
    return elapsed


def trim_model_history(sm):
    """常驻模型只保留最新状态；发送快照由批次账本独立保存。"""
    for edge in sm.sim_graph.edges:
        for name in ("explore_probabilities", "weights", "illegal_ratios", "rectified_losses"):
            del getattr(edge, name)[:-1]
