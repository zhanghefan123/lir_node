"""连接内核批次账本与父进程学习模型，保存批次使用的不可变概率版本。"""
import time
from learning.batching.ledger import SendingProbabilities


def sender_diagnostics(traffic):
    """采集当前已知状态；未收到最终发送数时保留未知，不推断为零。"""
    native = traffic.native_status
    submitted = traffic.submitted if traffic.sender_finished else None
    accounted = (native["sampled"] + native.get("unsampled", 0) + native["cutoff"] + native["rejected"]) if native else None
    deficit = submitted - accounted if submitted is not None and accounted is not None else None
    waiting = []
    if not traffic.sender_finished:
        waiting.append("sender_final_counters")
    if deficit is None or deficit != 0:
        waiting.append("packet_counts")
    if native is None or native["pending"]:
        waiting.append("kernel_tx_queues")
    if traffic.completed_events != traffic.batch_count:
        waiting.append("batch_records")
    if not traffic.finished:
        waiting.append("kernel_auto_stop")
    return dict(sender_finished=traffic.sender_finished, kernel_finished=traffic.finished,
                submitted_packets=submitted, accounted_packets=accounted, counter_deficit=deficit,
                recorded_batches=traffic.completed_events, kernel_batches=traffic.batch_count,
                waiting_for=waiting, native=dict(native) if native is not None else None,
                native_snapshot_age_seconds=(max(0, time.monotonic() - traffic.native_status_at)
                                             if traffic.native_status_at is not None else None),
                local_drop_scope="pv0_tx_since_auto_start; excludes_cutoff_and_mab_rejected")


def encode_routes(simulator, path_bandit, dynamic=False):
    """复用现有 MAB 编码器预编码路径模板，不生成已经不用的逐批 reset 指令。"""
    from network.kernel.mab import MabCommands
    from learning.algorithms.sampling import calc_uniform_sample_counts

    class Capture:
        """满足编码器的输出接口，避免在逐批发送路径中重复编码。"""
        value = None

        def send_netlink_data_and_retrieve_string(self, data, message_type):
            """截取编码结果，保持与实际 Netlink 方法完全相同的报文布局。"""
            self.value = data

    encoder = MabCommands()
    encoder.netlink_client = capture = Capture()
    routes = []
    from learning.algorithms.sampling import batch_packets
    if dynamic:
        sizes = {simulator.simulator_params.max_sampling_packets}
    else:
        sizes = {batch_packets(simulator.simulator_params, len(path.edges))
                 for path in simulator.sim_graph.available_paths}
    if len(sizes) != 1 or not 1 <= next(iter(sizes)) <= 60000:
        raise ValueError("fixed budget requires equal path batch sizes in 1..60000")
    size = next(iter(sizes))
    for path in simulator.sim_graph.available_paths:
        if dynamic:
            encoder.set_sec_path_mab_route_for_dynamic_batch(path, size)
        elif path_bandit:
            encoder.set_sec_path_mab_route_for_path_mab(path, size)
        else:
            # 关联模板 counts 为空，内核按该模式的独立配额生成序列。
            counts = [] if simulator.simulator_params.sampling_mode != "independent" else calc_uniform_sample_counts(size, len(path.edges))
            encoder.set_sec_path_mab_route_for_fixed_batch(path, size, counts)
        routes.append(capture.value)
    return size, routes


def model_snapshot(simulator, path_bandit, state_id, feedback_epoch):
    """取得已投影分布和概率快照，内核只按已提交的完整分布抽样。"""
    from learning.algorithms import osmd
    from learning.algorithms.probabilities import prepare_discrete
    paths = simulator.sim_graph.available_paths
    if path_bandit:
        masses, probabilities = simulator.sim_graph.path_distribution
        return dict(state_id=state_id, feedback_epoch=feedback_epoch,
                    weights=probabilities, probabilities=probabilities, masses=masses,
                    sending_probabilities=SendingProbabilities(
                        (path.description, p) for path, p in zip(paths, probabilities)))
    elif simulator.sim_graph.candidate_flow is None and simulator.sim_graph.padded_flow is None:
        # 三个只读元组来自同一次投影；近似模式也保留该版分母，不重算实际边际。
        distribution = osmd.prepared_edge_distribution(simulator.sim_graph)
        return dict(state_id=state_id, feedback_epoch=feedback_epoch,
                    weights=distribution.path_probabilities, probabilities=distribution.edge_probabilities,
                    masses=distribution.masses,
                    sending_probabilities=SendingProbabilities(
                        (edge.description, p) for edge, p in
                        zip(simulator.sim_graph.edges, distribution.edge_probabilities)))
    else:
        osmd.set_current_edges_probability(simulator)
        mapping = osmd.decompose_to_get_path_probabilities(simulator)
        weights = tuple(mapping.get(path.description, 0.0) for path in paths)
    _, path_probabilities = prepare_discrete(weights)
    probabilities = (path_probabilities if path_bandit
                     else osmd.edge_sampling_marginals(simulator.sim_graph, path_probabilities))
    arms = paths if path_bandit else simulator.sim_graph.edges
    return dict(state_id=state_id, feedback_epoch=feedback_epoch, weights=path_probabilities,
                probabilities=probabilities,
                sending_probabilities=SendingProbabilities(
                    (arm.description, p) for arm, p in zip(arms, probabilities)))


def apply_batch_record(traffic, record):
    """登记内核实际路径和模型版本，包括未发满的尾批。"""
    sm = traffic.simulator
    epoch = record["epoch"] - sm.epoch_base
    if epoch != traffic.completed_events + 1 or not 0 <= record["sampled"] <= traffic.batch_size:
        raise RuntimeError("kernel batch ledger is not contiguous")
    snapshot = traffic.snapshots[record["state_id"]]
    path = sm.sim_graph.available_paths[record["path_index"]]
    relative = record["start_us"] / 1e6 - sm.sync_monotonic if record["start_us"] else 0.0
    sent_at = sm.sync_timestamp / 1000 + relative
    selection_seconds = record["selection_us"] / 1e6
    complete = record["sampled"] > 0 if traffic.dynamic else record["sampled"] == traffic.batch_size
    mode = sm.simulator_params.sampling_mode
    correlated = mode != "independent"
    from learning.algorithms.sampling import sampled_packets
    target = (sampled_packets(sm.simulator_params, len(path.edges))
              if correlated and not traffic.dynamic else traffic.batch_size)
    if correlated != ("sample_packets" in record):
        raise RuntimeError("automatic batch sampling mode mismatch")
    if correlated:
        multiplier = len(path.edges)
        if (record["ack_requests"] != multiplier * record["sample_packets"] or
                not 0 <= record["sample_packets"] <= target or
                (not traffic.dynamic and complete and record["sample_packets"] != target) or
                (traffic.dynamic and record["sample_packets"] != record["sampled"])):
            raise RuntimeError("automatic correlated sampling budget mismatch")
    sm.results.begin_batch(epoch, path, sent_at, selection_seconds, None if traffic.dynamic else target,
                           model_state=(snapshot["state_id"], snapshot["feedback_epoch"]),
                           selection_at_seconds=0.0 if epoch == 1 else relative - selection_seconds)
    if traffic.dynamic:
        sm.results.batches[epoch].update(sample_packets=record["sampled"], sampling_complete=complete,
                                        send_elapsed_us=max(0, record["end_us"] - record["start_us"]))
        if correlated:
            # 自动账本在停止采样时封口；等待反馈期间的普通业务数稍后由结算反馈补齐。
            sm.results.batches[epoch].update(sampling_mode=mode, business_packets=record["sampled"],
                                            ack_requests=record["ack_requests"])
    else:
        sm.results.record_sampling(epoch, record["sampled"], record.get("sample_packets", record["sampled"]), 0, complete,
            unsampled=record["sampled"] - record.get("sample_packets", record["sampled"]))
        if correlated:
            sm.results.batches[epoch].update(sampling_mode=mode, business_packets=record["sampled"],
                unsampled_packets=record["sampled"] - record["sample_packets"], ack_requests=record["ack_requests"])
    if complete:
        sm.record_fixed_batch(path, snapshot["sending_probabilities"], sent_at, selection_seconds,
                              record["sampled"] if traffic.dynamic else traffic.batch_size, model_version=snapshot["state_id"])
        sm.latest_selected_path = path
        if sm.path_probability_observer is not None:
            sm.path_probability_observer(list(snapshot["weights"]))
        traffic.complete_batches += 1
    traffic.completed_events += 1


def run_learning(traffic):
    """三种在线策略共用推送循环，测量和尾部接收分开计时。"""
    from learning.results.timing import LearningTiming
    from learning.push_learning import run_push_learning
    sm = traffic.simulator
    timing = LearningTiming(sm.sync_monotonic, sm.simulator_params.experiment_time_elapsed_ms / 1000)
    sm.learning_timing = timing
    try:
        with timing.phase("learning_loop"):
            run_push_learning(traffic, timing)
        with timing.phase("feedback_drain"):
            run_push_learning(traffic, timing, drain=True)
    finally:
        timing.active = False
