"""固定批次 throughput 编排；批次账本及学习更新与 regret、ChainMaker 共用。"""
import time
from learning.algorithms import sampling, osmd
from learning.feedback.link import update_fixed_batch_feedback
from learning.traffic import NativeMabTraffic
from network.kernel import configurator


def forward_real_packets_or_retrieve_acks_for_fixed_batch_normal_throughput(
        sm, path, selection_seconds, selection_at_seconds):
    """优先交付已就绪反馈，否则发下一批；不等待旧反馈，保留原 throughput 选路时机。"""
    loader = configurator.kernel_config_loader
    feedbacks = sm.collect_fixed_batch_feedback()
    if feedbacks:
        return feedbacks
    size = sm.simulator_params.number_of_pkts_per_link_or_batch_size
    if not sm.batches.has_capacity(size):
        raise RuntimeError("fixed throughput feedback backlog exceeds capacity")
    probabilities = [(edge, edge.sampling_probability) for edge in sm.sim_graph.edges]
    counts = sampling.calc_uniform_sample_counts(size, len(path.edges))
    if sm.latest_selected_path is None or sm.latest_selected_path.description != path.description:
        loader.set_sec_path_mab_route_for_fixed_batch(path, size, counts)
    else:
        loader.reset_sec_path_mab_route_for_fixed_batch(size, counts)
    sm.latest_selected_path = path
    sm.client_detailed_info.batch_size = size
    if sm.traffic is None:
        sm.traffic = NativeMabTraffic(sm)
    sent_at = time.time()
    if sm.results is not None:
        sm.results.begin_batch(sm.latest_sending_epoch + 1, path, sent_at, selection_seconds, size,
                               selection_at_seconds=selection_at_seconds)
    before = int(sm.traffic.status()["mab_packets"])
    complete = sm.traffic.start()
    if complete is not False:
        actual = int(sm.traffic.status()["mab_packets"]) - before
        if complete and actual != size:
            raise RuntimeError("fixed throughput sampling count mismatch")
        sm.record_fixed_batch(path, probabilities, sent_at, selection_seconds, size, actual_packets=actual)
    return []


def start_fixed_batch_normal_throughput(sm):
    """维持原策略：收到反馈后重新选路，未收到反馈时沿用路径并继续发批。"""
    osmd.init_all_edges_probabilities(sm)
    if sm.results is not None:
        sm.results.initialize()
    while not sm.expired():
        if sm.retrieved_acks:
            started = time.monotonic()
            osmd.set_current_edges_probability(sm)
            distribution = osmd.decompose_to_get_path_probabilities(sm)
            if sm.results is not None:
                sm.results.publish_model()
            path = osmd.determine_current_epoch_selected_path(sm, distribution)
            selection_seconds = time.monotonic() - started
        else:
            path, selection_seconds = sm.latest_selected_path, None
        # 沿用路径的批次也登记本次确认采用旧路径的时刻，不沿用上次抽签时间。
        selection_at_seconds = sm.results.relative_seconds() if sm.results is not None else None
        feedbacks = forward_real_packets_or_retrieve_acks_for_fixed_batch_normal_throughput(
            sm, path, selection_seconds, selection_at_seconds)
        sm.retrieved_acks = bool(feedbacks)
        for feedback in feedbacks:
            update_fixed_batch_feedback(sm, feedback)
