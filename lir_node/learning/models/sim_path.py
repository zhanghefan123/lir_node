"""描述一条真实候选路径及其路径级学习历史。

调用关系：
    direct_paths 创建路径；策略保存选路历史；内核编码使用接口和节点，反馈处理校验真实边数。
"""
from typing import List, Dict
from learning.models.sim_abstract_node import SimAbstractNode
from learning.models.sim_directed_link import SimEdge
from learning.models.sim_path_validation_router import SimPathValidationRouter
from config import interfaces as ilm


class SimPath:
    """带真实跳序列、内核编码信息和路径级学习状态的候选路径。"""
    def __init__(self):
        """初始化路径标识、节点边列表、接口编码信息及路径级权重和概率历史。"""
        self.path_id: int = 0  # 路径的唯一 id
        self.node_list: List[SimAbstractNode] = []  # 可以是两种不同的 router (SimAbstractNode)
        self.pv_routers: List[SimPathValidationRouter] = []  # 这条路径上所有的 pv router
        self.edges: List[SimEdge] = []  # 这条路径上所有的 directed pv link
        self.edge_mapping: Dict[
            str, SimEdge] = {}  # 从 description 到 directed pv link 的 mapping
        self.weights: List[float] = []  # 这条路径的历史权重
        self.log_weight = None  # 路径级镜像更新结果，不从展示权重反算。
        self.log_probability = None  # 持续保存归一化后的对数概率。
        self.sampling_probability = None  # 最近选路时实际使用的路径概率。
        self.explore_probabilities: List[float] = []  # 历史命名：路径选择概率，不设额外探索下限。
        self.illegal_ratios: List[float] = []  # 路径端到端非法率
        self.rectified_losses: List[float] = []  # 路径级校正损失
        self.score: float = 0.0  # 基于故障真值的路径分数，用于排名后悔值参照。
        self.regret_value: int = 0  # 当前故障版本下的路径排名；不是累计后悔值。
        self.description: str = ""  # 对这条路径的唯一描述
        self.interfaces: List[ilm.Interface] = []

    def __str__(self):
        """返回路径的唯一文字描述。"""
        return self.description

    def validate_feedback(self, expected, received, sample_nodes=None):
        """要求 ACK 数组及可选采样节点数匹配真实路径边数，拒绝用补齐长度解释反馈。"""
        hops = len(self.edges)
        if len(expected) != hops or len(received) != hops or (sample_nodes is not None and sample_nodes != hops):
            raise ValueError("MAB feedback dimensions do not match the selected real path")

    def calculate_score(self):
        """按逐边丢包及剩余包篡改的真值损失求和，更新供 regret 排名使用的路径分数。"""
        # 保留逐边损失求和口径；先丢包，再对剩余包判定篡改。
        self.score = sum(edge.drop_ppm + (1 - edge.drop_ppm / 1000000) *
                         (edge.corrupt_ratio_start + edge.corrupt_ratio_end) / 2
                         for edge in self.edges)
