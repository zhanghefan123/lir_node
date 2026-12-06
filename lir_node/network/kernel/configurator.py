"""维护节点唯一的内核配置实例和基础路径协议控制。

调用关系：
    bootstrap 调用 load_kernel_configuration；路由与故障操作复用 kernel_config_loader；MAB 指令继承自 MabCommands。
"""
from network.kernel.mab import MabCommands
from network import interfaces as network_interfaces
import os
from config.runtime import env_loader
from network.kernel import netlink as ncm
from config import interfaces as ilm
from common import types as tm
from typing import List, Optional, Tuple
from config import runtime as elm


class KernelConfigurator(MabCommands):
    """节点内核配置入口，组合基础命令和 MAB 命令并共享 Netlink 客户端。"""
    def __init__(self):
        """创建 Netlink 客户端并初始化接口、路由容器，不立即执行完整内核配置。"""
        self.netlink_client = ncm.NetlinkClient()
        self.lir_interfaces = []
        self.lir_routes = []

    def set_node_id(self):
        """将配置中的图节点编号写入内核。"""
        self.netlink_client.send_netlink_data_and_retrieve_string(f"{elm.env_loader.graph_node_id}",
                                                                  tm.NetlinkMessageType.CMD_SET_NODE_ID)

    def init_forwarding_table(self):
        """按本地接口数量初始化内核转发表。"""
        number_of_interfaces = len(self.lir_interfaces)
        send_data = f"{number_of_interfaces}"
        self.netlink_client.send_netlink_data_and_retrieve_string(send_data,
                                                                  tm.NetlinkMessageType.CMD_INIT_INTERFACE_TABLE)

    def init_selir(self):
        """根据节点配置初始化 SELiR 协议版本及参数。"""
        send_data = f"{elm.env_loader.selir_type}"
        self.netlink_client.send_netlink_data_and_retrieve_string(send_data, tm.NetlinkMessageType.CMD_INIT_SELIR)

    def init_epic(self):
        """根据节点配置初始化 EPIC 协议版本及参数。"""
        send_data = f"{elm.env_loader.epic_type}"
        self.netlink_client.send_netlink_data_and_retrieve_string(send_data, tm.NetlinkMessageType.CMD_INIT_EPIC)

    def init_bloom_filter(self):
        """使用配置中的位数、哈希种子和哈希次数初始化 Bloom filter。"""
        send_data = f"{elm.env_loader.bf_effective_bits},{elm.env_loader.hash_seed},{elm.env_loader.number_of_hash_functions}"
        self.netlink_client.send_netlink_data_and_retrieve_string(send_data,
                                                                  tm.NetlinkMessageType.CMD_INIT_BLOOM_FILTER)

    def modify_bloom_filter(self, bf_effective_bits: int):
        """下发新的 Bloom filter 有效位数。"""
        send_data = f"{bf_effective_bits}"
        self.netlink_client.send_netlink_data_and_retrieve_string(send_data,
                                                                  tm.NetlinkMessageType.CMD_MODIFY_BLOOM_FILTER)

    def reset_processing_time_statistics(self) -> str:
        """通知内核清空包处理时间统计并返回回复。"""
        return self.netlink_client.send_netlink_data_and_retrieve_string(
            "", tm.NetlinkMessageType.CMD_RESET_PROCESSING_TIME_STATISTICS)

    def retrieve_processing_time_statistics(self) -> str:
        """读取内核包处理时间统计回复。"""
        return self.netlink_client.send_netlink_data_and_retrieve_string(
            "", tm.NetlinkMessageType.CMD_RETRIEVE_PROCESSING_TIME_STATISTICS)

    def insert_interface_table_entries(self):
        """将已解析 ifindex 的接口记录逐条写入内核接口表。"""
        for index, lir_interface in enumerate(self.lir_interfaces):
            send_data = f"{index},{lir_interface.link_identifier},{lir_interface.ifindex},{lir_interface.source_node_id},{lir_interface.target_node_id},{lir_interface.peer_ip_address}"
            self.netlink_client.send_netlink_data_and_retrieve_string(send_data,
                                                                      tm.NetlinkMessageType.CMD_INSERT_INTERFACE_TABLE_ENTRY)

    def set_lir_single_time_encoding_count(self):
        """设置 LiR 单次编码使用的链路数量参数。"""
        self.netlink_client.send_netlink_data_and_retrieve_string(f"{elm.env_loader.lir_single_time_encoding_count}",
                                                                  tm.NetlinkMessageType.CMD_SET_LIR_SINGLE_TIME_ENCODING_COUNT)

    def clear_segments_by_destination(self, destination: int):
        """清理指定目的节点的多路径分段状态。"""
        final_string = f"{destination}"
        self.netlink_client.send_netlink_data_and_retrieve_string(final_string,
                                                                  tm.NetlinkMessageType.CMD_CLEAR_SEGMENT_LIST)

    def clear_output_link_identifiers(self):
        """清空内核保存的多路径输出链路标识。"""
        self.netlink_client.send_netlink_data_and_retrieve_string("",
                                                                  tm.NetlinkMessageType.CMD_CLEAR_MULTIPATH_STATE)


    def insert_session_table_entries(self, number_of_inserted_entries):
        """按给定数量插入会话表实验条目。"""
        final_string = f"{number_of_inserted_entries}"
        return self.netlink_client.send_netlink_data_and_retrieve_string(final_string,
                                                                         tm.NetlinkMessageType.CMD_INSERT_SESSION_TABLE_ENTRIES)

    def clear_session_table_entries(self):
        """清空内核会话表。"""
        return self.netlink_client.send_netlink_data_and_retrieve_string(
            "", tm.NetlinkMessageType.CMD_CLEAR_SESSION_TABLE_ENTRIES)

    def print_lir_interfaces(self):
        """打印当前加载的本地接口配置，便于核对节点启动状态。"""
        print("----------------- ALL INTERFACES -----------------")
        for lir_interface in self.lir_interfaces:
            print(lir_interface, flush=True)
        print("----------------- ALL INTERFACES -----------------")

    def start(self):
        """按节点模式加载接口与协议参数，初始化内核配置并设置初始边故障。

        内部协作：
            `config.interfaces.load_lir_interfaces`
            `network.interfaces.load_lir_interface_ifindexes`
            `network.kernel.configurator.KernelConfigurator.print_lir_interfaces`
        """
        if elm.env_loader.lir_dynamic:
            from network.lir_dynamic import bootstrap
            bootstrap(self)
            return
        self.lir_interfaces = ilm.load_lir_interfaces()  # 这一步一定需要在之前完成
        self.lir_interfaces = network_interfaces.load_lir_interface_ifindexes(self.lir_interfaces)
        self.print_lir_interfaces()
        self.set_node_id()
        self.set_sec_path_mab_type()
        self.set_topology_information()
        self.set_experiment_type()
        self.init_forwarding_table()
        if elm.env_loader.enable_path_validation == "true":
            self.init_selir()
            self.init_epic()
        self.init_bloom_filter()
        self.insert_interface_table_entries()
        self.set_initial_edge_faults()
        self.set_lir_single_time_encoding_count()

    def edge_link_id(self, edge_id):
        """将当前节点的边标识解析为内核使用的链路标识。"""
        rows = [row for row in elm.env_loader.node_config["interfaces"] if row.get("edge_id") == edge_id]
        if len(rows) != 1:
            raise ValueError(f"unknown or ambiguous outgoing edge {edge_id}")
        return rows[0]['link_id']

    def get_edge_fault(self, edge_id):
        """读取指定本地出边的实际丢包和篡改配置。"""
        from pyroute2.netlink.exceptions import NetlinkError
        link_id = self.edge_link_id(edge_id)
        try:
            response = self.netlink_client.send_netlink_data_and_retrieve_string(
                f"get,{link_id}", tm.NetlinkMessageType.CMD_SET_MAB_EDGE_FAULT)
        except NetlinkError as exc:
            raise ValueError("无法回读链路策略，请确认已更新内核模块且拓扑接口已就绪") from exc
        if not isinstance(response, str):
            raise ValueError("missing kernel edge fault response")
        parts = response.split(',')
        if len(parts) != 2:
            raise ValueError("edge fault query requires an updated kernel module")
        drop, corrupt = map(int, parts)
        if not all(0 <= value <= 1000000 for value in (drop, corrupt)):
            raise ValueError("invalid kernel edge fault response")
        return {"drop_ppm": drop, "corrupt_ppm": corrupt}

    def set_edge_fault(self, edge_id, drop_ppm, corrupt_ppm):
        """按 ppm 单位设置指定本地出边的丢包率与篡改率。"""
        if any(type(p) is not int or not 0 <= p <= 1000000 for p in (drop_ppm, corrupt_ppm)):
            raise ValueError("edge probabilities must be integer ppm in 0..1000000")
        return self.netlink_client.send_netlink_data_and_retrieve_string(
            f"{self.edge_link_id(edge_id)},{drop_ppm},{corrupt_ppm}", tm.NetlinkMessageType.CMD_SET_MAB_EDGE_FAULT)

    def set_initial_edge_faults(self):
        """将配置中各本地接口的初始故障参数写入内核。"""
        for row in elm.env_loader.node_config["interfaces"]:
            fault = row.get("edge_fault")
            if fault is not None:
                if not row.get("edge_id"):
                    raise ValueError("edge_fault requires edge_id")
                self.set_edge_fault(row["edge_id"], fault["drop_ppm"], fault["corrupt_ppm"])


kernel_config_loader: Optional[KernelConfigurator] = None


def load_kernel_configuration():
    """创建并保存全局内核配置实例，然后执行完整节点初始化。"""
    global kernel_config_loader
    kernel_config_loader = KernelConfigurator()
    kernel_config_loader.start()
