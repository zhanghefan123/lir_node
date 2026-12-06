"""管理在途批次及不可变发送快照。调用方负责串行化，内核编号允许安全循环复用。"""
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
import math


@dataclass(frozen=True, eq=False)
class SendingProbabilities(Mapping):
    """复制并校验一次后封装只读映射，供同一模型版本的批次共享。"""
    _values: object

    def __init__(self, probabilities):
        values = dict(probabilities)
        if not values or any(not math.isfinite(p) or not 0 < p <= 1 for p in values.values()):
            raise ValueError("batch requires actual positive sampling probabilities")
        object.__setattr__(self, "_values", MappingProxyType(values))

    def __getitem__(self, key):
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)


@dataclass
class Batch:
    """一个目标的一批探测/业务样本；sequence 不随内核 epoch 回绕。"""
    sequence: int
    epoch: int
    path: object
    size: int
    probabilities: object
    model_version: int = 0
    quality_version: int = 0
    token: int = 0
    initial: int = 0
    submitted: int = 0
    sent: int = 0
    sent_at: float = 0.0
    sent_end: float = 0.0
    sent_done: bool = False
    feedback_applied: bool = False


class BatchLedger:
    """共用连续发批、反馈匹配和回收逻辑；容量只限制新批，不阻塞既有业务。"""
    def __init__(self, max_inflight=65535, max_packets=None, *, ready_order=False):
        """实验受 epoch 空间限制，常驻探测另传较小的批次/总配额上限。"""
        self.max_inflight, self.max_packets = max_inflight, max_packets
        self.pending = OrderedDict()
        self.sequence = self.completed = self.settled = self.cancelled = 0
        self.pending_packets = 0
        self.ready_order = ready_order

    def __len__(self):
        return len(self.pending)

    def has_capacity(self, size):
        """发送者在安装内核新批次前检查容量。"""
        return (0 < size <= 60000 and len(self.pending) < self.max_inflight and
                (self.max_packets is None or self.pending_packets + size <= self.max_packets))

    def begin(self, epoch, path, size, probabilities, **metadata):
        """复用受校验的只读概率，其他输入仍复制；拒绝覆盖或在未发完时换路。"""
        if epoch in self.pending or not self.has_capacity(size):
            raise RuntimeError("batch ledger collision or capacity exceeded")
        if self.pending and not next(reversed(self.pending.values())).sent_done:
            raise RuntimeError("previous batch has not completed sending")
        if not isinstance(probabilities, SendingProbabilities):
            probabilities = SendingProbabilities(probabilities)
        self.sequence += 1
        batch = Batch(self.sequence, epoch, path, size, probabilities, **metadata)
        self.pending[epoch] = batch
        self.pending_packets += size
        return batch

    def complete(self, epoch, submitted, sent, sent_end=0.0):
        """应用提交数和内核成功处理数均达到配额才认定完成。"""
        batch = self.pending[epoch]
        if batch.sent_done or submitted != batch.size or sent != batch.size:
            raise RuntimeError("batch completion is duplicated or counts differ")
        batch.submitted, batch.sent_done = submitted, True
        batch.sent = sent
        batch.sent_end = sent_end
        self.completed += 1
        return batch

    def close_partial(self, epoch, sent, sent_end=0.0):
        """兼容持续 throughput 的超时封口；可结算尾批，但不计为完整发送批次。"""
        batch = self.pending[epoch]
        if batch.sent_done or not 0 <= sent < batch.size:
            raise RuntimeError("invalid partial batch closure")
        batch.sent, batch.sent_done, batch.sent_end = sent, True, sent_end
        return batch

    def oldest(self):
        """无反馈可读时返回 None，不等待下一批或网络 ACK。"""
        return next(iter(self.pending.values()), None)

    def ready(self, epoch):
        """按实际 epoch 匹配已完成批次；顺序模式仍要求队首，回收后不能重复应用。"""
        batch = self.pending.get(epoch) if self.ready_order else self.oldest()
        if batch is None or batch.epoch != epoch or not batch.sent_done:
            raise RuntimeError("feedback has no matching completed batch")
        return batch

    def settle(self, feedback, apply=None, retire=None):
        """绑定历史快照后应用一次；retire 重试不会重复应用已成功处理的反馈。"""
        batch = self.ready(feedback.epoch_id)
        feedback.retrieved_epoch_selected_path = batch.path
        feedback.send_probabilities = batch.probabilities
        feedback.batch_sequence = batch.sequence
        if not batch.feedback_applied:
            if apply is not None:
                apply(batch, feedback)
            batch.feedback_applied = True
        if retire is not None:
            retire(batch)
        del self.pending[batch.epoch]
        self.pending_packets -= batch.size
        self.settled += 1
        return batch

    def cancel_remaining(self):
        """停止后释放用户态快照，不生成伪反馈或把尾批当成已结算。"""
        self.cancelled += len(self.pending)
        self.pending.clear()
        self.pending_packets = 0
