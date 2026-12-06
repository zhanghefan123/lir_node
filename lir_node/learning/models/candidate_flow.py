"""在显式候选路径凸包上维护路径概率与真实边边际概率。

调用关系：
    osmd 委托本模块初始化、分解和投影；不依赖图的拓扑排序，可用于含环图上的已限定简单路径集。
"""
import math
from learning.algorithms import probabilities as pm


class CandidateFlow:
    """显式候选路径分布及其真实边边际概率的凸包模型。"""
    # 收敛容差与路径概率下限分开：下限统一取总探索质量 / 候选路径数。
    TOLERANCE = 1e-8
    MAX_ITERATIONS = 10000

    def __init__(self, graph):
        """缓存路径到真实边的关系，在带统一路径下限的单纯形上初始化。"""
        self.edges = list(graph.edges)
        self.paths = list(graph.available_paths)
        indices = {edge.description: index for index, edge in enumerate(self.edges)}
        self.incidence = [tuple(indices[edge.description] for edge in path.edges) for path in self.paths]
        if not self.paths:
            raise ValueError("candidate OSMD requires at least one path")
        self.edge_paths = [[i for i, edges in enumerate(self.incidence) if e in edges]
                           for e in range(len(self.edges))]
        if any(not paths for paths in self.edge_paths):
            raise ValueError("candidate OSMD contains an uncovered edge")
        self.floor = pm.minimum_probability(len(self.paths))
        self.probabilities = pm.prepare_discrete([1.0] * len(self.paths))[1]

    def _marginals(self, probabilities):
        """将路径概率按关联矩阵累加为各真实边的边际概率。"""
        return [math.fsum(probabilities[i] for i in paths) for paths in self.edge_paths]

    def initialize(self):
        """初始化候选路径分布并将对应边际概率写入边历史。"""
        self.probabilities = pm.prepare_discrete([1.0] * len(self.paths))[1]
        for edge, marginal in zip(self.edges, self._marginals(self.probabilities)):
            edge.log_probability = math.log(marginal)
            edge.explore_probabilities.append(marginal)

    def reset_flow(self):
        """保持显式路径分布不变；此模型的分解无需破坏性重置剩余边流。"""
        # 显式保存的路径概率不会被分解过程原地消耗。
        for edge in self.edges:
            edge.current_edge_probability = edge.explore_probabilities[-1]

    def decompose(self):
        """返回按路径描述索引的当前显式路径概率分布。"""
        return {path.description: probability for path, probability in zip(self.paths, self.probabilities)}

    def project(self):
        """在候选路径概率单纯形上迭代投影边权重，满足收敛条件后一次性提交概率。

        内部协作：
            `learning.models.candidate_flow.CandidateFlow._marginals`
        """
        log_weights = [edge.log_weight for edge in self.edges]
        if any(value is None or not math.isfinite(value) for value in log_weights):
            raise ValueError("candidate OSMD requires finite log mirror weights")
        # 在副本上计算；投影失败时不能只替换一部分策略概率。
        probabilities = list(self.probabilities)
        for _ in range(self.MAX_ITERATIONS):
            marginals = self._marginals(probabilities)
            if any(not math.isfinite(x) or x <= 0 for x in marginals):
                raise FloatingPointError("candidate OSMD lost a positive edge marginal")
            edge_gradient = [math.log(x) - w for x, w in zip(marginals, log_weights)]
            gradients = [math.fsum(edge_gradient[e] for e in edges) for edges in self.incidence]
            receiver = min(range(len(gradients)), key=gradients.__getitem__)
            minimum = gradients[receiver]
            # 一阶间隙只计可转移质量 p-floor，保留每条路径的强制探索质量。
            # 仅因步长很小不能判定投影已经收敛。
            gap = math.fsum((p - self.floor) * (g - minimum) for p, g in zip(probabilities, gradients))
            if gap <= self.TOLERANCE * max(1.0, math.fsum(marginals)):
                if (any(not math.isfinite(p) or p < self.floor for p in probabilities)
                        or abs(math.fsum(probabilities) - 1.0) > 1e-10):
                    raise ValueError("candidate OSMD produced an invalid path distribution")
                # 舍入到实际采样网格后重算边际；下一轮模型与发送快照使用同一分布。
                self.probabilities = pm.prepare_discrete(probabilities)[1]
                marginals = self._marginals(self.probabilities)
                for edge, marginal in zip(self.edges, marginals):
                    edge.log_probability = math.log(marginal)
                    edge.explore_probabilities.append(marginal)
                return
            donor = max((i for i, p in enumerate(probabilities) if p > self.floor), key=gradients.__getitem__)
            added = set(self.incidence[receiver]) - set(self.incidence[donor])
            removed = set(self.incidence[donor]) - set(self.incidence[receiver])
            # 两条路径的共同边在此次成对坐标更新方向上相互抵消。
            capacity = probabilities[donor]
            # 直接累加其他路径，避免 marginal - capacity 抹掉很小的剩余质量。
            other = {e: math.fsum(probabilities[i] for i in self.edge_paths[e] if i != donor)
                     for e in removed}

            def derivative(remaining):
                """在剩余质量不低于路径下限的区间内计算转移方向导数。"""
                delta = capacity - remaining
                return (math.fsum(math.log(marginals[e] + delta) - log_weights[e] for e in added)
                        - math.fsum(math.log(other[e] + remaining) - log_weights[e] for e in removed))

            if derivative(self.floor) <= 0:
                remaining = self.floor
            else:
                low, high = self.floor, capacity
                # 在可行区间内二分，直到导数为零或到达相邻浮点数。
                for _ in range(1075):
                    middle = low + (high - low) / 2
                    if middle == low or middle == high:
                        break
                    slope = derivative(middle)
                    if slope == 0:
                        low = high = middle
                        break
                    if slope > 0:
                        low = middle
                    else:
                        high = middle
                remaining = low + (high - low) / 2
            if remaining == capacity:
                raise ValueError(f"candidate OSMD projection stalled (gap={gap:.3g})")
            probabilities[receiver] += capacity - remaining
            probabilities[donor] = remaining
        raise ValueError(f"candidate OSMD projection did not converge in {self.MAX_ITERATIONS} iterations")
