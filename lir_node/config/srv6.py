"""构造 SRv6 目的节点的服务地址和出口接口映射。

调用关系：
    traffic.models.client.get_mappings 加载映射，供 SRv6 客户端使用。
"""
from config.node import load_node_config


class NameToSrv6DestMappingLoader:
    """SRv6 目的节点到服务地址及接口的映射容器。"""
    def __init__(self, config=None):
        """从给定配置或配置文件读取 SRv6 目的地址与接口信息。"""
        if config is None:
            config = load_node_config()
        destinations = config["srv6"]["destinations"]
        self.container_name_to_ipv6_mapping = {name: item["ipv6"] for name, item in destinations.items()}
        self.container_name_to_dest_ifname_mapping = {name: item["interface"] for name, item in destinations.items()}
