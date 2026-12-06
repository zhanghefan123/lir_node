"""通过虚拟弧补齐不同长度路径，完成等深度流投影。

调用关系：
    direct_paths 为适用的 DAG 建立 PaddedFlow；osmd 委托其概率初始化、路径分解和投影。
"""
import math

import networkx as nx
from learning.algorithms import probabilities as pm
from learning.algorithms.numerics import logsumexp, unprotected_flow_from_log


class LearningArc:
    """补齐流模型中的弧，可指向真实边或仅承担虚拟长度补齐。"""
    def __init__(self, source, target, real_edge=None):
        """保存学习弧两端和可选真实边引用；没有真实边的弧仅用于补齐长度。"""
        self.source, self.target, self.real_edge = source, target, real_edge
        self.probability = self.uniform = self.remaining = 0.0
        self.log_probability = None  # 虚拟弧也持续保留对数状态。

    def log_weight(self):
        """直接返回真实边对数权重或虚拟补齐弧的对数概率。"""
        # 虚拟边损失恒为 0，镜像更新为 x * exp(-eta * 0) = x，不能固定权重为 1。
        return self.real_edge.log_weight if self.real_edge is not None else self.log_probability


class PaddedFlow:
    """对不同长度真实路径进行虚拟补齐的 DAG 流投影模型。"""
    def __init__(self, graph):
        """分析 DAG 层级并插入虚拟弧，建立等深度候选路径与弧索引。

        内部协作：
            `learning.models.padded_flow.LearningArc`
        """
        order = list(nx.topological_sort(graph.real_graph))
        depth = {graph.source_node: 0}
        outgoing = {node: [] for node in order}
        for edge in graph.edges:
            outgoing[edge.source].append(edge)
        for node in order:
            for edge in outgoing[node]:
                depth[edge.target] = max(depth.get(edge.target, 0), depth[node] + 1)
        self.hops = depth[graph.destination_node]
        identities = {node: index for index, node in enumerate(order)}
        levels = [depth[node] for node in order]
        self.source, self.target = identities[graph.source_node], identities[graph.destination_node]
        self.arcs, expanded = [], {}
        # 按最长前缀深度拆边：一条真实边 + 若干零损失虚拟边。
        # 每条真实边只有一个学习坐标，不复制共享边，不增加候选路径。
        for edge in graph.edges:
            chain = []
            current = identities[edge.source]
            for level in range(depth[edge.source] + 1, depth[edge.target] + 1):
                target = identities[edge.target]
                if level != depth[edge.target]:
                    target = len(levels)
                    levels.append(level)
                arc = LearningArc(current, target, edge if not chain else None)
                chain.append(arc)
                self.arcs.append(arc)
                current = target
            expanded[edge.description] = chain
        self.order = sorted(range(len(levels)), key=lambda node: levels[node])
        self.outgoing = [[] for _ in levels]
        for arc in self.arcs:
            self.outgoing[arc.source].append(arc)
        self.paths = {path.description: [arc for edge in path.edges for arc in expanded[edge.description]]
                      for path in graph.available_paths}
        self.probabilities = {}
        if any(len(path) != self.hops for path in self.paths.values()):
            raise ValueError("invalid equal-length learning graph")

    def initialize(self):
        """按候选路径初始化补齐流，再回写真实边的边际探索概率。"""
        probabilities = pm.prepare_discrete([1.0] * len(self.paths))[1]
        self._commit_distribution(probabilities)
        for arc in self.arcs:
            arc.uniform = arc.probability

    def _commit_distribution(self, probabilities):
        """从最终路径分布同步重建真实弧、虚拟弧和对数状态，防止采样分母漂移。"""
        masses = {arc: [] for arc in self.arcs}
        for path, probability in zip(self.paths.values(), probabilities):
            for arc in path:
                masses[arc].append(probability)
        marginals = [math.fsum(masses[arc]) for arc in self.arcs]
        if any(p <= 0 for p in marginals):
            raise ValueError("padded OSMD arc is not covered by a candidate path")
        self.probabilities = dict(zip(self.paths, probabilities))
        for arc, probability in zip(self.arcs, marginals):
            arc.probability = probability
            arc.log_probability = math.log(arc.probability)
            if arc.real_edge is not None:
                arc.real_edge.log_probability = arc.log_probability
                arc.real_edge.explore_probabilities.append(arc.probability)

    def reset_flow(self):
        """同步学习弧剩余流字段；公开的 decompose 只读取已保护的路径分布。"""
        for arc in self.arcs:
            arc.remaining = arc.probability

    def decompose(self):
        """返回已保护的路径分布；重复读取不再消耗流量或重复混入探索质量。"""
        if len(self.probabilities) != len(self.paths):
            raise ValueError("padded OSMD sampling distribution is not initialized")
        return dict(self.probabilities)

    def _decompose_unprotected_flow(self):
        """沿补齐后的候选路径提取概率质量，并校验所得分布有效且归一。"""
        # 投影产生单位 s-t 流；分解仍返回真实路径 description，供原发送器和概率图使用。
        distribution = {}
        while True:
            selected, mass = None, math.inf
            for description, path in self.paths.items():
                candidate = min(arc.remaining for arc in path)
                if 0 < candidate < mass:
                    selected, mass = description, candidate
            if selected is None:
                break
            distribution[selected] = distribution.get(selected, 0.0) + mass
            path = self.paths[selected]
            for arc in path:
                arc.remaining -= mass
        total = math.fsum(distribution.values())
        if not math.isfinite(total) or abs(total - 1.0) > 1e-7:
            raise ValueError("padded OSMD flow does not decompose to unit path probability")
        return {description: mass / total for description, mass in distribution.items()}

    def project(self):
        """在对数域递推补齐图的流投影，再将真实边边际概率追加到历史。"""
        # 延续现有逆序 potential / 正序 flow 投影，在补齐图上计算。
        # log 域避免长路径的小权重连乘下溢；只保留当轮状态，常驻学习不累积虚拟边历史。
        potentials = [-math.inf] * len(self.outgoing)
        potentials[self.target] = 0.0
        log_weights = {}
        for arc in self.arcs:
            weight = arc.log_weight()
            if weight is None or not math.isfinite(weight):
                raise ValueError("invalid OSMD log edge weight")
            log_weights[arc] = weight
        for node in reversed(self.order):
            if node == self.target:
                continue
            values = [log_weights[arc] + potentials[arc.target] for arc in self.outgoing[node]]
            potentials[node] = logsumexp(values)
        log_flows = [-math.inf] * len(self.outgoing)
        log_flows[self.source] = 0.0
        projected = []
        for node in self.order:
            arcs = self.outgoing[node]
            if not arcs:
                continue
            values = [log_weights[arc] + potentials[arc.target] for arc in arcs]
            peak = max(values)
            shifted = [value - peak for value in values]
            normalizer = logsumexp(shifted)
            for arc, value in zip(arcs, shifted):
                log_probability = log_flows[node] + value - normalizer
                probability = unprotected_flow_from_log(log_probability)
                log_flows[arc.target] = logsumexp((log_flows[arc.target], log_probability))
                projected.append((arc, probability))
        for arc, probability in projected:
            arc.remaining = probability
        mapping = self._decompose_unprotected_flow()
        probabilities = pm.mix_uniform([mapping.get(description, 0.0) for description in self.paths])
        self._commit_distribution(probabilities)
