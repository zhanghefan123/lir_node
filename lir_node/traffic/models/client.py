"""保存客户端发送参数及节点地址映射。

调用关系：
    CLI、同步 HTTP 和学习控制器构造 ClientDetailedInfo；构造时读取映射，不启动传输。
"""
from dataclasses import dataclass
from typing import List, Optional, Dict
from config.node import load_node_config
from config import endpoints as ntimlm, srv6 as ntsdml
from common.names import extract


@dataclass
class ClientDetailedInfo:
    """客户端发送参数及目的节点映射；实例构造时会读取节点配置。"""
    transport_protocol: str = "UDP"
    native_transport: bool = True
    native_mtu: int = 576
    timeout_seconds: float = 60.0
    experiment_name: str = ""
    # 基本目的端口和网络层参数。
    selected_network_layer: int = -1
    destination_port: int = -1

    # 发送模式参数。
    transmission_pattern: int = -1

    # 并发数和载荷大小参数。
    processes: int = -1
    buffer_size: int = -1
    message_size: int = -1
    batch_size: int = -1

    # 目的节点及发送内容。
    destinations: Optional[List[str]] = None
    content: str = ""

    # 发送间隔与持续时长，单位均为秒。
    interval: float = -1
    duration_seconds: float = -1

    # 从节点名称到地址、接口和图编号的映射。
    name_to_srv6_dest_ip_mapping: Dict[str, str] = None
    name_to_srv6_dest_ifname_mapping: Dict[str, str] = None
    name_to_first_ipv4_mapping: Dict[str, str] = None
    name_to_first_ipv6_mapping: Dict[str, str] = None
    name_to_id_mapping: Dict[str, int] = None

    # 进行排序的名称
    sorted_name_list: List[str] = None

    def __init__(self):
        """读取并建立目的节点映射；其余发送参数由调用入口继续填充。"""
        self.get_mappings()

    def get_mappings(self):
        """加载普通 IP、节点编号和 SRv6 映射，并缓存按节点序号排列的名称列表。

        内部协作：
            `config.node.load_node_config`
            `config.endpoints.NameToIdIpMappingLoader`
            `traffic.models.client.ClientDetailedInfo.get_sorted_name_list`
        """
        from config import runtime as elm
        container_name = elm.env_loader.container_name
        config = load_node_config()
        first_interface_mapping_loader = ntimlm.NameToIdIpMappingLoader(container_name, config)
        self.name_to_first_ipv4_mapping = first_interface_mapping_loader.name_to_first_ipv4_mapping
        self.name_to_first_ipv6_mapping = first_interface_mapping_loader.name_to_first_ipv6_mapping
        self.name_to_id_mapping = first_interface_mapping_loader.name_to_id_mapping
        self.sorted_name_list = self.get_sorted_name_list()
        # ---------------------------------------------------------------------------------------------------
        # 加载 SRv6 服务地址及出口接口映射。
        # ---------------------------------------------------------------------------------------------------
        srv6_dest_mapping_loader = ntsdml.NameToSrv6DestMappingLoader(config)
        self.name_to_srv6_dest_ip_mapping = srv6_dest_mapping_loader.container_name_to_ipv6_mapping
        self.name_to_srv6_dest_ifname_mapping = srv6_dest_mapping_loader.container_name_to_dest_ifname_mapping
        # ---------------------------------------------------------------------------------------------------

    def get_sorted_name_list(self):
        """按节点名称中的数字排序并返回名称列表，供交互选择使用。"""
        # 获取经排序后的名字列表
        name_list = list(self.name_to_id_mapping.keys())
        name_list.sort(key=lambda x: extract(x))
        return name_list


if __name__ == "__main__":
    client_detailed_info = ClientDetailedInfo()
    print(client_detailed_info.batch_size)
