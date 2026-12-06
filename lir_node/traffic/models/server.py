"""定义服务端接收参数的数据对象。

调用关系：
    CLI 或 traffic.requests 填充字段，再传给 traffic.dispatch.start_server；本模块不执行交互或收发。
"""
from dataclasses import dataclass


@dataclass
class ServerDetailedInfo:
    """服务端协议、监听端口、接口和实验标识的数据容器。"""
    transport_protocol: str = "UDP"
    native_transport: bool = True
    native_mtu: int = 576
    timeout_seconds: float = 60.0
    source_node: str = ""
    destinations: list = None
    selected_network_layer: int = -1
    selected_number_of_processes: int = -1
    selected_listen_port: int = -1
    selected_server_type: int = -1
    selected_interface_name: str = ""
    selected_experiment_name: str = ""
    selected_ip_version: int = -1
    # 这两个在用户键入的时候不需要填充
    simulation_index: int = -1
    number_of_destinations: int = -1
