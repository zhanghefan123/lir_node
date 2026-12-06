"""保存一次学习运行的图、参数、批次、反馈及完整故障计划。

调用关系：
    controllers 创建 Simulator；strategies 读写学习状态；faults.timeline 加载计划；results 记录批次和反馈。
"""
import logging
import threading
import time
from typing import Set, Optional
from dataclasses import dataclass
from learning.models import sim_path as sppm
from learning.models import types as tm, sim_graph as sgm
from traffic.models import client as cdim
from learning.traffic import NativeMabTraffic
from learning.batching.ledger import BatchLedger, SendingProbabilities

# 学习模块共用的日志器，不在此处配置输出处理器。
simulator_logger = logging.getLogger("ModuleSimulator")


@dataclass
class SimulatorParams:
    """一次学习运行的采样、学习率、时长和 regret 输出参数。"""
    number_of_pkts_per_link_or_batch_size: int = -1  # 单个批次内部的包的数量
    max_sampling_packets: int = 60000  # 动态批次的采样包数上限，达到即关闭采样。
    learning_rate: float = -1  # 学习率，控制每次更新权重的幅度
    learning_rate_mode: str = "constant"  # 可选按本批上游反馈成功比例缩放逐段学习率。
    feedback_update_mode: str = "batch_level"
    sampling_mode: str = "independent"
    fixed_batch_packets: int = 0
    full_correlated_samples_per_batch: int = 0
    osmd_mode: str = "standard"  # window_sum 从固定初始参考状态使用窗口累计贡献。
    osmd_window_size: int = 0  # 最近实际学习更新次数，不是时间或发送批次跨度。
    osmd_window_allowed: bool = False  # 仅自动 UDP regret 入口授权窗口模式。
    learning_loss_source: str = "sampled"  # 只选择输入损失；反馈时机和 OSMD 相同。
    oracle_tracking: bool = False  # 自动 fixed-batch UDP regret 才记录计划真值。
    edge_flow_floor: float = 1e-6  # 近似模式分解前的边流下限，不是最终边际下限。
    minimum_delivery_ratio: float = -1  # 最小的交付率
    enable_dade_algorithm: bool = False  # 是否启用 dade 算法 (delay adaptive algorithm)
    min_ack_for_rtt_estimation: int = 50
    sampling_timeout_ms: int = 1000  # 动态采样时限，与采样关闭后的 RTO 分开。
    experiment_time_elapsed_ms: int = 30 * 1000
    drain_seconds: int = 5  # 测量截止后的队列与反馈收尾上限，所有等待共用截止时刻。
    regret_window_ms: int = 100
    regret_packet_trace: bool = False


class Simulator:
    """一次学习运行的共享状态，连接图模型、发送批次、反馈、故障与结果记录。"""
    def __init__(self, simulator_params: Optional[SimulatorParams],
                 client_detailed_info: Optional[cdim.ClientDetailedInfo]):
        """建立学习上下文、停止事件、图锁及反馈历史容器，具体图结构由 initialize 后续加载。"""

        # ----------------------------- 一般参数 -----------------------------
        self.sim_graph: Optional[sgm.SimGraph] = None  # 模拟图 (SimGraph)，初始为 None
        self.simulator_params: SimulatorParams = simulator_params  # 模拟图的配置参数
        self.client_detailed_info: cdim.ClientDetailedInfo = client_detailed_info  # 发送udp客户端的信息
        self.traffic: Optional[NativeMabTraffic] = None  # 一开始不进行设置, 在发送包的时候设置
        self.path_probability_observer = None  # 页面按需记录选路分布；CLI 默认不记录。
        self.simulator_init_steps: Set[str] = set()  # Go 中的 map[string]struct{} 在 Python 中是标准的 Set (集合)
        self.rectified_loss_calculating_type: str = tm.RectifiedLossCalculateType.TYPE_SCALING  # loss 计算方式
        self.sync_timestamp = 0
        self.regret_oracle_lock = threading.Lock()
        self.regret_collector = None  # 仅 regret 实验激活，常驻 P2P 不发布实验版本。
        self.fault_plan = None  # 在线实验的完整时间表，准备完成后由内核按共同起点查询。
        self.fault_plan_owner = None  # 加载失败时也保留运行身份，供停止/重置屏障清理。
        self.packet_best_path_id = 1
        self.stop_event = threading.Event()
        self.epoch_base = 0  # 内核轮次基准；实验局部轮次加此值后才能与内核轮次对应。
        # ----------------------------- 一般参数 -----------------------------

        # ----------------------------- fixed batch 相关参数 -----------------------------
        self.batches = BatchLedger()  # 每个目标独立实例，实验与常驻探测共用生命周期。
        self.latest_sending_epoch: int = 0  # 当前实验内已登记的发送批次编号，不是模型状态编号。
        self.results = None  # 仅实验入口启用统一记录；常驻业务不积累实验结果。
        self.learning_timing = None  # 异步学习父进程的阶段统计，每次运行独立创建。
        self.osmd_window = None  # 每组实验独立创建，不能随拓扑复用继承。
        # ----------------------------- fixed batch 相关参数 -----------------------------

        # ----------------------------- fixed/dynamic batch 相关参数 -----------------------------
        self.retrieved_acks: bool = True  # 是否返回了 ack
        self.dynamic_sending_probabilities = {}  # 当前动态批次发送时的段边际概率快照。
        self.latest_selected_path: Optional[sppm.SimPath] = None  # 当前下发的路径是什么
        self.latest_acks_epoch: int = 0  # 最新处理的反馈批次编号，可能落后于发送批次。
        # ----------------------------- fixed/dynamic batch 相关参数 -----------------------------

    def expired(self):
        """判断停止事件是否已设置，或同步起点加实验时长是否已到期。"""
        if hasattr(self, "sync_monotonic"):
            return self.stop_event.is_set() or time.monotonic() >= self.sync_monotonic + self.simulator_params.experiment_time_elapsed_ms / 1000
        return self.stop_event.is_set() or time.time() * 1000 >= self.sync_timestamp + self.simulator_params.experiment_time_elapsed_ms

    def measurement_deadline(self):
        """返回共同单调测量截止时刻；独立调用在首次查询时固定墙钟换算结果。"""
        if not hasattr(self, "sync_monotonic"):
            self.sync_monotonic = time.monotonic() + self.sync_timestamp / 1000 - time.time()
        return self.sync_monotonic + self.simulator_params.experiment_time_elapsed_ms / 1000

    def drain_deadline(self):
        """所有收尾阶段共用此截止，不因阶段切换重新开始计时。"""
        return self.measurement_deadline() + self.simulator_params.drain_seconds

    def current_feedback(self, feedbacks):
        """核对整组反馈的唯一编号与发送快照，再换算成实验编号；不按接收位置猜路径。"""
        from network.kernel.feedback_codec import FeedbackReader, MabFeedbackError
        if len(feedbacks) > len(self.batches):
            raise MabFeedbackError("MAB feedback exceeds pending batch count")
        seen = set()
        for index, feedback in enumerate(feedbacks):
            epoch = feedback.epoch_id - self.epoch_base
            if epoch in seen:
                raise MabFeedbackError("MAB feedback repeats a batch")
            seen.add(epoch)
            if not self.batches.ready_order:
                FeedbackReader.check_epoch(feedback.epoch_id,
                                           self.epoch_base + self.latest_acks_epoch + index + 1)
            batch = self.batches.pending.get(epoch)
            if batch is None or not batch.sent_done:
                raise MabFeedbackError("MAB feedback has no completed sending batch")
        for feedback in feedbacks:
            feedback.epoch_id -= self.epoch_base
        return feedbacks

    def collect_fixed_batch_feedback(self):
        """消费已推送到本地的反馈，不向内核请求反馈。"""
        if self.traffic is None or self.traffic.feedback_stream is None or not self.batches:
            return []
        stream = self.traffic.feedback_stream
        stream.receive()
        feedbacks = []
        while stream.peek() is not None and len(feedbacks) < 16:
            epoch = stream.peek().epoch_id - self.epoch_base
            batch = self.batches.pending.get(epoch)
            if batch is None or not batch.sent_done:
                break
            feedbacks.append(stream.pop())
        return self.apply_fixed_batch_feedback(feedbacks)

    def apply_fixed_batch_feedback(self, feedbacks):
        """通过公共账本关联发送快照，再执行实验统计，不在此处改变模型。"""
        feedbacks = self.current_feedback(feedbacks)
        for feedback in feedbacks:
            self.batches.settle(feedback)
            self.latest_acks_epoch = feedback.epoch_id
            expected = (sum(feedback.expected_ack_counts) if hasattr(feedback, "expected_ack_counts")
                        else feedback.expected_ack_count)
            if getattr(feedback, "sampling_mode", "independent") != "independent":
                # 动态 send_elapsed 只覆盖采样阶段，不能把后续等待期业务放进分子。
                expected = (feedback.sampled_data_packets if hasattr(feedback, "number_of_sampling_packets")
                            else feedback.business_packets)
            self.sim_graph.sending_elapsed_list.append(feedback.sending_time_elapsed)
            self.sim_graph.packet_sending_rate.append(expected * 1e6 / max(1, feedback.sending_time_elapsed))
            self.sim_graph.retrieved_timestamp_list.append(time.time())
            if self.results is not None:
                self.results.receive_feedback(feedback, feedback.retrieved_epoch_selected_path)
        return feedbacks

    def record_fixed_batch(self, path, probability_snapshot, sent_at, selection_seconds, batch_size,
                           model_version=None, actual_packets=None):
        """登记已结束采样的批次；throughput 可显式登记封口尾批，不能冒充发满。"""
        epoch = self.latest_sending_epoch + 1
        if model_version is None:
            model_version = self.results.state_id if self.results is not None else self.latest_acks_epoch
        probabilities = (probability_snapshot if isinstance(probability_snapshot, SendingProbabilities)
                         else {item.description: probability for item, probability in probability_snapshot})
        self.batches.begin(epoch, path, batch_size, probabilities,
                           sent_at=sent_at, model_version=model_version)
        if actual_packets is None or actual_packets == batch_size:
            self.batches.complete(epoch, batch_size, batch_size, time.monotonic())
        else:
            self.batches.close_partial(epoch, actual_packets, time.monotonic())
        self.latest_sending_epoch = epoch
        self.sim_graph.sending_epochs.append(epoch)
        self.sim_graph.relied_acks_epochs.append(self.latest_acks_epoch)
        self.sim_graph.selected_paths.append(path)
        self.sim_graph.sending_timestamp_list.append(sent_at)
        self.sim_graph.determine_path_time_elapsed_list.append(selection_seconds)
        if self.results is not None:
            if actual_packets is None or actual_packets == batch_size:
                self.results.complete_sampling(epoch)
            else:
                self.results.batches[epoch].update(sampling_complete=False, sample_packets=actual_packets)

# 全局 simulator
simulator_instance: Optional[Simulator] = Simulator(SimulatorParams(), None)
