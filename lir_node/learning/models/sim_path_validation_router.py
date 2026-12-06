"""定义学习图中的路径验证路由器节点。

调用关系：
    SimGraph 创建此类，再包装为 SimAbstractNode；路径编码使用其节点编号。
"""
from typing import List
from common import nodes as snbm


class SimPathValidationRouter(snbm.SimNodeBase):
    """具有名称与图编号的路径验证路由器节点。"""
    def __init__(self, node_name: str, node_index: int):
        """保存路径验证路由器名称和图节点编号。"""
        # 初始化父类 SimNodeBase
        super().__init__(node_name, node_index)

        self.weights: List[float] = []
        self.explore_probabilities: List[float] = []
