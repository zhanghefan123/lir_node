"""固定批次 regret 的初始模型准备与反馈更新。

调用关系：batch_run 准备首条路径；sender_bridge 根据内核批次记录更新模型。
持续发送和批次生命周期由 batch_traffic 管理。
"""

from learning.algorithms import osmd as osm
from learning.feedback.link import update_fixed_batch_feedback
from learning.results.timing import stage
from network.kernel import configurator as kcm
from learning.algorithms import sampling as cm


def prepare_fixed_batch_normal(sm):
    """同步前初始化分布并安装第一批路径；预算尚未开启，不发送业务包。"""
    osm.init_all_edges_probabilities(sm)
    osm.set_current_edges_probability(sm)
    mapping = osm.decompose_to_get_path_probabilities(sm)
    path = osm.determine_current_epoch_selected_path(sm, mapping, notify=False)
    from learning.algorithms.sampling import batch_packets
    size = batch_packets(sm.simulator_params, len(path.edges))
    kcm.kernel_config_loader.set_sec_path_mab_route_for_fixed_batch(
        path, size, cm.calc_uniform_sample_counts(size, len(path.edges)))
    sm.latest_selected_path = path


def update_fixed_batch_normal(sm, retrieved_feedbacks):
    """依次消费反馈，用各反馈批次发送时的边概率校正损失，然后更新、投影并记录模型。

    内部协作：
        `learning.algorithms.link_feedback.record_link_feedback`
        `learning.algorithms.osmd.update_edge_weights`
        `learning.algorithms.osmd.projection_back_to_legal_plane`
    """
    for retrieved_feedback in retrieved_feedbacks:
        if sm.results is not None and sm.expired():
            sm.results.archive_feedback(retrieved_feedback.epoch_id)
            continue
        with stage(sm, "batch_update"):
            elapsed = update_fixed_batch_feedback(sm, retrieved_feedback)
        sm.sim_graph.update_model_time_elapsed_list.append(elapsed)
