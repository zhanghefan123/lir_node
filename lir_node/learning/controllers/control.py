"""实现自动学习实验的初始化、启动及时间同步用例。

调用关系：
    api.http.learning → 本模块 → lifecycle；在线故障交给 faults.timeline，页面故障状态由 manual 同步。
"""
from config.validation import validate_name as traffic_runtime_validate_name
from config.validation import validate_limits as traffic_runtime_validate_limits
from config.validation import validate_mtu as traffic_runtime_validate_mtu

import math
import time
from traffic.models.client import ClientDetailedInfo
from traffic import dispatch
from config import runtime as elm
from common import types as tmm
from learning import context as sm
from learning.controllers import lifecycle as ssm
from learning.models import types as tm


def init_osmd_core(data, prepared=False):
    """校验实验与传输参数，申请学习所有权并创建图模型，失败时释放所有权。

    内部协作：
        `config.capabilities.require_native_protocol`
        `traffic.dispatch.native`
        `config.validation.validate_mtu`
    """
    from network.edge_fault import claim_learning, release_learning
    from config.capabilities import require_native_protocol
    require_native_protocol(elm.env_loader.node_config["node"], tmm.NetworkLayer.SEC_PATH_MAB)
    dispatch.native(data.get("native_transport", True))
    if dispatch.protocol(data.get("transport_protocol", "UDP")) != "UDP":
        raise ValueError("MAB regret and throughput experiments support UDP only")
    traffic_runtime_validate_mtu(data.get("native_mtu", 576))
    traffic_runtime_validate_limits(1, data["destination_port"], data.get("timeout_seconds", 60))
    traffic_runtime_validate_name(data.get("experiment_name", "mab"))
    if (len(data["destinations"]) != 1 or type(data["experiment_time_elapsed_ms"]) is not int or
            not 0 < data["experiment_time_elapsed_ms"] <= 120000):
        raise ValueError("MAB requires one destination and an experiment duration of 0..120 seconds")
    if type(data["message_size"]) is not int or data["message_size"] <= 0:
        raise ValueError("MAB message_size must be a positive integer")
    if data["message_size"] > data.get("native_mtu", 576) - 28:
        raise ValueError("MAB UDP message_size must fit native_mtu - 28")
    interval = data["packet_sending_interval"]
    if type(interval) not in (int, float) or not math.isfinite(interval) or interval < 0:
        raise ValueError("packet_sending_interval must be finite and nonnegative (seconds)")
    # 进行 simulator params 的设置
    simulator_params = sm.SimulatorParams()
    simulator_params.number_of_pkts_per_link_or_batch_size = data["number_of_pkts_per_link"]
    if "mini_batch_size" in data:
        raise ValueError("mini_batch_size was removed; use max_sampling_packets for the per-batch cap")
    simulator_params.max_sampling_packets = data.get("max_sampling_packets", 60000)
    if type(simulator_params.max_sampling_packets) is not int or not 1 <= simulator_params.max_sampling_packets <= 60000:
        raise ValueError("max_sampling_packets must be 1..60000")
    simulator_params.learning_rate = data["learning_rate"]
    from learning.algorithms.learning_rate import validate_learning_rate_mode
    simulator_params.learning_rate_mode = validate_learning_rate_mode(data.get("learning_rate_mode", "constant"))
    if (simulator_params.learning_rate_mode != "constant" and
            data["sec_path_mab_strategy"] not in (tmm.SecPathMabType.SEC_PATH_MAB_STRATEGY_FIXED_BATCH,
                                                 tmm.SecPathMabType.SEC_PATH_MAB_STRATEGY_DYNAMIC_BATCH)):
        raise ValueError("upstream_feedback_ratio requires fixed-batch or dynamic-batch")
    simulator_params.minimum_delivery_ratio = data["minimum_delivery_ratio"]
    loss_source = data.get("learning_loss_source", "sampled")
    if loss_source not in ("sampled", "oracle"):
        raise ValueError("learning_loss_source must be sampled or oracle")
    automatic_fixed = (prepared and elm.env_loader.experiment_type in (0, 1)
                       and data["sec_path_mab_strategy"] == 1)
    automatic_dynamic = (prepared and elm.env_loader.experiment_type in (0, 1)
                         and data["sec_path_mab_strategy"] == 2)
    tracking = automatic_fixed and elm.env_loader.experiment_type == 0
    from learning.algorithms.window_sum import validate_options
    if "osmd_window_sizes" in data:
        raise ValueError("osmd_window_sizes is a batch-plan axis; node requests require a single osmd_window_size")
    simulator_params.osmd_mode = data.get("osmd_mode", "standard")
    simulator_params.osmd_window_size = data.get("osmd_window_size", 0)
    validate_options(simulator_params.osmd_mode, simulator_params.osmd_window_size)
    simulator_params.osmd_window_allowed = bool(prepared and elm.env_loader.experiment_type == 0)
    if simulator_params.osmd_mode == "window_sum" and not simulator_params.osmd_window_allowed:
        raise ValueError("window_sum requires an automatic UDP regret run")
    if loss_source == "oracle" and not tracking:
        raise ValueError("oracle loss requires an automatic fixed-batch UDP regret run")
    if tracking and (type(simulator_params.minimum_delivery_ratio) not in (int, float) or
                     not math.isfinite(simulator_params.minimum_delivery_ratio) or
                     not 0 < simulator_params.minimum_delivery_ratio <= 1):
        raise ValueError("Oracle diagnostics require minimum_delivery_ratio in (0, 1]")
    simulator_params.learning_loss_source = loss_source
    mode = data.get("feedback_update_mode", "batch_level")
    if mode not in ("batch_level", "segment_level"):
        raise ValueError("feedback_update_mode must be batch_level or segment_level")
    if mode == "segment_level" and (not tracking or loss_source != "sampled" or
            simulator_params.osmd_mode != "standard" or simulator_params.learning_rate_mode != "constant"):
        raise ValueError("segment_level requires automatic fixed-batch UDP regret, standard, constant and sampled")
    simulator_params.feedback_update_mode = mode
    simulator_params.sampling_mode = data.get("sampling_mode", "independent")
    simulator_params.fixed_batch_packets = data.get("fixed_batch_packets", 0)
    simulator_params.full_correlated_samples_per_batch = data.get("full_correlated_samples_per_batch", 0)
    simulator_params.min_ack_for_rtt_estimation = data["min_ack_for_rtt_estimation"]
    if "pairwise_samples_per_group" in data:
        raise ValueError("pairwise_samples_per_group was removed; use independent or full_correlated")
    from learning.algorithms.sampling import validate_options as validate_sampling
    validate_sampling(simulator_params, automatic_fixed=automatic_fixed, automatic_dynamic=automatic_dynamic)
    # 已删除的采样配置必须显式报错，避免旧客户端误以为加权仍生效。
    if any(key in data for key in ("fixed_batch_sampling_strategy", "fixed_sampling_min_requests",
                                   "fixed_sampling_history_max_age_ms", "fixed_sampling_uncertainty_strength")):
        raise ValueError("weighted sampling options were removed; use sampling_mode=independent or full_correlated")
    simulator_params.oracle_tracking = tracking
    from learning.algorithms.numerics import validate_edge_flow_floor
    if "probability_mode" in data:
        raise ValueError("probability_mode was removed; ordinary-DAG automatic fixed-batch uses edge-flow approximation")
    simulator_params.edge_flow_floor = data.get("edge_flow_floor", 1e-6)
    validate_edge_flow_floor(simulator_params.edge_flow_floor)
    simulator_params.enable_dade_algorithm = data["enable_dade_algorithm"]
    sampling_timeout = data.get("sampling_timeout_ms", 1000)
    if type(sampling_timeout) is not int or not 0 <= sampling_timeout <= 120000:
        raise ValueError("sampling_timeout_ms must be 0 (default) or 1..120000")
    simulator_params.sampling_timeout_ms = sampling_timeout or 1000
    simulator_params.experiment_time_elapsed_ms = data["experiment_time_elapsed_ms"]
    if "total_batches" in data:
        raise ValueError("total_batches was removed; use experiment_time_elapsed_ms and drain_seconds")
    drain = data.get("drain_seconds", 5)
    if type(drain) is not int or not 0 <= drain <= 120:
        raise ValueError("drain_seconds must be an integer in 0..120")
    simulator_params.drain_seconds = drain
    from learning.results.regret import validate_regret_options
    simulator_params.regret_window_ms = data.get("regret_window_ms", 100)
    simulator_params.regret_packet_trace = data.get("regret_packet_trace", False)
    validate_regret_options(simulator_params.regret_window_ms, simulator_params.regret_packet_trace)

    # 进行 client detailed info 的设置
    client_detailed_info = ClientDetailedInfo()

    client_detailed_info.selected_network_layer = tmm.NetworkLayer.SEC_PATH_MAB
    client_detailed_info.transmission_pattern = tmm.TransmissionType.STATUS_BATCH
    client_detailed_info.processes = 1
    client_detailed_info.transport_protocol = dispatch.protocol(data.get("transport_protocol", "UDP"))
    client_detailed_info.native_mtu = data.get("native_mtu", 576)
    client_detailed_info.timeout_seconds = data.get("timeout_seconds", 60)
    client_detailed_info.experiment_name = data.get("experiment_name", "mab")
    client_detailed_info.buffer_size = data["message_size"]
    client_detailed_info.destination_port = data["destination_port"]
    client_detailed_info.destinations = data["destinations"]
    client_detailed_info.message_size = data["message_size"]
    client_detailed_info.interval = interval
    client_detailed_info.content = ""


    # 进行 osmd 的启动
    if not prepared:
        claim_learning("cli")
    try:
        ssm.init_by_http(simulator_params=simulator_params, client_detailed_info=client_detailed_info)
        if prepared:
            from network.kernel.configurator import kernel_config_loader
            from network.native.control import _command
            # prepare 后再次核对实际加载的模块，避免旧 RTO 语义被标记为新策略。
            native = dict(item.split("=", 1) for item in
                          _command(kernel_config_loader.netlink_client, "status").split())
            if native.get("mab_rto_policy") != "2":
                raise RuntimeError("kernel requires mab_rto_policy=2; rebuild and load the updated pvm module")
            options = data.get("rto_config")
            names = ("link_delay_us", "initial_us", "min_us", "max_us", "margin_us")
            if (not isinstance(options, dict) or set(options) != set(names) or
                    any(type(options[name]) is not int or not 0 <= options[name] <= 60000000 for name in names) or
                    not 1 <= options["min_us"] <= options["max_us"] or
                    not 1 <= options["margin_us"] <= options["max_us"]):
                raise ValueError("online initialization requires valid rto_config in microseconds")
            reply = kernel_config_loader.netlink_client.send_netlink_data_and_retrieve_string(
                "mab-rto-config " + " ".join(str(options[name]) for name in names),
                tmm.NetlinkMessageType.CMD_NATIVE_TRANSPORT)
            if reply != "OK":
                raise RuntimeError("kernel rejected RTO configuration: " + str(reply))
            sm.simulator_instance.rto_config = dict(options)
            reply = kernel_config_loader.netlink_client.send_netlink_data_and_retrieve_string(
                f"mab-sampling-timeout {simulator_params.sampling_timeout_ms * 1000}",
                tmm.NetlinkMessageType.CMD_NATIVE_TRANSPORT)
            if reply != "OK":
                raise RuntimeError("kernel rejected sampling timeout: " + str(reply))
        from learning.controllers.manual import sync_initialized
        sync_initialized(sm.simulator_instance)
    except Exception:
        if not prepared:
            release_learning("cli")
        raise


def start_osmd_core(managed=False):
    """将已准备的学习所有权切换为运行态，执行实验并在结束时释放运行所有权。"""
    from config.capabilities import require_native_protocol
    require_native_protocol(elm.env_loader.node_config["node"], tmm.NetworkLayer.SEC_PATH_MAB)
    from network.edge_fault import start_learning, release_learning
    if not managed:
        start_learning("cli", "cli-running")
    try:
        ssm.start_by_http()
    finally:
        if not managed:
            release_learning("cli-running")


def start_sync_core(data):
    """在线计划绑定共同内核起点；其他调用仅同步实验时钟，不创建故障线程。"""
    if getattr(sm.simulator_instance, "fault_plan", None) is not None:
        from learning.faults import timeline
        timeline.arm(sm.simulator_instance, data)
        return
    if data.get("kernel_start_us") is not None:
        raise ValueError("kernel fault start requires an installed plan")
    if elm.env_loader.experiment_type not in (tm.SecPathMabExperimentType.TYPE_REGRET,
                                            tm.SecPathMabExperimentType.TYPE_THROUGHPUT):
        raise ValueError("unsupported experiment_type")
    timestamp = data["current_timestamp"]
    sm.simulator_instance.sync_timestamp = timestamp
    sm.simulator_instance.sync_monotonic = time.monotonic() + timestamp / 1000 - time.time()
