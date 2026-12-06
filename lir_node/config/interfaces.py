"""描述配置中的接口及学习拓扑接口映射。

调用关系：
    节点启动与 SimGraph 调用加载函数；实时 ifindex 查询位于 network.interfaces。
"""
from typing import List, Dict
from config.node import load_node_config


class Interface:
    """配置接口描述；ifindex 由网络层在实际接口出现后补齐。"""
    def __init__(self, interface_name: str, link_identifier: int, source_node_id: int, target_node_id: int,
                 peer_ip_address: str):
        """保存接口名称、链路标识、两端节点编号和对端地址，稍后由网络层补齐 ifindex。"""
        self.interface_name = interface_name
        self.link_identifier = link_identifier
        self.ifindex = None
        self.source_node_id = source_node_id
        self.target_node_id = target_node_id
        self.peer_ip_address = peer_ip_address

    def __str__(self):
        """返回接口名称、标识和两端节点信息的可读描述。"""
        return (f"interface_name: {self.interface_name} "
                f"link_identifier: {self.link_identifier} "
                f"ifindex: {self.ifindex} "
                f"source_node_id: {self.source_node_id} "
                f"target_node_id: {self.target_node_id} "
                f"peer_ip_address: {self.peer_ip_address} ")


def load_all_interfaces(config=None) -> (List[Interface], Dict[str, Interface]):
    """返回学习拓扑的接口列表及按“源节点->目的节点”索引的映射。"""
    if config is None:
        config = load_node_config()
    interfaces = _from_config(config["learning"]["interfaces"])
    return interfaces, {f"{i.source_node_id}->{i.target_node_id}": i for i in interfaces}


def load_lir_interfaces() -> List[Interface]:
    """将当前节点运行配置中的接口记录转换为接口对象列表。"""
    from config import runtime as elm
    return _from_config(elm.env_loader.node_config["interfaces"])


def _from_config(rows):
    """逐条转换接口配置记录，保持输入顺序。"""
    return [Interface(row["name"], row["link_id"], row["source_node_id"],
                      row["target_node_id"], row["peer_ipv4"]) for row in rows]
