"""定义解码后供各学习策略消费的反馈数据对象。

调用关系：
    MabCommands 构造对象；Simulator 将固定批次反馈关联到发送路径；策略据此计算损失。
"""
from __future__ import annotations
from typing import List, Optional
from dataclasses import dataclass
from network.kernel.feedback_codec import FeedbackStatus
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from learning.models import sim_path as spm


@dataclass
class RetrievedPathMabFeedback:
    """路径级批次的端到端 ACK 反馈及发送路径关联信息。"""
    epoch_id: int = 0  # 收到来自 epoch_id 的反馈
    sending_time_elapsed: int = 0  # 发送时间的延迟
    number_of_sample_nodes: int = 0  # 所选路径需要采样的节点的数量
    retrieved_ack_count: int = 0  # 实际收到的 ack 的数量
    expected_ack_count: int = 0  # 预计收到的 ack 的数量
    retrieved_epoch_selected_path: Optional[spm.SimPath] = None  # 获取到的 epoch 选择的路径

    def __init__(self, epoch_id: int,
                 sending_time_elapsed: int,
                 number_of_sample_nodes: int,
                 retrieved_ack_count: int,
                 expected_ack_count: int):
        """保存路径级轮次、发送耗时和端到端实际、预期 ACK 数。"""
        self.epoch_id = epoch_id
        self.sending_time_elapsed = sending_time_elapsed
        self.number_of_sample_nodes = number_of_sample_nodes
        self.retrieved_ack_count = retrieved_ack_count
        self.expected_ack_count = expected_ack_count

    def __str__(self) -> str:
        """返回反馈轮次、耗时和 ACK 计数的可读描述，用于诊断日志。"""
        return (
            f"retrieved_epoch_id: {self.epoch_id}, sending_time_elapsed: {self.sending_time_elapsed}, number_of_sample_nodes: {self.number_of_sample_nodes},"
            f"retrieved_ack_count: {self.retrieved_ack_count}, expected_ack_count: {self.expected_ack_count}")


@dataclass
class RetrievedFixedBatchFeedback:
    """固定批次的逐采样位置 ACK 反馈及发送路径关联信息。"""
    epoch_id: int = 0  # 收到来自 epoch_id 的反馈
    sending_time_elapsed: int = 0  # 发送时间的延迟
    number_of_sample_nodes: int = 0  # 所选路径需要采样的节点的数量
    retrieved_ack_counts: Optional[List[int]] = None  # 实际收到的 ack 的数量
    expected_ack_counts: Optional[List[int]] = None  # 预计收到的 ack 的数量
    retrieved_epoch_selected_path: Optional[spm.SimPath] = None  # 获取到的 epoch 选择的路径

    def __init__(self, epoch_id: int,
                 sending_time_elapsed: int,
                 number_of_sample_nodes: int,
                 retrieved_ack_counts: List[int],
                 expected_ack_counts: List[int]):
        """保存固定批次轮次、发送耗时和逐采样位置 ACK 数组。"""
        self.epoch_id = epoch_id
        self.sending_time_elapsed = sending_time_elapsed
        self.number_of_sample_nodes = number_of_sample_nodes
        self.retrieved_ack_counts = retrieved_ack_counts
        self.expected_ack_counts = expected_ack_counts

    def __str__(self) -> str:
        """返回反馈轮次、耗时和 ACK 计数的可读描述，用于诊断日志。"""
        return (
            f"retrieved_epoch_id: {self.epoch_id}, sending_time_elapsed: {self.sending_time_elapsed}, number_of_sample_nodes: {self.number_of_sample_nodes},"
            f"retrieved_ack_counts: {self.retrieved_ack_counts}, expected_ack_counts: {self.expected_ack_counts}")


@dataclass
class RetrievedDynamicBatchFeedback:
    """动态批次的采样数、等待耗时、ACK 数组和状态信息。"""
    epoch_id: int = 0
    collect_enough_ack_time_elapsed: int = 0
    reach_timeout_time_elapsed: int = 0
    number_of_sampling_packets: int = 0
    number_of_unsamping_packets: int = 0
    retrieved_ack_counts: Optional[List[int]] = None  # 实际收到的 ack 的数量
    expected_ack_counts: Optional[List[int]] = None  # 预计收到的 ack 的数量
    retrieved: bool = False
    status: FeedbackStatus = FeedbackStatus.WAIT_ACK
    wait_us: int = 0

    def __str__(self) -> str:
        """返回反馈轮次、耗时和 ACK 计数的可读描述，用于诊断日志。"""
        retrieved = self.retrieved_ack_counts if self.retrieved_ack_counts is not None else []
        expected = self.expected_ack_counts if self.expected_ack_counts is not None else []
        return (
            f"[Epoch {self.epoch_id}] Batch Feedback Stats:\n"
            f"  ├─ Timing: collected_ack={self.collect_enough_ack_time_elapsed} | timeout={self.reach_timeout_time_elapsed}\n"
            f"  ├─ Packets: sampled={self.number_of_sampling_packets} | unsampled={self.number_of_unsamping_packets}\n"
            f"  └─ ACKs: retrieved={retrieved} | expected={expected}"
        )
