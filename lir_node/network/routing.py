"""将统一配置中的单播、组播或多路径路由写入内核。

调用关系：
    network.operations 或 native.setup → load_routes → init_routing_table → insert_routing_table_entries。
"""
from common.types import PathValidationTransmissionType
from config import runtime as elm
from network.kernel import configurator as kcm
from common import types as tm
from typing import List
from config.node import load_node_config


class Route:
    """可编码为内核路由记录的源、目的和逐跳路径描述。"""
    def __init__(self, source: int, destination: int, path_length: int, link_identifiers: List, node_ids: List):
        """保存路由源、目的、路径长度及逐跳链路和节点标识。"""
        self.source = source
        self.destination = destination
        self.path_length = path_length
        self.link_identifiers = link_identifiers
        self.node_ids = node_ids

    def __str__(self):
        """返回路由两端及逐跳编码信息的可读描述。"""
        return (f"source: {self.source} "
                f"destination: {self.destination} "
                f"path_length: {self.path_length} "
                f"link_identifiers: {self.link_identifiers} "
                f"node_ids: {self.node_ids}")


def load_routes(transmission_type: int):
    """按传输类型读取配置路由，并保存到全局内核配置器。"""
    config = load_node_config()
    kinds = {
        PathValidationTransmissionType.UNICAST_TRANSMISSION_TYPE: "unicast",
        PathValidationTransmissionType.MULTICAST_TRANSMISSION_TYPE: "multicast",
        PathValidationTransmissionType.MULTIPATH_TRANSMISSION_TYPE: "multipath",
    }
    if transmission_type == PathValidationTransmissionType.MAB_TRANSMISSION_TYPE:
        kcm.kernel_config_loader.lir_routes = []
        return
    if transmission_type not in kinds:
        raise ValueError(f"unsupported transmission type {transmission_type}")
    kcm.kernel_config_loader.lir_routes = [
        Route(row["source"], row["destination"], len(row["link_ids"]), row["link_ids"], row["node_ids"])
        for row in config["routing"][kinds[transmission_type]]
    ]


def init_routing_table():
    """按当前路由配置初始化内核路由表。"""
    if elm.env_loader.routing_table_type == tm.RoutingTableType.HASH_BASED_ROUTING_TABLE_TYPE:  # 代表是 hash based routing table type
        number_of_buckets = 2000
        send_data = f"{tm.RoutingTableType.HASH_BASED_ROUTING_TABLE_TYPE},{number_of_buckets}"
        kcm.kernel_config_loader.netlink_client.send_netlink_data_and_retrieve_string(send_data,
                                                                                      tm.NetlinkMessageType.CMD_INIT_ROUTING_TABLE)
        print("init hash based routing table", flush=True)
    else:
        print("do not need to initialize routing table")


def insert_routing_table_entries():
    """逐条编码并写入已经加载的路由记录。"""
    for lir_route in kcm.kernel_config_loader.lir_routes:
        send_data = f"{lir_route.source},{lir_route.destination},{lir_route.path_length}"
        for index in range(lir_route.path_length):
            send_data += f",{lir_route.link_identifiers[index]},{lir_route.node_ids[index]}"
        kcm.kernel_config_loader.netlink_client.send_netlink_data_and_retrieve_string(send_data,
                                                                                      tm.NetlinkMessageType.CMD_INSERT_ROUTING_TABLE_ENTRY)


def print_lir_routes():
    """打印当前配置器中的路由列表，供配置核对使用。"""
    print("----------------- ALL ROUTES -----------------")
    for lir_route in kcm.kernel_config_loader.lir_routes:
        print(lir_route, flush=True)
    print("----------------- ALL ROUTES -----------------")
