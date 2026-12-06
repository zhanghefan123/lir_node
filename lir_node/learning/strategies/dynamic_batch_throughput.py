"""实现动态批次链路学习的 throughput 分支。

调用关系：
    manual 或 dynamic_batch → 主循环 → 动态反馈 → OSMD 更新与投影；沿用统一结果记录接口。
"""
from typing import List
from learning.traffic import NativeMabTraffic
from learning import context as sem
from learning.algorithms import osmd as osm
from learning.algorithms.link_feedback import record_link_feedback
from learning.algorithms.learning_rate import feedback_learning_rates
import time

if __name__ != "__main__":
    from network.kernel import configurator as kcm


def forward_real_packets_or_retrieve_acks_for_dynamic_batch_throughput(sm: sem.Simulator) -> (List[int], List[int]):
    """消费内核连续采样的推送反馈。

    内部协作：
        `learning.traffic.NativeMabTraffic`
    """
    if sm.traffic is None:
        sm.traffic = NativeMabTraffic(sm)
    retrieved_feedback = sm.traffic.receive_dynamic_feedback()
    # 2. 如果成功进行了返回, 那么进行 [received_acks, expected_acks] 的返回
    if retrieved_feedback is not None:
        # 进行 ack 的更新
        sm.latest_acks_epoch = retrieved_feedback.epoch_id - sm.epoch_base
        if sm.results is not None:
            sm.results.receive_feedback(retrieved_feedback, sm.latest_selected_path, sm.latest_acks_epoch)
        return retrieved_feedback.retrieved_ack_counts, retrieved_feedback.expected_ack_counts
    return [], []


def start_dynamic_batch_throughput(sm: sem.Simulator):
    """循环处理动态采样反馈并更新边模型，按新概率分布选择后续路径。

    内部协作：
        `learning.algorithms.osmd.init_all_edges_probabilities`
        `learning.strategies.dynamic_batch_throughput.forward_real_packets_or_retrieve_acks_for_dynamic_batch_throughput`
        `learning.algorithms.link_feedback.record_link_feedback`
    """
    # 1. 让所有的路径的概率相同 (并计算出每条边的概率)
    if not getattr(sm, "dynamic_sender_prepared", False):
        osm.init_all_edges_probabilities(sm)
    if sm.results is not None:
        sm.results.initialize()
    from learning.strategies.dynamic_batch import begin_prepared_batch
    begin_prepared_batch(sm)

    # 2. 进入循环
    while True:
        if sm.expired():
            break



        if sm.retrieved_acks:
            selection_started = time.monotonic()
            # ----------------------- 根据更新后的模型进行路径的选择  -----------------------
            osm.set_current_edges_probability(sm)  # 设置每条边的概率
            path_mapping = osm.decompose_to_get_path_probabilities(sm)  # 根据边概率进行流分解
            if sm.results is not None:
                sm.results.publish_model()
            current_epoch_selected_path = osm.determine_current_epoch_selected_path(sm,
                                                                                    path_mapping)  # 决策当前路径 (原代码此处注释为 2.2，应为确定本轮路径)
            selection_at_seconds = sm.results.relative_seconds() if sm.results is not None else None
            selection_seconds = time.monotonic() - selection_started
            # ----------------------- 根据更新后的模型进行路径的选择  -----------------------

            if (sm.latest_selected_path is None) or (
                    sm.latest_selected_path.description != current_epoch_selected_path.description):
                sm.latest_selected_path = current_epoch_selected_path
                # 获取 max_sampling_packets
                max_sampling_packets = sm.simulator_params.max_sampling_packets
                # 进行路径的设置
                kcm.kernel_config_loader.set_sec_path_mab_route_for_dynamic_batch(current_epoch_selected_path,
                                                                                  max_sampling_packets)
            elif sm.latest_selected_path.description == current_epoch_selected_path.description:
                # 利用之前的路径但是需要创建新的 sfse 和 hbase
                kcm.kernel_config_loader.reset_sec_path_mab_route_for_dynamic_batch(sm.simulator_params.max_sampling_packets)
            if sm.results is not None:
                sm.results.begin_batch(sm.latest_acks_epoch + 1, current_epoch_selected_path,
                                       time.time(), selection_seconds,
                                       selection_at_seconds=selection_at_seconds)
            # ----------------------- 进行所选择的路径以及最优路径更新 -----------------------
        else:
            current_epoch_selected_path = sm.latest_selected_path

        # 2.4.2 发送一批数据包
        received_ack_counts, expected_ack_counts = forward_real_packets_or_retrieve_acks_for_dynamic_batch_throughput(
            sm)
        if len(received_ack_counts) == 0:
            sm.retrieved_acks = False
            continue
        else:
            sm.retrieved_acks = True

        # 2.4.3 进行当前的计算的路径的更新
        update_started = time.monotonic()
        observed_losses = record_link_feedback(
            sm.sim_graph, current_epoch_selected_path, expected_ack_counts, received_ack_counts)

        # 2.4.5 计算无偏估计
        for directed_pv_link in sm.sim_graph.edges:
            if directed_pv_link.description in observed_losses:
                illegal_ratio = observed_losses[directed_pv_link.description]
                rectified_loss = osm.calculate_rectified_loss(sm, illegal_ratio,
                                                              sm.dynamic_sending_probabilities[directed_pv_link.description])
                directed_pv_link.rectified_losses.append(rectified_loss)
            else:
                directed_pv_link.rectified_losses.append(0.0)

        # 2.4.6 更新各个节点的权重
        rates = feedback_learning_rates(sm.simulator_params, current_epoch_selected_path,
                                        expected_ack_counts, received_ack_counts)
        osm.update_edge_weights(sm, sm.simulator_params.learning_rate, "rectified_losses",
                                edge_learning_rates=rates)

        # 2.4.7 将权重重新进行投影
        source_node = sm.sim_graph.sim_abstract_nodes_mapping[
            sm.sim_graph.graph_params.source_dest_params.source]
        dest_node = sm.sim_graph.sim_abstract_nodes_mapping[
            sm.sim_graph.graph_params.source_dest_params.destination]
        osm.projection_back_to_legal_plane(sm, source_node, dest_node)
        if sm.results is not None:
            sm.results.update([(sm.latest_acks_epoch, observed_losses)], time.monotonic() - update_started,
                              edge_learning_rates=rates)
