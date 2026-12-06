"""定义学习模型内部使用的类型和策略常量。

调用关系：
    模型解析、OSMD 损失计算和实验分派读取这些常量；内核协议编号位于 common.types。
"""


class SimNetworkNodeType:
    """学习图节点类型常量及其表示转换规则。"""
    PATH_VALIDATION_ROUTER = "PathValidationRouter"
    END_HOST = "EndHost"


class SimDirectedLinkType:
    """模拟有向链路类型常量及其表示转换规则。"""
    DirectedNormalLink = "DirectedNormalLink"
    DirectedPvLink = "DirectedPvLink"
    DirectedAccessLink = "DirectedAccessLink"


class RectifiedLossCalculateType:
    """校正损失计算方式常量及其表示转换规则。"""
    TYPE_DELIVERY_RATIO = 0  # 使用传统模式
    TYPE_SCALING = 1  # 使用放缩方式


class SecPathMabExperimentType:
    """MAB实验类型常量及其表示转换规则。"""
    TYPE_REGRET = 0
    TYPE_THROUGHPUT = 1
