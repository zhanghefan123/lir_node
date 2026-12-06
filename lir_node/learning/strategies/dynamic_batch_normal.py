"""实现动态批次链路学习的 regret 分支。

调用关系：
    dynamic_batch → 主循环 → 内核连续采样与内核反馈 → 边损失更新、投影和选路；同时记录动态采样及超时统计。
"""
from typing import List
from learning.traffic import NativeMabTraffic
from learning import context as sem
from learning.algorithms import osmd as osm
from learning.algorithms.link_feedback import record_link_feedback
from learning.algorithms.learning_rate import feedback_learning_rates
import datetime
import time

if __name__ != "__main__":
    from network.kernel import configurator as kcm


def forward_real_packets_or_retrieve_acks_for_dynamic_batch(sm: sem.Simulator) -> (List[int], List[int]):
    """消费内核连续采样的推送反馈，记录实际采样统计。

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
            sm.results.receive_feedback(retrieved_feedback, sm.latest_selected_path, sm.latest_acks_epoch,
                                        for_learning=not sm.expired())
            if sm.latest_acks_epoch in sm.results.archived_feedbacks:
                return [], []
        sm.sim_graph.collect_enough_ack_time_elapsed_list.append(retrieved_feedback.collect_enough_ack_time_elapsed)
        sm.sim_graph.reach_timeout_time_elapsed_list.append(retrieved_feedback.reach_timeout_time_elapsed)
        sm.sim_graph.epoch_sampling_packets_list.append(retrieved_feedback.number_of_sampling_packets)
        sm.sim_graph.epoch_unsampling_packets_list.append(retrieved_feedback.number_of_unsamping_packets)
        return retrieved_feedback.retrieved_ack_counts, retrieved_feedback.expected_ack_counts
    return [], []


def start_dynamic_batch(sm: sem.Simulator):
    """根据动态反馈更新模型，选择下一路径并设置或重置内核内核连续采样参数。

    内部协作：
        `learning.algorithms.osmd.init_all_edges_probabilities`
        `learning.strategies.dynamic_batch_normal.forward_real_packets_or_retrieve_acks_for_dynamic_batch`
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
            # ----------------------- 根据更新后的模型进行路径的选择  -----------------------
            start_time = datetime.datetime.now()  # 记录决策开始时间
            osm.set_current_edges_probability(sm)  # 设置每条边的概率
            path_mapping = osm.decompose_to_get_path_probabilities(sm)  # 根据边概率进行流分解
            if sm.results is not None:
                sm.results.publish_model()
            current_epoch_selected_path = osm.determine_current_epoch_selected_path(sm,
                                                                                    path_mapping)  # 决策当前路径 (原代码此处注释为 2.2，应为确定本轮路径)
            selection_at_seconds = sm.results.relative_seconds() if sm.results is not None else None
            determine_path_time_elapsed = (datetime.datetime.now() - start_time).total_seconds()  # 记录经过了多少时间
            sm.sim_graph.determine_path_time_elapsed_list.append(determine_path_time_elapsed)  # 进行list的更新
            sm.sim_graph.retrieved_timestamp_list.append(time.time())
            sm.sim_graph.selected_paths.append(current_epoch_selected_path)
            # ----------------------- 根据更新后的模型进行路径的选择  -----------------------

            if sm.expired():
                break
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
                                       time.time(), determine_path_time_elapsed,
                                       selection_at_seconds=selection_at_seconds)
            # ----------------------- 进行所选择的路径以及最优路径更新 -----------------------
        else:
            current_epoch_selected_path = sm.latest_selected_path

        # 2.4.2 发送一批数据包
        received_ack_counts, expected_ack_counts = forward_real_packets_or_retrieve_acks_for_dynamic_batch(sm)
        if len(received_ack_counts) == 0:
            sm.retrieved_acks = False
            continue
        else:
            sm.retrieved_acks = True

        if sm.expired():
            if sm.results is not None:
                sm.results.archive_feedback(sm.latest_acks_epoch)
            break
        stat_update_model_time = datetime.datetime.now()

        # 2.4.3 进行当前的计算的路径的更新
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

        # 获取更新模型的时间
        update_model_time_elapsed = (datetime.datetime.now() - stat_update_model_time).total_seconds()
        sm.sim_graph.update_model_time_elapsed_list.append(update_model_time_elapsed)
        if sm.results is not None:
            sm.results.update([(sm.latest_acks_epoch, observed_losses)], update_model_time_elapsed,
                              edge_learning_rates=rates)
