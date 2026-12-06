"""以整条路径为动作执行固定批次 path_mab。

调用关系：
    experiment 或 manual → 主循环 → send → 路径级反馈 → update；与链路 MAB 共用批次记录结构。
"""
import datetime
import math
import time

from learning import context as sem
from learning.algorithms import osmd as osm
from learning.algorithms.numerics import mirror_log_weight
from learning.results.timing import stage
from learning.traffic import NativeMabTraffic
from network.kernel import configurator as kcm


def prepare_fixed_batch_path_mab(sm):
    """同步前初始化路径分布并安装首批路径，等待统一起点后才放行采样。"""
    osm.init_all_paths_probabilities(sm)
    started = time.monotonic()
    path = osm.determine_current_epoch_selected_path_direct(sm, notify=False)
    elapsed = time.monotonic() - started
    size = sm.simulator_params.number_of_pkts_per_link_or_batch_size * len(path.edges)
    kcm.kernel_config_loader.set_sec_path_mab_route_for_path_mab(path, size)
    sm.latest_selected_path = path
    sm.prepared_fixed_batch = (path, elapsed)


def send_fixed_batch_path_mab(sm, selected_path, selection_seconds, selection_at_seconds):
    """在上一批采样结束后下发路径级采样批次，记录发送时各路径的概率。

    内部协作：
        `learning.traffic.NativeMabTraffic`
    """
    batch_size = sm.simulator_params.number_of_pkts_per_link_or_batch_size * len(selected_path.edges)
    snapshot = [(path, path.sampling_probability) for path in sm.sim_graph.available_paths]
    if sm.traffic is None:
        sm.traffic = NativeMabTraffic(sm)
    prepared = sm.latest_sending_epoch == 0 and getattr(sm.traffic, "prepared_epoch", None) == sm.epoch_base + 1
    sm.traffic.check_batch_boundary(sm.epoch_base + sm.latest_sending_epoch + int(prepared))
    if sm.expired():
        return False
    # 现有接口每次创建新 epoch，包括连续抽中同一路径的情况。
    if not prepared:
        kcm.kernel_config_loader.set_sec_path_mab_route_for_path_mab(selected_path, batch_size)
    sm.latest_selected_path = selected_path
    sm.client_detailed_info.batch_size = batch_size
    sent_at = time.time()
    if sm.results is not None:
        sm.results.begin_batch(sm.latest_sending_epoch + 1, selected_path, sent_at, selection_seconds, batch_size,
                               selection_at_seconds=selection_at_seconds)
    if not sm.traffic.start(require_complete=True, expected_epoch=sm.epoch_base + sm.latest_sending_epoch + 1):
        return False
    sm.record_fixed_batch(selected_path, snapshot, sent_at, selection_seconds, batch_size)
    if sm.path_probability_observer is not None:
        sm.path_probability_observer([probability for _, probability in snapshot])
    return True


def update_fixed_batch_path_mab(sm, retrieved_feedbacks):
    """用反馈路径的端到端计数计算校正损失，更新路径权重并归一化概率。

    内部协作：
        `learning.algorithms.osmd.calculate_rectified_loss`
        `learning.algorithms.osmd.projection_paths_to_simplex`
    """
    for retrieved_feedback in retrieved_feedbacks:
        if sm.results is not None and sm.expired():
            sm.results.archive_feedback(retrieved_feedback.epoch_id)
            continue
        stat_update_model_time = datetime.datetime.now()
        current_calculated_path = retrieved_feedback.retrieved_epoch_selected_path

        # 端到端 delivery ratio：只使用最后一个采样点（path_mab 的反馈结构即为 end-to-end）
        if retrieved_feedback.expected_ack_count > 0:
            delivery_ratio = min(
                float(retrieved_feedback.retrieved_ack_count)
                / float(retrieved_feedback.expected_ack_count),
                1.0,
            )
        else:
            delivery_ratio = 0.0
        illegal_ratio = 1.0 - delivery_ratio

        path_explore_prob_at_send = retrieved_feedback.send_probabilities[current_calculated_path.description]
        # 无偏校正：loss / p_send，注意这里必须用发送时的概率而不是“当前已更新后的概率”
        rectified_loss = osm.calculate_rectified_loss(
            sm, illegal_ratio, path_explore_prob_at_send
        )

        # 只有被抽中路径有非零新梯度；窗口模式还会移除到期的历史贡献。
        # 各路径只保留当前状态，完整历史由公共结果记录器保存一次。
        with stage(sm, "weight_update"):
            debug = sm.results is not None and sm.results.debug
            paths = sm.sim_graph.available_paths
            window_logs = None
            if sm.simulator_params.osmd_mode == "window_sum":
                from learning.algorithms.window_sum import window_weights
                rate = sm.simulator_params.learning_rate
                if not math.isfinite(rate) or rate < 0:
                    raise ValueError("invalid window learning rate")
                window_logs = window_weights(sm, paths, [rate * rectified_loss if path is current_calculated_path
                                                        else 0.0 for path in paths])
            for index, sim_path in enumerate(paths):
                selected = sim_path is current_calculated_path
                sim_path.illegal_ratios[:] = [illegal_ratio if selected else 0.0]
                sim_path.rectified_losses[:] = [rectified_loss if selected else 0.0]
                if window_logs is not None:
                    sim_path.log_weight = window_logs[index]
                else:
                    sim_path.log_weight = (mirror_log_weight(
                        sim_path.log_probability, sm.simulator_params.learning_rate, rectified_loss)
                        if selected else sim_path.log_probability)
                if debug:
                    sim_path.weights[:] = [math.exp(sim_path.log_weight)]
        with stage(sm, "projection"):
            osm.projection_paths_to_simplex(sm)

        update_model_time_elapsed = (datetime.datetime.now() - stat_update_model_time).total_seconds()
        sm.sim_graph.update_model_time_elapsed_list.append(update_model_time_elapsed)
        if sm.results is not None:
            with stage(sm, "model_record"):
                sm.results.update([(retrieved_feedback.epoch_id, {current_calculated_path.path_id: illegal_ratio})],
                                  update_model_time_elapsed)


def start_fixed_batch_path_mab(sm: sem.Simulator):
    """先处理已到达反馈，再按当前路径分布为每个新批次独立选路和采样。"""
    prepared = getattr(sm, "prepared_fixed_batch", None)
    if prepared is None:
        osm.init_all_paths_probabilities(sm)
    if sm.results is not None:
        sm.results.initialize()
    while not sm.expired():
        feedbacks = sm.collect_fixed_batch_feedback()
        if feedbacks:
            update_fixed_batch_path_mab(sm, feedbacks)
        if sm.expired():
            break
        started = time.monotonic()
        if prepared is not None:
            selected_path, selection_seconds = prepared
            selection_at_seconds = 0.0
            prepared = None
        else:
            if sm.results is not None:
                sm.results.publish_model()
            selected_path = osm.determine_current_epoch_selected_path_direct(sm, notify=False)
            selection_at_seconds = sm.results.relative_seconds() if sm.results is not None else None
            selection_seconds = time.monotonic() - started
        if not send_fixed_batch_path_mab(sm, selected_path, selection_seconds, selection_at_seconds):
            break
