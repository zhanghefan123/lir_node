"""定义学习拓扑 JSON 所对应的数据类。

调用关系：
    SimGraph.load_graph_params 通过 GraphParams.from_dict 解析节点、链路及源目的参数。
"""
from dataclasses import dataclass, field
from typing import List, Optional
from dataclasses_json import dataclass_json


@dataclass_json
@dataclass
class SourceDestParams:
    """拓扑中源节点和目的节点名称的配置数据类。"""
    source: str
    destination: str


@dataclass_json
@dataclass
class SimNodeParam:
    """单个拓扑节点的类型与编号配置。"""
    index: int
    type: str


@dataclass_json
@dataclass
class SimLinkParam:
    """单条拓扑链路的端点等参数配置。"""
    source_node: SimNodeParam
    target_node: SimNodeParam
    edge_id: str
    fault: dict


@dataclass_json
@dataclass
class GraphParams:
    """可从 JSON 字典解析的完整学习拓扑参数。"""
    source_dest_params: Optional[SourceDestParams] = None
    nodes: List[SimNodeParam] = field(default_factory=list)
    edges: List[SimLinkParam] = field(default_factory=list)
    path_model: str = ""
    candidate_paths: List[List[str]] = field(default_factory=list)
