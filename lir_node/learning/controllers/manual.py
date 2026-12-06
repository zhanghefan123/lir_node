"""管理页面发起的按需 MAB 任务和实时故障模型同步。

调用关系：
    traffic.service → request_info/run；network 故障接口 → sync_fault；ChainMaker 复用对端模型登记与故障同步。
"""

from common.mab_limits import MAX_SAMPLE_NODES
from config.traffic import mab_capabilities as capabilities
"""页面 MAB 任务：复用学习循环，绑定可取消任务，不创建自动故障调度器。"""
import copy
import logging
import sys
import math
import threading
import time
from types import SimpleNamespace

from config.validation import validate_name as runtime_validate_name, validate_limits as runtime_validate_limits
from config.node import load_node_config
from learning.results.probabilities import PathProbabilityHistory

_lock = threading.RLock()
_active = None
_peer_models = {}
_faults = {}
_task_owner = None
_kernel_configured = False


def _reserve_task(owner):
    """在锁保护下独占当前任务资源，拒绝前一个任务尚未清理时重复占用。"""
    global _task_owner
    with _lock:
        if _task_owner is not None:
            raise ValueError("上一 MAB 任务尚未清理，请等待清理重试完成")
        _task_owner = owner


def release_task(owner):
    """在租约释放后清理匹配任务的内核学习状态，忽略不属于当前任务的迟到清理。"""
    global _task_owner, _kernel_configured
    from network.native.control import _command
    from network.kernel.configurator import kernel_config_loader
    with _lock:
        if _task_owner != owner:
            return
        if _kernel_configured:
            _command(kernel_config_loader.netlink_client, "mab-task-clear")
        _task_owner, _kernel_configured = None, False


def _task_config(cfg, data, strategy):
    """从节点配置生成任务专用学习子图，校验端点和接口均来自已安装拓扑。

    内部协作：
        `config.node.validate`
    """
    from config.node import validate
    plan = data.get("mab_plan")
    if not isinstance(plan, dict) or not isinstance(plan.get("learning"), dict):
        raise ValueError("MAB task requires a candidate graph from the topology controller")
    hops, paths = plan.get("hops"), plan.get("paths")
    if type(hops) is not int or not 1 <= hops <= MAX_SAMPLE_NODES or type(paths) is not int or not 1 <= paths <= 1124:
        raise ValueError("invalid MAB task dimensions")
    endpoints = {e["name"]: e for e in cfg["endpoints"]}
    target = endpoints.get(data["destinations"][0])
    local = endpoints[cfg["node"]["container_name"]]
    graph = plan["learning"].get("topology")
    if not target or target == local or not isinstance(graph, dict):
        raise ValueError("invalid MAB source or destination")
    if graph.get("source_dest_params") != {"source": f"EndHost-{local['graph_node_id']}",
                                           "destination": f"EndHost-{target['graph_node_id']}"}:
        raise ValueError("MAB graph does not match this transfer's endpoints")
    if not isinstance(graph.get("edges"), list) or not 1 <= len(graph["edges"]) <= 127:
        raise ValueError("MAB task requires 1..127 real directed edges")
    # 任务可以选择拓扑子图，但不能添加实际拓扑中不存在的出接口。
    inventory = {r.get("edge_id"): r for r in cfg["learning"]["interfaces"]}
    rows = plan["learning"].get("interfaces")
    if not isinstance(rows, list) or not rows:
        raise ValueError("MAB task requires outgoing interfaces")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid MAB task interface")
        original = inventory.get(row.get("edge_id"))
        if original is None or any(row.get(k) != original.get(k) for k in
                                  ("name", "link_id", "source_node_id", "target_node_id", "peer_ipv4")):
            raise ValueError("MAB task interface differs from the installed topology")
    result = copy.deepcopy(cfg)
    result["learning"] = copy.deepcopy(plan["learning"])
    result["node"].update(enable_sec_path_mab="true", sec_path_mab_type=str(strategy),
                           number_of_hops=str(hops), number_of_candidate_paths=str(paths), experiment_type="1")
    return validate(result)


def request_info(data, task):
    """校验页面任务角色、策略、学习参数和时长，返回发送学习或接收任务所需参数。

    内部协作：
        `config.node.load_node_config`
        `config.traffic.mab_capabilities`
        `config.validation.validate_name`
    """
    cfg = load_node_config()
    cap = capabilities(cfg)
    if data.get("web_mab") is not True or data.get("selected_network_layer") != "SEC_PATH_MAB" or not cap["enabled"]:
        raise ValueError("page MAB requires web_mab=true and enabled SEC_PATH_MAB")
    if data.get("role") == "server":
        from traffic.protocols.mab_receiver import info
        return info(data, task)
    if data.get("role") != "client" or not isinstance(data.get("destinations"), list) or len(data["destinations"]) != 1 or not isinstance(data["destinations"][0], str):
        raise ValueError("MAB requires one destination")
    if data.get("transport_protocol") != "UDP" or data.get("native_transport", True) is not True:
        raise ValueError("MAB regret and throughput experiments require native UDP")
    runtime_validate_name(data["experiment_name"])
    runtime_validate_limits(1, data["destination_port"], data.get("timeout_seconds", 30))
    options = data.get("mab") or {}
    if not isinstance(options, dict):
        raise ValueError("mab options must be an object")
    if any(key in source for source in (data, options)
           for key in ("osmd_mode", "osmd_window_size", "osmd_window_sizes")):
        raise ValueError("OSMD window options are available only in automatic UDP regret runs")
    strategy = options.get("strategy", 1)
    if type(strategy) is not int or strategy not in (1, 2, 3):
        raise ValueError("MAB strategy must be 1, 2 or 3")
    cfg = _task_config(cfg, data, strategy)
    batch = options.get("batch_size", 30)
    if "mini_batch_size" in options:
        raise ValueError("mini_batch_size was removed; use max_sampling_packets")
    maximum = options.get("max_sampling_packets", 60000)
    rate, minimum = options.get("learning_rate", .01), options.get("minimum_delivery_ratio", .9)
    if type(batch) is not int or not 1 <= batch <= 60000 or type(maximum) is not int or not 1 <= maximum <= 60000:
        raise ValueError("MAB batch and max_sampling_packets must be 1..60000")
    if cfg["node"]["sec_path_mab_type"] == "3" and batch * int(cfg["node"]["number_of_hops"]) > 60000:
        raise ValueError("路径级 MAB 的批次包数乘以跳数不得超过 60000")
    for value, inclusive in ((rate, True), (minimum, False)):
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 1 or (not inclusive and value == 1):
            raise ValueError("invalid MAB learning rate or minimum delivery ratio")
    duration, size, interval = data.get("duration_seconds"), data.get("buffer_size"), data.get("interval")
    if type(duration) is not int or not 1 <= duration <= 120 or type(size) is not int or not 24 <= size <= 548:
        raise ValueError("invalid MAB duration or payload size")
    if type(interval) not in (int, float) or not math.isfinite(interval) or not .0001 <= interval <= 60:
        raise ValueError("invalid MAB send interval")
    if data.get("native_mtu", 576) != 576 or data.get("processes", 1) != 1:
        raise ValueError("page MAB uses one stream and inner MTU 576")
    return SimpleNamespace(config=cfg, batch=batch, maximum=maximum, rate=rate, minimum=minimum)


def _publish(sm):
    """重新计算候选路径评分和最佳路径，并向已启用的 regret 采集器发布版本。"""
    from learning.algorithms.osmd import recalculate_score_and_find_best_path
    best = recalculate_score_and_find_best_path(sm)
    sm.packet_best_path_id = best.path_id
    if sm.regret_collector is not None:
        sm.regret_collector.publish_version()


def _apply_fault(sm, edge_id, fault):
    """将指定边的实际故障参数同步到学习图中的对应边。"""
    edge = sm.sim_graph.edge_mapping.get(edge_id)
    if edge is not None:
        edge.drop_ppm = fault["drop_ppm"]
        edge.corrupt_ratio_start = edge.corrupt_ratio_end = fault["corrupt_ppm"]


def sync_fault(data):
    """记录边故障状态，并在锁保护下更新当前任务或各对端模型与排名版本。

    内部协作：
        `config.node.load_node_config`
        `learning.controllers.manual._apply_fault`
        `learning.controllers.manual._publish`
    """
    if not isinstance(data, dict):
        raise ValueError("fault synchronization requires an object")
    cfg = load_node_config()
    edge_id, fault = data.get("edge_id"), data.get("fault")
    if not isinstance(edge_id, str) or not any(r.get("edge_id") == edge_id for r in cfg["learning"]["interfaces"]):
        raise ValueError("unknown learning interface")
    if not isinstance(fault, dict) or any(type(fault.get(k)) is not int or not 0 <= fault[k] <= 1000000 for k in ("drop_ppm", "corrupt_ppm")):
        raise ValueError("invalid learning edge fault")
    with _lock:
        _faults[edge_id] = dict(fault)
        from learning.context import simulator_instance
        models = list(_peer_models.values()) if _peer_models else [_active or simulator_instance]
        for sm in models:
            if sm is not None and sm.sim_graph is not None and sm.sim_graph.available_paths:
                with sm.regret_oracle_lock:
                    _apply_fault(sm, edge_id, fault)
                    _publish(sm)
    return {"synchronized": True}


def sync_initialized(sm):
    """将缓存的故障状态应用于新建学习模型，再计算当前路径排名。"""
    # 初始化期间收到的修改先缓存，路径枚举完成后再更新排名。
    with _lock, sm.regret_oracle_lock:
        for edge_id, fault in _faults.items():
            _apply_fault(sm, edge_id, fault)
        _publish(sm)


def reset_automatic_cache():
    """自动实验重置时清除旧故障快照；不能覆盖页面或常驻业务的学习状态。"""
    with _lock:
        if _active is not None or _peer_models or _task_owner is not None:
            raise ValueError("another learning task owns this node")
        _faults.clear()


def activate_learning(sm):
    """登记独占的页面学习模型并同步已有故障状态。"""
    global _active
    with _lock:
        if _active is not None or _peer_models:
            raise ValueError("another learning model is active")
        sync_initialized(sm)
        _active = sm


def deactivate_learning(sm):
    """仅当传入模型仍是当前活动模型时撤销登记。"""
    global _active
    with _lock:
        if _active is sm:
            _active = None


def activate_peer_models(models):
    """登记 ChainMaker 的多对端模型，并为每个模型同步故障状态。"""
    global _peer_models
    with _lock:
        if _active is not None or _peer_models:
            raise ValueError("another learning model is active")
        for sm in models.values():
            sync_initialized(sm)
        _peer_models = dict(models)


def deactivate_peer_models(models):
    """撤销与当前登记集合匹配的 ChainMaker 对端模型。"""
    global _peer_models
    with _lock:
        if _peer_models == models:
            _peer_models = {}


def _live_config(cfg):
    """读取实际边故障状态并生成更新后的配置快照，避免按过期配置初始化模型。

    内部协作：
        `network.native.control._control_gateway`
        `network.native.control._post`
    """
    from network.native.control import _control_gateway, _post
    cfg = copy.deepcopy(cfg)
    gateway = _control_gateway()
    deadline = time.monotonic() + 15
    endpoints = {e["graph_node_id"]: e for e in cfg["endpoints"]}
    participants = {row["source_node_id"] for row in cfg["learning"]["interfaces"]}
    for node_id in sorted(participants):
        _post(gateway, endpoints[node_id], {}, deadline, "/claimManualEdgeFault")
    faults = {}
    for row in cfg["learning"]["interfaces"]:
        if row.get("edge_id"):
            result = _post(gateway, endpoints[row["source_node_id"]], {"edge_id": row["edge_id"]}, deadline, "/getEdgeFault")
            row["edge_fault"] = result["fault"]
            faults[row["edge_id"]] = result["fault"]
    graphs = list(cfg["learning"].get("peers", {}).values())
    if cfg["learning"].get("topology"):
        graphs.append(cfg["learning"]["topology"])
    for graph in graphs:
        for edge in graph["edges"]:
            edge["fault"] = faults[edge["edge_id"]]
    return cfg


def run(data, task):
    """接收角色转交 MAB 接收器；发送角色独占资源、构造模型、运行所选策略并清理任务状态。

    内部协作：
        `learning.controllers.manual.request_info`
        `network.edge_fault.claim_learning`
        `traffic.protocols.mab_receiver.run`
    """
    global _kernel_configured
    options = request_info(data, task)
    if data["role"] == "server":
        from traffic.protocols.mab_receiver import run as receive
        result = receive(data, task)
        if result["status"] == "no_samples":
            result["sample_status"], result["status"] = "no_samples", "success"
        return result
    from network.edge_fault import claim_learning, release_learning
    from network.native.control import prepare_local, _command
    from network.kernel import configurator as kcm
    from learning import context as simulator
    from learning.controllers import initialize as init_simulator
    from learning.strategies import fixed_batch_normal_throughput, dynamic_batch_throughput, fixed_batch_path_mab
    from common import types as tm
    from traffic.models.client import ClientDetailedInfo
    owner = data["experiment_name"]
    claim_learning(owner)
    sm = None
    history = None
    try:
        _reserve_task(owner)
        prepare_local(576, require_leases=True)
        status = dict(p.split("=", 1) for p in _command(kcm.kernel_config_loader.netlink_client, "status").split())
        if any(status.get(name) != "1" for name in ("mab_leases", "mab_task_config", "mab_task_experiment")):
            raise ValueError("请更新并加载内核模块以支持 MAB 按任务配置实验类型和映射清理")
        cfg = _live_config(options.config)
        info = ClientDetailedInfo()
        vars(info).update(selected_network_layer=tm.NetworkLayer.SEC_PATH_MAB, transport_protocol=data["transport_protocol"],
            processes=1, destination_port=data["destination_port"], destinations=data["destinations"], experiment_name=owner,
            native_mtu=576, timeout_seconds=30, buffer_size=data["buffer_size"], message_size=data["buffer_size"],
            interval=data["interval"], content="", traffic_task=task, mapping_lease_name=owner, persist_result=False, web_mab=True)
        params = simulator.SimulatorParams(number_of_pkts_per_link_or_batch_size=options.batch, max_sampling_packets=options.maximum,
            learning_rate=options.rate, minimum_delivery_ratio=options.minimum, experiment_time_elapsed_ms=data["duration_seconds"] * 1000)
        sm = simulator.Simulator(params, info)
        sm.stop_event = task.stop_event
        init_simulator.initialize(sm, cfg)
        if task.stop_event.is_set():
            return {"status": "success", "sent_bytes": 0}
        strategy = int(cfg["node"]["sec_path_mab_type"])
        # 收到失败响应不代表内核一定未写入，清理时仍须考虑写入已生效的情况。
        with _lock:
            _kernel_configured = True
        # 页面手动实验使用吞吐模式（1），与批次共用带实验类型的任务配置入口。
        _command(kcm.kernel_config_loader.netlink_client,
                 f"mab-task-config {strategy - 1} {cfg['node']['number_of_hops']} {cfg['node']['number_of_candidate_paths']} 1")
        status = dict(p.split("=", 1) for p in _command(kcm.kernel_config_loader.netlink_client, "status").split())
        sm.epoch_base = int(status["mab_epoch"])
        history = PathProbabilityHistory(sm.sim_graph, cfg["endpoints"])
        sm.path_probability_observer = history.record
        activate_learning(sm)
        if task.stop_event.is_set():
            return {"status": "success", "sent_bytes": 0}
        sm.sync_timestamp = time.time() * 1000
        with task.lock:
            task.ready = True
        if strategy == 1:
            fixed_batch_normal_throughput.start_fixed_batch_normal_throughput(sm)
        elif strategy == 2:
            kcm.kernel_config_loader.set_min_ack_for_rtt_estimation(params.min_ack_for_rtt_estimation)
            dynamic_batch_throughput.start_dynamic_batch_throughput(sm)
        elif strategy == 3:
            fixed_batch_path_mab.start_fixed_batch_path_mab(sm)
        else:
            raise ValueError("unsupported MAB strategy")
        result = sm.traffic.close() if sm.traffic else {}
        return {"status": "success", "sent_bytes": (result or {}).get("sent_bytes", (result or {}).get("sent_payload_bytes", 0))}
    finally:
        original_error = sys.exc_info()[1]
        cleanup_errors = []
        try:
            # 无论任务是否失败，都保留已经发生的选路记录。
            if history is not None:
                with task.lock:
                    task.path_probability_history = history.snapshot()
        except Exception as exc:
            cleanup_errors.append(exc)
        try:
            if sm is not None and sm.traffic is not None:
                sm.traffic.close()
        except Exception as exc:
            cleanup_errors.append(exc)
        for cleanup in (lambda: deactivate_learning(sm), lambda: release_learning(owner)):
            try:
                cleanup()
            except Exception as exc:
                cleanup_errors.append(exc)
        if cleanup_errors:
            if original_error is None:
                raise RuntimeError(f"MAB task cleanup failed: {cleanup_errors[0]}") from cleanup_errors[0]
            logging.getLogger(__name__).error("MAB task cleanup failed while preserving original error %s: %s",
                                              original_error, cleanup_errors)
