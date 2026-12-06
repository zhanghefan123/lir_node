"""构造其他节点名称到编号和首个 IP 地址的映射。

调用关系：
    traffic.models.client.get_mappings 创建映射；收发入口按名称解析目的节点。
"""
from config.node import load_node_config


class NameToIdIpMappingLoader:
    """远端节点名称到图编号和普通 IP 地址的映射容器。"""
    def __init__(self, container_name, config=None):
        """从给定配置或配置文件建立端点映射，并排除当前容器自身。"""
        if config is None:
            config = load_node_config()
        endpoints = [e for e in config["endpoints"] if e["name"] != container_name]
        self.name_to_id_mapping = {e["name"]: e["graph_node_id"] for e in endpoints}
        self.name_to_first_ipv4_mapping = {e["name"]: e["ipv4"] for e in endpoints}
        self.name_to_first_ipv6_mapping = {e["name"]: e["ipv6"] for e in endpoints}
