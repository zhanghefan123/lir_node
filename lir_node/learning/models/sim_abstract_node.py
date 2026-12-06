"""用统一节点包装表示终端与路径验证路由器。

调用关系：
    SimGraph 创建包装对象；边、路径与投影算法通过该对象访问底层节点和名称。
"""
from typing import Any
from learning.models import types as tm


class SimAbstractNode:
    """统一包装终端和路径验证路由器的图节点。"""
    def __init__(self, node_type: int, actual_node: Any, id_generator: int = None):
        """保存节点类型、底层节点对象及可选图节点编号。"""
        self.id = id_generator
        self.type = node_type
        self.actual_node = actual_node

    # ---------------------------------------------------------
    # 以下两个魔术方法是为了让这个对象可以无缝作为 networkx 图的节点
    # 等价于 Go 语言中实现 graph.Node 接口的 ID() 方法
    # ---------------------------------------------------------
    def __hash__(self):
        """按节点身份计算哈希，供图和节点映射使用。"""
        return hash(self.id) if self.id is not None else id(self)

    def __eq__(self, other):
        """比较节点包装对象是否表示相同的节点身份。"""
        if isinstance(other, SimAbstractNode):
            return self.id == other.id
        return False

    def get_sim_node_base_from_abstract(self) -> Any:
        """根据节点类型取得底层节点对象，不支持的类型抛出异常。"""
        valid_types = [
            tm.SimNetworkNodeType.END_HOST,
            tm.SimNetworkNodeType.PATH_VALIDATION_ROUTER
        ]

        if self.type in valid_types:
            # 在 Python 的面向对象模型中，子类实例可以直接当做父类使用
            return self.actual_node
        else:
            raise ValueError("cannot get sim node base from abstract: unknown type")
