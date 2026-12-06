"""初始化并选择动态批次学习分支。

调用关系：
    experiment.start_real → start_dynamic_batch → RTT 估计参数初始化 → regret 或 throughput 循环。
"""
from config import runtime as elm
from learning.models.types import SecPathMabExperimentType
from learning import context as sem
from learning.strategies import dynamic_batch_normal as dbm, dynamic_batch_throughput as dbtm
from learning.algorithms import osmd as osm
from learning.traffic import NativeMabTraffic
import time

if __name__ != "__main__":
    from network.kernel import configurator as kcm


def init_dynamic_batch(sm: sem.Simulator):
    """向内核下发估计 RTT 所需的最少 ACK 数。"""
    kcm.kernel_config_loader.set_min_ack_for_rtt_estimation(sm.simulator_params.min_ack_for_rtt_estimation)


def prepare_dynamic_model(sm):
    """只预备模型与映射路线，在线实验的首批由公共内核执行器抽签。"""
    init_dynamic_batch(sm)
    osm.init_all_edges_probabilities(sm)
    started = time.monotonic()
    osm.set_current_edges_probability(sm)
    mapping = osm.decompose_to_get_path_probabilities(sm)
    path = osm.determine_current_epoch_selected_path(sm, mapping, notify=False)
    elapsed = time.monotonic() - started
    kcm.kernel_config_loader.set_sec_path_mab_route_for_dynamic_batch(path, sm.simulator_params.max_sampling_packets)
    sm.latest_selected_path = path
    sm.prepared_dynamic_batch = (path, elapsed)


def prepare_dynamic_batch(sm):
    """共同起点前准备初始模型、首轮路径和连续发送资源，不放行任何业务载荷。"""
    if sm.traffic is not None:
        raise ValueError("dynamic sender is already prepared")
    prepare_dynamic_model(sm)
    from traffic.dispatch import protocol
    if (elm.env_loader.experiment_type == SecPathMabExperimentType.TYPE_REGRET
            and protocol(sm.client_detailed_info.transport_protocol) == "UDP"):
        from learning.dynamic_traffic import DynamicBatchTraffic
        sm.traffic = DynamicBatchTraffic(sm)
    else:
        sm.traffic = NativeMabTraffic(sm)
    sm.traffic.prepare()
    sm.dynamic_sender_prepared = True


def begin_prepared_batch(sm):
    """在测量起点登记已准备首轮，不重新初始化概率或重复安装内核 epoch。"""
    prepared = getattr(sm, "prepared_dynamic_batch", None)
    if prepared is None:
        return False
    path, elapsed = prepared
    if sm.results is not None:
        sm.results.begin_batch(1, path, time.time(), elapsed, selection_at_seconds=0.0)
    sm.sim_graph.selected_paths.append(path)
    sm.sim_graph.determine_path_time_elapsed_list.append(elapsed)
    sm.sim_graph.retrieved_timestamp_list.append(time.time())
    sm.retrieved_acks = False
    del sm.prepared_dynamic_batch
    return True


def start_dynamic_batch(sm: sem.Simulator):
    """初始化动态批次内核参数，并按实验类型选择具体运行循环。"""
    if not getattr(sm, "dynamic_sender_prepared", False):
        init_dynamic_batch(sm)
    if SecPathMabExperimentType.TYPE_REGRET == elm.env_loader.experiment_type:
        dbm.start_dynamic_batch(sm)
    elif SecPathMabExperimentType.TYPE_THROUGHPUT == elm.env_loader.experiment_type:
        dbtm.start_dynamic_batch_throughput(sm)
    else:
        raise ValueError(f"unsupported experiment type: {elm.env_loader.experiment_type}")
