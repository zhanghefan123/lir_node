"""保存页面展示所需的路径概率时间序列。

调用关系：
    manual 或 ChainMaker Peer 将 record 注册为选路观察器；任务状态查询通过 snapshot 返回历史。
"""
import math
import time


class PathProbabilityHistory:
    """不改变选路策略的有界路径概率观察记录器。"""
    def __init__(self, graph, endpoints):
        """保存图路径和端点描述，初始化概率历史及记录节奏。"""
        self.paths = [{"id": path.path_id,
                       "node_ids": [node.id for node in path.node_list],
                       "link_ids": [edge.output_interface.link_identifier for edge in path.edges]}
                      for path in graph.available_paths]
        self.nodes = {str(e["graph_node_id"]): e["name"][:80] for e in endpoints}
        # 保留所有路径；路径越多，时间点上限越低，控制结果体积在节点 RPC 上限内。
        self.limit = min(240, max(2, 24000 // max(1, len(self.paths))))
        self.samples = []
        self.latest = None
        self.started = None
        self.decisions = 0
        self.stride = 1
        self.error = ""

    def record(self, weights):
        """校验并归一化路径概率，按采样限制记录当前分布及相对时间。"""
        self.decisions += 1
        total = math.fsum(weights)
        if (len(weights) != len(self.paths) or not math.isfinite(total) or total <= 0
                or any(not math.isfinite(value) or value < 0 for value in weights)):
            self.error = "选路权重无效，该次概率未记录"
            return
        now = time.monotonic()
        if self.started is None:
            self.started = now
        # 选路器按整数质量比例采样；这里只对展示副本归一化和舍入，不影响学习状态。
        self.latest = {"seconds": round(now - self.started, 6), "decision": self.decisions,
                       "probabilities": [round(value / total, 8) for value in weights]}
        if (self.decisions - 1) % self.stride:
            return
        if len(self.samples) >= self.limit:
            # 对整个时间轴降采样，保留首个点；最后一次选路另存，不仅保留末尾窗口。
            self.samples = self.samples[::2]
            self.stride *= 2
        if (self.decisions - 1) % self.stride == 0:
            self.samples.append(self.latest)

    def snapshot(self):
        """返回当前概率历史快照，并按需要补充最新分布。"""
        samples = list(self.samples)
        if self.latest is not None and (not samples or samples[-1] is not self.latest):
            samples.append(self.latest)
        return {"paths": self.paths, "nodes": self.nodes, "samples": samples,
                "decisions": self.decisions, "stride": self.stride, "error": self.error}
