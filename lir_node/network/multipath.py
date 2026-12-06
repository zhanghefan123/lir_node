"""将多路径配置记录转换为对应内核表命令。

调用关系：
    network.operations 或 native.setup 选择源节点/中间节点及路由类型后调用本模块。
"""
from common import types as tm
from config import runtime as elm
from config.node import load_node_config, multipath_records
from network.kernel import configurator as kcm


def _records(key, config):
    """从给定或当前配置读取指定种类的多路径记录。"""
    return multipath_records(key, config)


def _insert(key, command, config):
    """将指定配置项的每条记录使用给定 Netlink 命令写入内核。"""
    for record in _records(key, config):
        kcm.kernel_config_loader.netlink_client.send_netlink_data_and_retrieve_string(record, command)


def init_array_based_multipath_table(config=None):
    """按配置中的路径数量初始化数组形式的多路径表。"""
    if config is None:
        config = load_node_config()
    counts = _records("path_count", config)
    number_of_paths = int(counts[0]) if counts else 0
    number_of_relationships = len(_records("relationships", config))
    if elm.env_loader.routing_table_type == tm.RoutingTableType.ARRAY_BASED_MULTIPATH_TABLE_TYPE:
        kcm.kernel_config_loader.netlink_client.send_netlink_data_and_retrieve_string(
            f"100,{number_of_relationships},{number_of_paths}",
            tm.NetlinkMessageType.CMD_INIT_MULTIPATH_TABLE)


def insert_source_multipath_output_link_identifiers(config=None):
    """写入源节点使用的多路径输出链路标识。"""
    _insert("output_links", tm.NetlinkMessageType.CMD_INSERT_OUTPUT_LINK_IDENTIFIERS, config)


def insert_relationship_between_target_node_id_and_paths(config=None):
    """写入目的节点编号与候选路径之间的对应关系。"""
    _insert("relationships", tm.NetlinkMessageType.CMD_INSERT_RELATIONSHIP_BETWEEN_NEXT_NODE_ID_AND_PATHS, config)


def insert_intermediate_multipath_output_link_identifiers(config=None):
    """写入中间节点使用的多路径输出链路标识。"""
    _insert("output_links", tm.NetlinkMessageType.CMD_INSERT_OUTPUT_LINK_IDENTIFIERS, config)


def insert_intermediate_multipath_segments(config=None):
    """写入中间节点使用的多路径分段记录。"""
    _insert("intermediate_segments", tm.NetlinkMessageType.CMD_INTERMEDIATE_INSERT_SEGMENT, config)


def insert_source_multipath_segments(config=None):
    """写入源节点使用的多路径分段记录。"""
    _insert("source_segments", tm.NetlinkMessageType.CMD_SOURCE_INSERT_SEGMENT, config)
