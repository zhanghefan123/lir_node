"""将拓扑参数中的节点类型和名称转换为模型表示。

调用关系：
    SimGraph 加载节点和边时调用；参数结构来自 sim_params。
"""
from learning.models import types as tm, sim_params as spm


def resolve_sim_node_type(typeString: str):
    """将配置中的节点类型字符串转换为学习模型的节点类型常量。"""
    if typeString == "EndHost":
        return tm.SimNetworkNodeType.END_HOST
    elif typeString == "PathValidationRouter":
        return tm.SimNetworkNodeType.PATH_VALIDATION_ROUTER
    else:
        return None


def resolve_sim_node_name(nodeParam: spm.SimNodeParam) -> str:
    """根据节点参数的类型与编号生成模型使用的标准名称。"""
    nodeType = resolve_sim_node_type(nodeParam.type)
    if nodeType is None:
        nodeName = "virtual"
    else:
        nodeName = f"{nodeType}-{nodeParam.index}"
    return nodeName
