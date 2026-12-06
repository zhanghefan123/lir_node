"""承接 HTTP 层的基础内核与路由操作用例。

调用关系：
    api.http.network → 本模块 → KernelConfigurator、routing 或 multipath；本模块不处理 HTTP 响应。
"""
from common.types import MultipathRoutingType
from config import runtime as elm
from network.kernel import configurator as kcm
from network import routing as rlm, multipath as mlm
from config.node import load_node_config


def modify_bloom_filter_parameters_core(data):
    """从请求取有效位数，创建配置器并修改内核 Bloom filter。"""
    bf_effective_bits = data["bf_effective_bits"]
    lir_config_loader = kcm.KernelConfigurator()
    lir_config_loader.modify_bloom_filter(bf_effective_bits)


def insert_session_table_entries_core(data):
    """从请求取条目数量并委托全局配置器插入会话表。"""
    number_of_entries = data["number_of_entries"]
    kcm.kernel_config_loader.insert_session_table_entries(number_of_entries)


def load_routes_core(data):
    """按请求的传输类型加载路由、初始化内核路由表、插入条目并打印配置。"""
    rlm.load_routes(data["transmission_type"])
    rlm.init_routing_table()
    rlm.insert_routing_table_entries()
    rlm.print_lir_routes()


def load_multipath_table_core(data):
    """使用同一配置快照初始化多路径表，再按路由类型和源/中间节点角色插入记录。"""
    multipath_routing_type = data["multipath_routing_type"]
    # 一个请求使用同一份已校验快照，避免重生成时混用两代配置。
    config = load_node_config()
    mlm.init_array_based_multipath_table(config)
    if multipath_routing_type == MultipathRoutingType.MULTIPATH_SELIR_ROUTING:
        if elm.env_loader.node_id == 1:
            mlm.insert_source_multipath_output_link_identifiers(config)
        else:
            mlm.insert_relationship_between_target_node_id_and_paths(config)
            mlm.insert_intermediate_multipath_output_link_identifiers(config)
    elif multipath_routing_type == MultipathRoutingType.ATLAS_MULTIPATH_ROUTING:
        if elm.env_loader.node_id == 1:
            # 进行源的 multipath segments / output link identifiers 的插入
            mlm.insert_source_multipath_segments(config)
        else:
            # 进行中间节点的 multipath_segments / output_link_identifiers 的插入
            mlm.insert_intermediate_multipath_segments(config)


def clean_multipath_state_core():
    """清理当前实现约定目的节点的分段表及全部输出链路标识。"""
    kcm.kernel_config_loader.clear_segments_by_destination(destination=26)
    kcm.kernel_config_loader.clear_output_link_identifiers()
