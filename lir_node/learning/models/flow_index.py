"""缓存运行期间不变的真实边、候选路径和邻接关系，不保存跨批次的剩余流。"""
import math
from typing import NamedTuple, Tuple


class ProjectedDistribution(NamedTuple):
    """同次投影生成的只读分布；历史快照持有旧元组，不随下一次投影改变。"""
    masses: Tuple[int, ...]
    path_probabilities: Tuple[float, ...]
    edge_probabilities: Tuple[float, ...]


class FlowIndex:
    """保持原候选顺序，用整数索引计算边际及普通 DAG 的流分解。"""

    def __init__(self, graph):
        self.edges = tuple(graph.edges)
        self.paths = tuple(graph.available_paths)
        edge_ids = {edge: index for index, edge in enumerate(self.edges)}
        self.path_edges = tuple(tuple(edge_ids[edge] for edge in path.edges) for path in self.paths)
        edge_paths = [[] for _ in self.edges]
        outgoing = {}
        for edge in self.edges:
            outgoing.setdefault(edge.source, []).append(edge)
        for path_id, indices in enumerate(self.path_edges):
            for edge_id in indices:
                edge_paths[edge_id].append(path_id)
        self.edge_paths = tuple(tuple(paths) for paths in edge_paths)
        self.edge_masks = tuple(sum(1 << index for index in paths) for paths in self.edge_paths)
        self.path_mask = sum(1 << index for index, edges in enumerate(self.path_edges) if edges)
        self.outgoing = {node: tuple(edges) for node, edges in outgoing.items()}

    def marginals(self, probabilities):
        """按原路径顺序 fsum，避免每次重建边到概率列表的字典。"""
        if len(probabilities) != len(self.paths):
            raise ValueError("sampling distribution does not match candidate paths")
        return tuple(math.fsum(probabilities[index] for index in paths) for paths in self.edge_paths)

    def decompose_sparse(self):
        """严格模式要求单位总流；候选顺序和微小正流处理保持不变。"""
        return self._decompose(approximate=False)

    def decompose_edge_flow(self):
        """返回归一化路径流与残余法边际；不要求抬高下限后的总流仍为一。"""
        return self._decompose(approximate=True)

    def _decompose(self, *, approximate):
        remaining = [edge.current_edge_probability for edge in self.edges]
        initial = tuple(remaining) if approximate else None
        active = self.path_mask
        for edge_id, probability in enumerate(remaining):
            if probability <= 0.0:
                active &= ~self.edge_masks[edge_id]
        mapping = {}
        while active:
            selected, smallest = None, math.inf
            for edge_id, flow in enumerate(remaining):
                candidates = self.edge_masks[edge_id] & active
                if not candidates or not 0 < flow < math.inf or flow > smallest:
                    continue
                path_id = (candidates & -candidates).bit_length() - 1
                if flow < smallest or selected is None or path_id < selected:
                    selected, smallest = path_id, flow
            if selected is None:
                break
            mapping[selected] = mapping.get(selected, 0.0) + smallest
            for edge_id in self.path_edges[selected]:
                remaining[edge_id] -= smallest
                if remaining[edge_id] == 0.0:
                    active &= ~self.edge_masks[edge_id]
        for edge, probability in zip(self.edges, remaining):
            edge.current_edge_probability = probability
        total = math.fsum(mapping.values())
        if not math.isfinite(total) or total <= 0 or (not approximate and abs(total - 1.0) > 1e-7):
            raise ValueError("invalid decomposed path total" if approximate else
                             "OSMD edge flow does not decompose to unit path probability")
        probabilities = {path: probability / total for path, probability in mapping.items()}
        if approximate:
            marginals = tuple((before - after) / total for before, after in zip(initial, remaining))
            return probabilities, marginals
        return probabilities


def get_flow_index(graph):
    """首次使用时建立索引；图加载和候选路径重建入口负责失效旧索引。"""
    index = getattr(graph, "_flow_index", None)
    if index is None:
        graph._flow_index = index = FlowIndex(graph)
    return index
