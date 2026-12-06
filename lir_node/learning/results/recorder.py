"""统一记录学习批次、ACK 反馈与模型概率状态。

调用关系：
    experiment 创建记录器；策略依次调用 initialize、begin_batch、receive_feedback、update；结束时 write 输出两张表。
"""
import csv
import json
import os
import time
from pathlib import Path
from learning.results.timing import stage


RESULT_MEMORY_BUDGET = 512 * 1024 * 1024


def validate_memory_budget(sm, epochs, path_bandit):
    """按批次、模型快照及字典开销保守估算；动态批数不确定，另在登记时限流。"""
    paths = len(sm.sim_graph.available_paths)
    arms = paths if path_bandit else len(sm.sim_graph.edges)
    per_epoch = 8192 + 96 * (arms + 2 * paths)
    if sm.simulator_params.sampling_mode != "independent":
        per_epoch += 4096 * max(len(path.edges) for path in sm.sim_graph.available_paths)
    if sm.simulator_params.feedback_update_mode == "segment_level":
        # 最坏每段一份模型；路径质量元组、字典及段事件均计入，不溢出到磁盘。
        targets = max(len(path.edges) for path in sm.sim_graph.available_paths)
        per_epoch += (targets - 1) * (4096 + 96 * arms + 32 * paths) + targets * 2048
    # 队列只存非零贡献，预留字典、浮点对象及周期重算临时空间。
    window_bytes = 0
    if sm.simulator_params.osmd_mode == "window_sum":
        nonzero = 1 if path_bandit else max(len(path.edges) for path in sm.sim_graph.available_paths)
        window_bytes = 128 * arms + sm.simulator_params.osmd_window_size * (128 + 256 * nonzero)
    sm.result_record_limit = min(65534, (RESULT_MEMORY_BUDGET - window_bytes) // per_epoch)
    if sm.result_record_limit < 1 or (not sm.traffic.dynamic and epochs is not None and epochs > sm.result_record_limit):
        raise ValueError("in-memory results exceed the 512 MiB estimate; increase batch size or shorten duration")


class ResultRecorder:
    """关联发送批次与学习模型状态的统一 CSV 记录器。"""
    BATCH_COLUMNS = ["sampling_mode", "business_packets", "ack_requests", "observed_edges", "unknown_segments", "invalid_segments", "epoch", "path_id", "path_edges", "model_state_id", "relied_feedback_epoch",
                     "sent_at", "selection_at_seconds", "feedback_at", "target_samples", "sample_packets", "unsampled_packets",
                     "sampling_complete", "submitted_packets", "deadline_discarded_packets",
                     "send_elapsed_us", "collect_ack_us", "wait_rto_us", "selection_seconds",
                     "feedback_reason", "feedback_missing_acks", "feedback_deadline_monotonic_us",
                     "feedback_settled_monotonic_us", "feedback_wait_us", "rto_initial_us", "rto_final_us",
                     "rto_source", "rtt_srtt_us", "rtt_samples",
                     "sampling_close_reason", "sampling_timeout_us", "feedback_status", "feedback_used_for_learning",
                     "expected_acks", "received_acks", "observed_losses",
                     "fault_version_packet_counts", "oracle_failure_rates", "sampled_losses", "oracle_losses",
                     "learning_losses", "edge_learning_rates"]
    LEARNING_COLUMNS = ["state_id", "feedback_epochs",
                        "model_updated_seconds", "model_published_seconds"]
    DEBUG_COLUMNS = ["update_seconds", "learning_rate"]
    DEBUG_ARM_COLUMNS = ["weight", "log_weight", "log_probability"]

    def __init__(self, simulator, path_bandit=False):
        """绑定学习上下文，选择边或路径作为动作，并建立批次、反馈和模型状态容器。"""
        self.sm = simulator
        self.arm_type = "path" if path_bandit else "edge"
        self.arms = simulator.sim_graph.available_paths if path_bandit else simulator.sim_graph.edges
        self.arm_columns = {self._arm_id(arm): f"{self.arm_type}_{self._arm_id(arm)}" for arm in self.arms}
        if len(self.arm_columns) != len(self.arms):
            raise ValueError("MAB result arm IDs must be unique")
        self.probability_columns = {arm_id: f"probability_{name}" for arm_id, name in self.arm_columns.items()}
        self.debug_arm_columns = {arm_id: tuple(f"{field}_{name}" for field in self.DEBUG_ARM_COLUMNS)
                                  for arm_id, name in self.arm_columns.items()}
        self.path_edges = {}  # 每条路径只保存一份只读边列表；生命周期与本次运行的图一致。
        self.state_id = 0  # 学习模型每更新一次递增一次；一次更新可以使用多批反馈。
        self.last_feedback_epoch = 0  # 已应用到当前模型的最后一批反馈，而非最后发送的批次。
        self.ready_order = getattr(getattr(simulator, "batches", None), "ready_order", False)
        self.applied_feedbacks = set()  # 按实际批次去重；最后处理的 epoch 不是已学习数量。
        self.model_feedbacks = {0: 0}
        self.probabilities = None
        self.batches = {}
        self.feedbacks = {}
        self.full_correlated_rows = []
        self.archived_feedbacks = set()  # 收尾仅归档，不驱动学习状态递增。
        self.learning = []
        self.model_times = {}  # 每个模型只保存一份时刻；导出时合并，发布锁内不遍历历史行。
        self.debug = os.environ.get("MAB_RESULT_DEBUG") == "1"

    def _arm_id(self, arm):
        """返回动作的稳定标识：路径编号或边描述。"""
        return arm.path_id if self.arm_type == "path" else arm.description

    def _probability_row(self, feedback_epochs):
        """保存一份完整模型快照；每个动作占一列，不复制模型编号、时间及反馈关联。"""
        row = dict(state_id=self.state_id, feedback_epochs=tuple(feedback_epochs))
        if self.sm.simulator_params.osmd_mode == "window_sum":
            row["window_occupancy"] = len(self.sm.osmd_window.history)
        row.update({self.probability_columns[arm_id]: probability
                    for arm_id, probability in self.probabilities.items()})
        return row

    def _learning_columns(self):
        """按图中稳定动作顺序生成宽表表头；调试参数也按模型或动作分别记录。"""
        columns = self.LEARNING_COLUMNS + list(self.probability_columns.values())
        if self.sm.simulator_params.osmd_mode == "window_sum":
            columns += ["window_occupancy"]
        if self.debug:
            columns += self.DEBUG_COLUMNS + [name for names in self.debug_arm_columns.values() for name in names]
        return columns

    def initialize(self):
        """登记初始概率为状态 0，并拒绝重复初始化。"""
        if self.probabilities is not None:
            raise ValueError("MAB result model already initialized")
        self.probabilities = {self._arm_id(arm): arm.explore_probabilities[-1] for arm in self.arms}
        # 初始分布作为实验 0 秒基线，不把准备阶段的时刻混入测量曲线。
        self.model_times[0] = dict(model_updated_seconds=0.0, model_published_seconds=0.0)
        self.learning.append(self._probability_row([]))

    def relative_seconds(self, monotonic_at=None):
        """使用与故障计划相同的单调时钟起点，返回实验相对秒数。"""
        if self.sm.sync_monotonic is None:
            raise ValueError("MAB result requires a synchronized monotonic start")
        return (time.monotonic() if monotonic_at is None else monotonic_at) - self.sm.sync_monotonic

    def publish_model(self, state_id=None, *, monotonic_at=None):
        """登记首次交付选路端的时刻；内核选路使用提交回复中的单调时钟时间。"""
        state_id = self.state_id if state_id is None else state_id
        timing = self.model_times[state_id]
        if timing["model_published_seconds"] is None:
            timing["model_published_seconds"] = self.relative_seconds(monotonic_at)

    def begin_batch(self, epoch, path, sent_at, selection_seconds=None, target_samples=None, model_state=None,
                    *, selection_at_seconds):
        """登记连续的新批次，将选路和发送时间绑定到实际使用的模型版本。

        参数：
            epoch：当前实验内连续递增的发送批次编号，从 1 开始。
            path：该批实际选中的真实路径。
            sent_at：发送开始的实时时钟秒数。
            selection_seconds：本次选路耗时；未知时可为 None。
            target_samples：计划采样的数据包数；动态批次可不预先给定。
            model_state：异步发送使用的 (模型版本, 已消费反馈轮次)；省略时使用当前模型。
            selection_at_seconds：选路端确定本批模型和路径的相对时刻；预备首批统一为 0。
        关联：sending_batches.csv 的 model_state_id 指向 learning_probabilities.csv 的 state_id；同一模型可发送多个批次。
        """
        if len(self.batches) >= getattr(self.sm, "result_record_limit", 65534):
            raise RuntimeError("in-memory batch record capacity exhausted; stopping without disk spill")
        if self.probabilities is None or epoch != len(self.batches) + 1:
            raise ValueError("MAB result batch sequence is not initialized or continuous")
        if model_state is None and any(arm.explore_probabilities[-1] != self.probabilities[self._arm_id(arm)] for arm in self.arms):
            raise ValueError("MAB sending model has no recorded state")
        state_id, feedback_epoch = model_state if model_state is not None else (self.state_id, self.last_feedback_epoch)
        if state_id not in self.model_feedbacks or self.model_feedbacks[state_id] != feedback_epoch:
            raise ValueError("sender used an unknown model state")
        cached_path = self.path_edges.get(path.path_id)
        if cached_path is None or cached_path[0] is not path:
            cached_path = (path, tuple(edge.description for edge in path.edges))
            self.path_edges[path.path_id] = cached_path
        self.batches[epoch] = dict(epoch=epoch, path_id=path.path_id,
                                  path_edges=cached_path[1],
                                  model_state_id=state_id, relied_feedback_epoch=feedback_epoch,
                                  sent_at=sent_at, target_samples=target_samples,
                                  selection_seconds=selection_seconds, selection_at_seconds=selection_at_seconds)

    def record_sampling(self, epoch, submitted, sampled, cutoff, complete, *, unsampled=0):
        """记录有限发送器的实际处理量；截止尾批保留真实样本量，不补成目标配额。"""
        if submitted != sampled + cutoff + unsampled:
            raise ValueError("batch submitted and processed counts differ")
        if complete and (sampled != self.batches[epoch]["target_samples"] or cutoff):
            raise ValueError("complete batch does not match its sampling quota")
        self.batches[epoch].update(submitted_packets=submitted, sample_packets=sampled,
                                   deadline_discarded_packets=cutoff, unsampled_packets=unsampled,
                                   sampling_complete=complete)

    def complete_sampling(self, epoch):
        """标记批次采样配额已完成；已知目标配额时同步记录实际采样包数。"""
        batch = self.batches[epoch]
        if batch["target_samples"] is not None and batch.get("sample_packets") is not None and batch["sample_packets"] != batch["target_samples"]:
            raise ValueError("cannot mark a partial sampling batch complete")
        batch["sampling_complete"] = True
        if batch["target_samples"] is not None:
            batch["sample_packets"] = batch["target_samples"]

    def receive_feedback(self, feedback, path, epoch=None, for_learning=True):
        """核对反馈与批次路径、维度和包数，保存实际 ACK 计数及动态或固定批次耗时。"""
        epoch = feedback.epoch_id if epoch is None else epoch
        if (epoch in self.feedbacks or epoch not in self.batches or
                (not self.ready_order and epoch != len(self.feedbacks) + 1)):
            raise ValueError("MAB feedback is duplicated or has no matching result batch")
        batch = self.batches[epoch]
        if batch["path_id"] != path.path_id:
            raise ValueError("MAB result feedback path mismatch")
        mode = getattr(feedback, "sampling_mode", "independent")
        correlated = mode != "independent"
        if mode != self.sm.simulator_params.sampling_mode:
            raise ValueError("feedback and configured sampling mode differ")
        if correlated:
            from learning.algorithms.link_feedback import feedback_observations
            observed = feedback_observations(feedback, path)
            rows = feedback.correlated_rows
            dynamic = hasattr(feedback, "number_of_sampling_packets")
            # 动态账本只冻结采样数；完整业务数还包含收尾期间继续发送的普通包。
            if ((batch.get("sample_packets") != feedback.sampled_data_packets if dynamic else
                 batch.get("business_packets") != feedback.business_packets) or
                    batch.get("ack_requests") != sum(feedback.expected_ack_counts)):
                raise ValueError("correlated feedback and sending ledger differ")
            if dynamic:
                batch["business_packets"] = feedback.business_packets
            self.full_correlated_rows.extend(
                dict(epoch=epoch, path_id=path.path_id, **row) for row in rows)
            batch.update(observed_edges=len(observed))
            batch.update({"unknown_segments": sum(r["state"] == "unknown" for r in rows),
                          "invalid_segments": sum(r["state"] == "invalid" for r in rows)})
            counts = {f"slot_{i}": (m, y) for i, (m, y) in enumerate(zip(feedback.expected_ack_counts, feedback.retrieved_ack_counts))}
        elif self.arm_type == "path":
            counts = {path.path_id: (feedback.expected_ack_count, feedback.retrieved_ack_count)}
        else:
            path.validate_feedback(feedback.expected_ack_counts, feedback.retrieved_ack_counts,
                                   getattr(feedback, "number_of_sample_nodes", None))
            counts = {edge.description: (feedback.expected_ack_counts[index], feedback.retrieved_ack_counts[index])
                      for index, edge in enumerate(path.edges)}
        sample_packets = feedback.sampled_data_packets if correlated else sum(expected for expected, _ in counts.values())
        if hasattr(feedback, "number_of_sampling_packets"):
            if feedback.number_of_sampling_packets != sample_packets:
                raise ValueError("MAB sampling packet count disagrees with expected ACKs")
            batch.update(unsampled_packets=feedback.number_of_unsamping_packets,
                         collect_ack_us=feedback.collect_enough_ack_time_elapsed,
                         wait_rto_us=feedback.reach_timeout_time_elapsed)
        else:
            batch["send_elapsed_us"] = feedback.sending_time_elapsed
        if batch.get("sample_packets") is not None and batch["sample_packets"] != sample_packets:
            raise ValueError("MAB completed sampling count disagrees with feedback")
        batch.update(feedback_at=time.time(), sample_packets=sample_packets,
                     feedback_status="settled", feedback_used_for_learning=for_learning)
        batch.setdefault("sampling_complete", True)
        if not for_learning:
            self.archived_feedbacks.add(epoch)
        timing = getattr(feedback, "timing", None)
        sampling = getattr(feedback, "sampling", None)
        if sampling is not None:
            if getattr(self.sm, "rto_config", None) is not None and not sampling:
                raise ValueError("dynamic feedback lacks sampling diagnostics; update kernel and node together")
            batch.update(sampling)
            if not for_learning and sampling.get("sampling_close_reason") == "forced_close":
                batch["sampling_complete"] = False
        if getattr(self.sm, "rto_config", None) is not None and timing is None:
            raise ValueError("online feedback lacks required RTO diagnostics; update kernel and node together")
        if timing is not None:
            missing = sum(expected - received for expected, received in counts.values())
            if timing["feedback_missing_acks"] != missing:
                raise ValueError("RTO diagnostic missing count disagrees with feedback")
            batch.update(timing)
        if self.sm.simulator_params.oracle_tracking:
            from learning.feedback.oracle import loss_diagnostics
            with stage(self.sm, "oracle_diagnostics"):
                diagnostics = loss_diagnostics(self.sm, feedback, path)
            feedback.loss_diagnostics = diagnostics
            batch.update(diagnostics)
        self.feedbacks[epoch] = counts
        # ACK 按反馈批次保存，包括收尾仅归档的反馈；JSON 键是边描述或路径编号。
        batch["expected_acks"] = {arm_id: expected for arm_id, (expected, _) in counts.items()}
        batch["received_acks"] = {arm_id: received for arm_id, (_, received) in counts.items()}

    def archive_feedback(self, epoch):
        """已取回反馈在测量截止后只保留事实，不再要求生成对应学习状态。"""
        if epoch not in self.feedbacks or epoch in self.applied_feedbacks:
            raise ValueError("cannot archive unknown or already learned feedback")
        self.archived_feedbacks.add(epoch)
        self.batches[epoch]["feedback_used_for_learning"] = False

    def update(self, observations, update_seconds, learning_rate=None, *, edge_learning_rates=None, segment_update=False):
        """将一条或一组反馈绑定到一次模型更新，只追加一行完整概率快照。

        参数：
            observations：按实际消费顺序排列的 (反馈批次编号, 边或路径观测损失映射) 列表。
            update_seconds：本次模型更新耗时，单位为秒。
            learning_rate：可选的实际学习率，用于调试字段。
            edge_learning_rates：可选的本批路径逐段实际学习率，仅在内存保存至结束导出。
        状态：state_id 始终递增；就绪顺序模式允许 epoch 回退，但不允许重复或未登记反馈。
        区别：state_id 是学习模型状态，不是故障排名版本，也不是统计窗口编号。

        内部协作：
            `learning.results.recorder.ResultRecorder._arm_id`
        """
        updated_at = self.relative_seconds()
        epochs = [epoch for epoch, _ in observations]
        if (not epochs or len(set(epochs)) != len(epochs) or
                any(epoch in self.applied_feedbacks or epoch in self.archived_feedbacks for epoch in epochs)):
            raise ValueError("MAB model update repeats or consumes archived feedback")
        if not self.ready_order and epochs != list(range(self.last_feedback_epoch + 1, self.last_feedback_epoch + 1 + len(epochs))):
            raise ValueError("ordered MAB model updates must consume continuous feedback")
        if not segment_update and any(epoch not in self.feedbacks for epoch in epochs):
            raise ValueError("MAB model update is missing feedback counts")
        if segment_update and (self.sm.simulator_params.feedback_update_mode != "segment_level" or
                               any(epoch not in self.batches for epoch in epochs)):
            raise ValueError("invalid partial segment model update")
        self.state_id += 1
        self.model_times[self.state_id] = dict(model_updated_seconds=updated_at, model_published_seconds=None)
        self.probabilities = {self._arm_id(arm): arm.explore_probabilities[-1] for arm in self.arms}
        for epoch, losses in observations:
            # 只记录实际观测动作；未观测动作不伪造为零损失，收尾未学习的批次留空。
            if segment_update:
                self.batches[epoch].setdefault("observed_losses", {}).update(losses)
            else:
                self.batches[epoch]["observed_losses"] = dict(losses)
            if edge_learning_rates is not None:
                self.batches[epoch]["edge_learning_rates"] = dict(edge_learning_rates)
        row = self._probability_row(epochs)
        if self.debug:
            row.update(update_seconds=update_seconds,
                       learning_rate=learning_rate if learning_rate is not None else self.sm.simulator_params.learning_rate)
            for arm in self.arms:
                names = self.debug_arm_columns[self._arm_id(arm)]
                row.update(zip(names, (arm.weights[-1], arm.log_weight, arm.log_probability)))
        self.learning.append(row)
        if not segment_update:
            self.applied_feedbacks.update(epochs)
        self.model_feedbacks[self.state_id] = epochs[-1]
        self.last_feedback_epoch = epochs[-1]

    def write(self, output_dir, partial=False):
        """正常完成时核对全部反馈；中断时导出已有行并在摘要标记 partial。"""
        if not partial and (self.probabilities is None or self.applied_feedbacks & self.archived_feedbacks or
                self.applied_feedbacks | self.archived_feedbacks != set(self.feedbacks)):
            raise ValueError("MAB result contains uninitialized or unapplied model state")
        if not partial and len(self.learning) != self.state_id + 1:
            raise ValueError("MAB result must contain exactly one row per model state")
        from learning.results.summary import require_export
        require_export(output_dir)
        output = Path(output_dir)
        output.mkdir(parents=True, exist_ok=True)
        from learning.results.summary import update_summary
        params = self.sm.simulator_params
        from learning.algorithms.numerics import learning_policy
        from learning.results.classification import summarize_classification
        from learning.algorithms.window_sum import policy as window_policy
        update_summary(output, "learning_loss", dict(source=params.learning_loss_source,
            osmd=window_policy(self.sm),
            learning_rate=params.learning_rate,
            learning_rate_mode=getattr(params, "learning_rate_mode", "constant"),
            feedback_update_mode=params.feedback_update_mode,
            sampling_mode=params.sampling_mode, fixed_batch_packets=params.fixed_batch_packets,
            full_correlated_samples_per_batch=params.full_correlated_samples_per_batch,
            partial=partial, model_initialized=self.probabilities is not None,
            unapplied_feedbacks=len(set(self.feedbacks) - self.applied_feedbacks - self.archived_feedbacks),
            learning_policy=learning_policy(len(self.sm.sim_graph.available_paths), self.sm),
            classification=summarize_classification(self.batches, self.applied_feedbacks,
                oracle_tracking=params.oracle_tracking, segment_level=params.feedback_update_mode == "segment_level"),
            oracle_tracking=params.oracle_tracking, minimum_delivery_ratio=params.minimum_delivery_ratio,
            oracle_time_basis="source_successful_send_accounting", oracle_label="threshold_of_packet_weighted_failure_rate",
            feedback_release=("target_frozen_ack_rto" if params.feedback_update_mode == "segment_level"
                              else "existing_ack_rto_settlement"),
            feedback_order=("segment_push_v6" if params.feedback_update_mode == "segment_level" else
                            "ready_deadline_push_v6" if self.ready_order else "epoch_order_v1"),
            oracle_scope="all_segments_of_selected_path",
            fault_plan_hash=getattr(self.sm, "fault_plan", {}).get("hash") if getattr(self.sm, "fault_plan", None) else None))
        if params.sampling_mode == "full_correlated":
            from learning.algorithms.full_correlated import export as export_full
            export_full(self, output, partial)
        if params.feedback_update_mode == "segment_level":
            from learning.feedback.segment import export_segments
            export_segments(self.sm, output, partial)
        for name, columns, rows in (
                ("sending_batches.csv", self.BATCH_COLUMNS, self.batches.values()),
                ("learning_probabilities.csv", self._learning_columns(), self.learning)):
            with (output / name).open("w", newline="", encoding="utf-8") as stream:
                writer = csv.DictWriter(stream, fieldnames=columns)
                writer.writeheader()
                if name == "learning_probabilities.csv":
                    rows = (dict(row, **(self.model_times.get(row["state_id"], {}) if partial
                                        else self.model_times[row["state_id"]])) for row in rows)
                writer.writerows({key: json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                                   if isinstance(value, (dict, list, tuple)) else value
                                   for key, value in row.items()} for row in rows)
