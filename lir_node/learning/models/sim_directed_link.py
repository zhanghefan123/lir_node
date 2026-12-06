"""保存有向边的拓扑关系、故障真值及链路学习历史。

调用关系：
    SimGraph.load_edges 创建 SimEdge；故障控制更新真值，策略根据 ACK 反馈更新概率和损失。
"""
from typing import List, Any, Optional

from learning.models import types as tm


class SimDirectedLinkBase:
    """保存有向链路类型和两端节点的基础描述。"""
    def __init__(self, link_type: str, source: Any, target: Any):
        """保存有向链路类型和源、目的节点引用。"""
        self.type = link_type
        self.source = source
        self.target = target


class SimEdge(SimDirectedLinkBase):
    """保存真实边故障参数、探索概率、权重和反馈损失的学习动作。"""
    def __init__(self, edge_id, source, target, fault):
        """创建真实有向边，加载初始故障参数并初始化权重、损失和发送概率历史。"""
        super().__init__(tm.SimDirectedLinkType.DirectedPvLink, source, target)
        self.description = edge_id
        self.drop_ppm = fault["drop_ppm"]
        self.corrupt_ratio_start = self.corrupt_ratio_end = fault["corrupt_ppm"]
        self.corrupt_special_packet_ratio_start = self.corrupt_special_packet_ratio_end = 0

        # 各种随时间/迭代变化的列表属性
        self.log_weight = None  # 保存指数下溢前的最新对数镜像权重。
        self.log_probability = None  # 持续保存投影后的对数概率，作为下一轮更新输入。
        self.sampling_probability = None  # 最近选路分布的真实边际概率，用于发送快照。
        self.weights: List[float] = []  # 随时间 t 变化
        self.illegal_ratios: List[Optional[float]] = []  # 每轮非法率；None 表示本轮不可观测
        self.explore_probabilities: List[float] = []  # 历史命名：模型选择概率，不含额外探索混合。
        self.rectified_losses: List[float] = []  # 损失
        self.current_edge_probability: float = 0.0  # 为了 decomposition 而设置的一个临时变量

        # 发送时的概率快照由 BatchLedger 按批次保存，不在边上无限积累。
