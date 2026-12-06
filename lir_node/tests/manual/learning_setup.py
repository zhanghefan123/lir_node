"""手动检查学习选路与内核批次配置的诊断入口。

调用关系：
    调用 start_test 会修改真实内核状态；不参与 unittest 自动发现，静态检查不执行此函数。
"""
from learning import context as sem
from config import runtime as elm
from common import types as dtm
from learning.algorithms import sampling as cm, osmd as osm

if __name__ != "__main__":
    from network.kernel import configurator as kcm


def start_test(sm: sem.Simulator):
    """初始化概率并抽取一条路径，根据配置策略向真实内核下发相应批次参数。

    内部协作：
        `learning.algorithms.osmd.init_all_edges_probabilities`
        `learning.algorithms.osmd.set_current_edges_probability`
        `learning.algorithms.osmd.decompose_to_get_path_probabilities`
    """
    # 1. 让所有的路径的概率相同 (并计算出每条边的概率)
    osm.init_all_edges_probabilities(sm)

    # 2 设置每条边的当前的概率
    osm.set_current_edges_probability(sm)

    # 3 根据边的概率进行流分解
    path_mapping = osm.decompose_to_get_path_probabilities(sm)

    # 4 决策当前路径 (原代码此处注释为 2.2，应为确定本轮路径)
    current_epoch_selected_path = osm.determine_current_epoch_selected_path(sm, path_mapping)

    # 5. 输出当前所选择的路径
    if elm.env_loader.sec_path_mab_type == dtm.SecPathMabType.SEC_PATH_MAB_STRATEGY_FIXED_BATCH:
        batch_size = (len(current_epoch_selected_path.pv_routers) + 1) * sm.simulator_params.number_of_pkts_per_link_or_batch_size
        counts = cm.calc_uniform_sample_counts(batch_size, len(current_epoch_selected_path.pv_routers) + 1)
        kcm.kernel_config_loader.set_sec_path_mab_route_for_fixed_batch(
            current_epoch_selected_path,
            batch_size,
            counts)
    else:
        max_sampling_packets = sm.simulator_params.max_sampling_packets
        kcm.kernel_config_loader.set_sec_path_mab_route_for_dynamic_batch(
            current_epoch_selected_path,
            max_sampling_packets
        )
