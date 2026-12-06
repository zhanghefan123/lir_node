"""同一源节点的跨目标段质量表；只接受真实反馈，不读取故障真值。

以批次最后提交时间分桶；每个目标在桶内先求均值，再对目标等权平均。
每个发布周期最多应用一次新梯度，不按到达的 ACK/批次数重复惩罚共享边。
这是一种共享质量估计，不是原单目标 loss/p 的无偏估计。
"""
from dataclasses import dataclass, field
import math
import time

UPDATE_SECONDS = 0.1
MAX_AGE_SECONDS = 5.0
POLICY = "shared_edge_observation_mirror_v1"


@dataclass
class EdgeQuality:
    """一条真实有向边的最新发送时间桶，内存不随运行时间增长。"""
    identity: tuple
    window: int = -1
    observed_at: float = 0.0
    contributors: dict = field(default_factory=dict)
    loss: object = None
    version: int = 0
    published_observed_at: float = 0.0
    published_contributors: int = 0


class SharedEdgeQuality:
    """由节点控制器串行调用；同一 edge_id 在所有目标中必须代表相同出边。"""
    def __init__(self, update_seconds=UPDATE_SECONDS, max_age_seconds=MAX_AGE_SECONDS):
        """固定发布节拍与观测有效期；两者均使用节点本地单调时间。"""
        if not 0 < update_seconds <= max_age_seconds or not math.isfinite(max_age_seconds):
            raise ValueError("invalid shared quality timing")
        self.update_seconds, self.max_age_seconds = update_seconds, max_age_seconds
        self.edges, self.peer_edges, self.last_sequence = {}, {}, {}
        self.dirty = set()
        self.version = self.accepted_batches = self.duplicate_batches = self.stale_observations = 0
        self.last_publish = time.monotonic()

    def register(self, target, graph):
        """校验方向及平行链路身份；仅共享观测数据，不共享可变的 OSMD 边对象。"""
        if target in self.peer_edges:
            raise ValueError("duplicate shared quality peer")
        identities = {edge.description: (edge.source.id, edge.target.id, edge.output_interface.link_identifier)
                      for edge in graph.edges}
        for edge_id, identity in identities.items():
            if edge_id in self.edges and self.edges[edge_id].identity != identity:
                raise ValueError(f"conflicting directed edge identity: {edge_id}")
        for edge_id, identity in identities.items():
            self.edges.setdefault(edge_id, EdgeQuality(identity))
        self.peer_edges[target] = frozenset(identities)
        self.last_sequence[target] = 0

    def ingest(self, target, batch, observations, now=None):
        """按单调逻辑批次去重；晚到的旧时间桶不能覆盖较新的观测。"""
        now = time.monotonic() if now is None else now
        if target not in self.peer_edges or not set(observations) <= self.peer_edges[target]:
            raise ValueError("shared feedback contains edges outside its source peer graph")
        if batch.sequence <= self.last_sequence[target]:
            self.duplicate_batches += 1
            return False
        if (not batch.sent_done or not 0 < batch.sent_at <= batch.sent_end <= now or
                any(not math.isfinite(value) or not 0 <= value <= 1 for value in observations.values())):
            raise ValueError("invalid shared observation or sending timestamp")
        self.last_sequence[target] = batch.sequence
        self.accepted_batches += 1
        bucket = math.floor(batch.sent_end / self.update_seconds)
        for edge_id, loss in observations.items():
            cell = self.edges[edge_id]
            if now - batch.sent_end > self.max_age_seconds or bucket < cell.window:
                self.stale_observations += 1
                continue
            if bucket > cell.window:
                cell.window = bucket
                cell.contributors.clear()
            total, count = cell.contributors.get(target, (0.0, 0))
            cell.contributors[target] = (total + loss, count + 1)
            cell.observed_at = max(cell.observed_at, batch.sent_end)
            self.dirty.add(edge_id)
        return True

    def publish(self, now=None):
        """最多每 100 ms 发布一次变化的段；无新观测不重放旧损失，过期不等于健康。"""
        now = time.monotonic() if now is None else now
        if now - self.last_publish < self.update_seconds:
            return None
        self.last_publish = now
        changed = set(self.dirty)
        changed.update(key for key, cell in self.edges.items()
                       if cell.loss is not None and now - cell.observed_at > self.max_age_seconds)
        if not changed:
            return None
        self.dirty.clear()
        self.version += 1
        observations = {}
        for edge_id in changed:
            cell = self.edges[edge_id]
            if now - cell.observed_at > self.max_age_seconds:
                cell.loss = None
                cell.contributors.clear()
            else:
                means = [total / count for total, count in cell.contributors.values()]
                cell.loss = math.fsum(means) / len(means)
                observations[edge_id] = cell.loss
            cell.version = self.version
            cell.published_observed_at = cell.observed_at
            cell.published_contributors = len(cell.contributors)
        return self.version, observations

    def snapshot(self, target=None):
        """返回已发布质量及观测年龄；读取状态本身不发布或推进学习。"""
        now = time.monotonic()
        fresh = {key: cell for key, cell in self.edges.items()
                 if cell.loss is not None and now - cell.published_observed_at <= self.max_age_seconds}
        result = dict(policy=POLICY, version=self.version, window_ms=round(self.update_seconds * 1000),
                      max_age_ms=round(self.max_age_seconds * 1000), edges=len(self.edges),
                      observed_edges=len(fresh), accepted_batches=self.accepted_batches,
                      duplicate_batches=self.duplicate_batches, stale_observations=self.stale_observations)
        if target is not None:
            result["qualities"] = [dict(edge_id=key, loss=cell.loss if key in fresh else None,
                age_ms=round((now - cell.published_observed_at) * 1000) if cell.published_observed_at else None,
                version=cell.version, contributors=cell.published_contributors)
                for key, cell in sorted(self.edges.items()) if key in self.peer_edges[target]]
        return result
