"""定义图模型与内核路径编码共用的基础节点类型。

调用关系：
    learning.models 构造节点；network.kernel.mab 使用 SimEndHost 校验路径两端。
"""
from dataclasses import dataclass


@dataclass
class SimNodeBase:
    """终端和路由器共用的节点名称、编号数据类。"""
    node_name: str
    index: int


class SimEndHost(SimNodeBase):
    """学习路径的终端节点类型，也用于内核路径端点校验。"""
    def __init__(self, node_name: str, node_index: int):
        """保存终端节点名称和图节点编号，供路径构造与内核编码复用。"""
        # 初始化父类 SimNodeBase
        super().__init__(node_name, node_index)
