"""常驻拓扑上的单组实验状态机：准备、运行、停止屏障、映射回收和初始故障恢复。

控制请求使用 run_id 和 previous_run_id 排除迟到请求。只在所有后台工作退出后
替换全局学习实例；内核以 run_id 隔离报文，回收旧上下文后每组 epoch 从 1 开始。
"""
import copy
import contextlib
import re
import threading
from pathlib import Path

from config import runtime as env
from learning import context
from network.kernel import configurator
from config.validation import validate_mtu

_lock = threading.RLock()
_current = None
_baseline = None
_finished = threading.Event()
_finished.set()


def kernel_run_status():
    """读取内核运行身份和缓存计数，供全节点屏障核对实际回收结果。"""
    from network.native.control import _command
    raw = _command(configurator.kernel_config_loader.netlink_client, "mab-run-status")
    result = dict(part.split("=", 1) for part in raw.split())
    if result.get("schema") != "1":
        raise RuntimeError("unsupported kernel MAB run status; update pvm")
    return result


def verify_kernel_run(run_id, expected_state, empty=False):
    """不能仅凭用户态状态宣布重置成功；必须同时确认身份、游标和两张反馈表。"""
    value = kernel_run_status()
    if value.get("run_id") != run_id or value.get("state") != expected_state:
        raise RuntimeError(f"kernel MAB run barrier mismatch: {value}")
    if empty and (any(value.get(key) != "0" for key in
                      ("epoch", "epoch_records", "ack_epochs", "ack_entries", "pending_tx", "flows"))
                  or value.get("retrieve_epoch") != "1"):
        raise RuntimeError(f"kernel MAB context was not reset: {value}")
    return value


def _require(data):
    """在状态锁内核对请求身份，禁止对前一组执行迟到操作。"""
    if _current is None or data.get("run_id") != _current["run_id"]:
        raise ValueError("unknown or stale MAB run_id")
    return _current


def status(data=None):
    """返回运行身份和本节点 ACK 快照，供停止屏障及中间节点反馈诊断使用。"""
    from network.native.control import mab_ack_diagnostics
    with _lock:
        result = {"run_id": _current["run_id"] if _current else "",
                  "state": _current["state"] if _current else "idle",
                  "export_error": _current.get("export_error") if _current else None}
        if _current is not None:
            result["ack_diagnostics"] = mab_ack_diagnostics()
            result["kernel_run"] = kernel_run_status()
            if "data_plane_diagnostics" in _current:
                result["data_plane_diagnostics"] = _current["data_plane_diagnostics"]
        return result


def guard_traffic(data):
    """接收任务也必须属于当前运行，防止迟到的 start/finish 请求跨组执行。"""
    with _lock:
        if _current is None:
            if data.get("run_id"):
                raise ValueError("MAB run is not prepared")
            return
        run = _require(data)
        if data.get("experiment_name") != run["run_id"] or run["state"] not in ("prepared", "initialized", "sender_ready", "synchronized", "running", "finished"):
            raise ValueError("MAB traffic request is outside its active run")
        if data.get("selected_network_layer") == "SEC_PATH_MAB":
            if data.get("native_mtu", 576) != run["request"].get("native_mtu", 576):
                raise ValueError("receiver native_mtu differs from the prepared run")
            if ("payload_size" in run["request"] and
                    data.get("expected_payload_size") != run["request"]["payload_size"]):
                raise ValueError("receiver payload size differs from the prepared run")


@contextlib.contextmanager
def traffic_scope(data):
    """把身份检查和接收任务登记连成原子操作，避免 stop 快照漏掉迟到的启动请求。"""
    with _lock:
        guard_traffic(data)
        yield


def _restore_faults():
    """恢复启动快照中的本地出边参数，并通过内核回读确认。"""
    loader = configurator.kernel_config_loader
    for row in _baseline["interfaces"]:
        if not row.get("edge_id"):
            continue
        fault = row.get("edge_fault") or {}
        drop, corrupt = fault.get("drop_ppm", 0), fault.get("corrupt_ppm", 0)
        loader.set_edge_fault(row["edge_id"], drop, corrupt)
        if loader.get_edge_fault(row["edge_id"]) != {"drop_ppm": drop, "corrupt_ppm": corrupt}:
            raise RuntimeError("initial edge fault readback failed: " + row["edge_id"])


def prepare(data):
    """冻结本组身份并独占学习资源，准备空内核上下文，发送入口直到同步时才开放。"""
    global _current, _baseline
    from network.native.control import prepare_local, _command
    from network.edge_fault import claim_learning, claim
    from learning.controllers.manual import reset_automatic_cache
    run_id = data.get("run_id")
    strategy, mode = data.get("strategy"), data.get("experiment_type")
    if not isinstance(run_id, str) or re.fullmatch(r"[0-9a-f]{32}", run_id) is None:
        raise ValueError("run_id must contain 32 lowercase hex digits")
    if type(strategy) is not int or strategy not in (1, 2, 3) or type(mode) is not int or mode not in (0, 1):
        raise ValueError("invalid strategy or experiment type")
    minimum = data.get("min_ack_for_rtt")
    if type(minimum) is not int or not 1 <= minimum <= 60000:
        raise ValueError("invalid min_ack_for_rtt")
    mtu = data.get("native_mtu", 576)
    validate_mtu(mtu)
    payload_size = data.get("payload_size", 512)
    if type(payload_size) is not int or not 1 <= payload_size <= mtu - 28:
        raise ValueError("MAB payload_size must fit native_mtu - 28")
    names = {e["name"] for e in env.env_loader.node_config["endpoints"]}
    if data.get("source") not in names or data.get("target") not in names or data["source"] == data["target"]:
        raise ValueError("run endpoints must belong to this topology")
    with _lock:
        if _current and _current["run_id"] == run_id:
            if _current["request"] == data and _current["state"] == "prepared":
                return status()
            raise ValueError("run_id already used")
        previous = _current["run_id"] if _current else ""
        if data.get("previous_run_id", "") != previous or (_current and _current["state"] != "reset"):
            raise ValueError("previous run has not been reset")
        if _baseline is None:
            _baseline = copy.deepcopy(env.env_loader.node_config)
        owner = "batch-" + run_id
        claim_learning(owner)
        _current = {"run_id": run_id, "state": "preparing", "request": copy.deepcopy(data), "owner": owner}
        stage = "claim_fault_control"
        try:
            claim("automatic")
            stage = "prepare_native_transport"
            prepare_local(mtu, require_leases=True)
            loader = configurator.kernel_config_loader
            stage = "check_kernel_capabilities"
            native = dict(p.split("=", 1) for p in _command(loader.netlink_client, "status").split())
            capabilities = ["mab_task_config", "mab_task_experiment", "mab_leases", "mab_rto", "mab_dynamic_continuous", "mab_unified_batches",
                            "mab_run_reset"]
            if strategy == 1 and mode == 0:
                capabilities.append("mab_oracle_counts")
            if strategy == 2:
                capabilities.append("mab_dynamic_regret_all")
            if mode == 0:
                capabilities.append("mab_fault_plan")
            missing = [name for name in capabilities if native.get(name) != "1"]
            if native.get("mab_run_wire") != "2":
                missing.append("mab_run_wire=2 (payload authentication)")
            if native.get("mab_rto_policy") != "2":
                missing.append("mab_rto_policy=2 (1.5x RTT with bidirectional adjustment)")
            if missing:
                raise RuntimeError("kernel lacks required capabilities: " + ", ".join(missing) +
                                   "; rebuild and load the updated pvm module; status=" + str(native))
            if native.get("flows") != "0":
                raise RuntimeError("expected zero old mappings before preparation; flows=" +
                                   str(native.get("flows", "missing")))
            stage = "reset_learning_cache"
            reset_automatic_cache()
            stage = "restore_initial_faults"
            _restore_faults()
            env.env_loader.sec_path_mab_type = strategy
            env.env_loader.experiment_type = mode
            stage = "prepare_kernel_run"
            _command(loader.netlink_client, f"mab-run-begin {run_id} {previous or '0' * 32}")
            verify_kernel_run(run_id, "prepared", empty=True)
            stage = "configure_kernel_mab_task"
            # native 启用后禁止单独修改实验类型；通过任务配置在空闲检查后一起写入。
            _command(loader.netlink_client,
                     f"mab-task-config {strategy - 1} {env.env_loader.number_of_hops} "
                     f"{env.env_loader.number_of_candidate_paths} {mode}")
            stage = "set_minimum_ack_count"
            loader.set_min_ack_for_rtt_estimation(minimum)
            stage = "read_kernel_epoch"
            native = dict(p.split("=", 1) for p in _command(loader.netlink_client, "status").split())
            _current["epoch_base"] = int(native["mab_epoch"])
            if _current["epoch_base"] != 0:
                raise RuntimeError("new MAB run must start with kernel epoch 0")
            stage = "create_learning_context"
            context.simulator_instance = context.Simulator(context.SimulatorParams(), None)
            _current["state"] = "prepared"
            return status()
        except Exception as exc:
            _current["state"] = "failed"
            # 保留异常链供节点日志定位源码，阶段信息随 HTTP 错误进入批次日志。
            raise RuntimeError(f"MAB prepare failed at {stage}: {type(exc).__name__}: {exc}") from exc


def prepare_sender(data):
    """接收端就绪后预备首批与套接字；无业务发送，失败仍由组间清理撤销映射。"""
    def prepare(managed):
        """三种在线策略预备同一发送进程、内核账本及推送通道。"""
        sm = context.simulator_instance
        from traffic.dispatch import protocol
        if protocol(sm.client_detailed_info.transport_protocol) != "UDP":
            raise ValueError("MAB regret and throughput experiments support UDP only")
        from learning.batch_traffic import KernelBatchTraffic
        from learning.strategies.fixed_batch_normal import prepare_fixed_batch_normal
        from learning.strategies.fixed_batch_path_mab import prepare_fixed_batch_path_mab
        if sm.traffic is not None:
            raise ValueError("sender is already prepared")
        if env.env_loader.sec_path_mab_type == 2:
            from learning.strategies.dynamic_batch import prepare_dynamic_model
            prepare_dynamic_model(sm)
        else:
            prepare_model = prepare_fixed_batch_normal if env.env_loader.sec_path_mab_type == 1 else prepare_fixed_batch_path_mab
            prepare_model(sm)
        sm.traffic = KernelBatchTraffic(sm)
        sm.traffic.prepare(sm.epoch_base + 1)
    return invoke("prepare_sender", data, prepare)


def load_fault_plan(data):
    """在初始化完成、发包之前安装完整计划，运行身份检查覆盖整个加载过程。"""
    from learning.faults import timeline
    with _lock:
        run = _require(data)
        source = env.env_loader.container_name == run["request"]["source"]
        if run["state"] != ("initialized" if source else "prepared"):
            raise ValueError("fault plan must be loaded before preparing the sender")
        return timeline.install(context.simulator_instance, run["run_id"], data.get("plan"), source)


def fault_plan_status(data):
    """按运行身份读取计划状态，供控制端核对全节点加载和共同起点。"""
    from learning.faults import timeline
    with _lock:
        run = _require(data)
        return timeline.status(run["run_id"])


def invoke(kind, data, handler):
    """串行执行本组的短控制操作；旧式调用仅在节点从未进入批量状态时可用。"""
    with _lock:
        if _current is None:
            if data.get("run_id"):
                raise ValueError("prepareMabRun is required before learning requests")
            return handler(False)
        run = _require(data)
        allowed = {"initialize": ("prepared",),
                   "prepare_sender": ("initialized",), "synchronize": ("prepared", "initialized", "sender_ready")}
        if run["state"] not in allowed[kind]:
            raise ValueError("MAB control operation is not allowed in " + run["state"])
        if kind in ("initialize", "prepare_sender") and env.env_loader.container_name != run["request"]["source"]:
            raise ValueError("only the source initializes a learning model")
        if kind == "initialize" and data.get("sec_path_mab_strategy") != run["request"]["strategy"]:
            raise ValueError("initialization strategy differs from the prepared run")
        if kind == "initialize":
            if data.get("native_mtu", 576) != run["request"].get("native_mtu", 576):
                raise ValueError("initialization native_mtu differs from the prepared run")
            if ("payload_size" in run["request"] and
                    data.get("message_size") != run["request"]["payload_size"]):
                raise ValueError("initialization message_size differs from the prepared run")
        if (kind in ("prepare_sender", "synchronize") and run["request"]["experiment_type"] == 0
                and getattr(context.simulator_instance, "fault_plan", None) is None):
            raise ValueError("loadMabFaultPlan must complete before sender preparation or synchronization")
        if (kind == "synchronize" and run["request"]["strategy"] in (1, 2, 3)
                and env.env_loader.container_name == run["request"]["source"]
                and run["state"] != "sender_ready"):
            raise ValueError("prepareMabSender must complete before synchronizing the source")
        handler(True)
        if kind == "initialize":
            sm = context.simulator_instance
            sm.epoch_base = run["epoch_base"]
            sm.run_id = run["run_id"]
            sm.client_detailed_info.mapping_lease_name = run["run_id"]
            sm.client_detailed_info.experiment_name = run["run_id"]
            sm.output_directory = str(Path("/configuration") / env.env_loader.container_name / "output" / run["run_id"])
            run["state"] = "initialized"
        elif kind == "prepare_sender":
            run["state"] = "sender_ready"
        elif kind == "synchronize":
            from network.native.control import _command
            _command(configurator.kernel_config_loader.netlink_client, f"mab-run-open {run['run_id']}")
            verify_kernel_run(run["run_id"], "open")
            run["state"] = "synchronized"
        return status()


def start(data, handler):
    """运行期间允许另一个请求设置停止标志，但禁止替换模型或再次启动。"""
    with _lock:
        if _current is None:
            if data.get("run_id"):
                raise ValueError("run has not been prepared")
            managed = False
        else:
            run = _require(data)
            if run["state"] != "synchronized" or env.env_loader.container_name != run["request"]["source"]:
                raise ValueError("source run is not ready to start")
            run["state"] = "running"
            _finished.clear()
            managed = True
    try:
        handler(managed)
    finally:
        if managed:
            with _lock:
                # stop 已封闭新任务入口时，不能因发送线程退出而重新开放入口。
                if run["state"] == "running":
                    run["state"] = "finished"
                _finished.set()


def stop(data):
    """先停止学习与发送工作，再取消本组接收任务；计划在后续 reset 屏障中回收。"""
    from traffic import jobs
    with _lock:
        run = _require(data)
        if run["state"] in ("stopped", "reset"):
            return status()
        run["state"] = "stopping"
        sm = context.simulator_instance
        sm.stop_event.set()
        if sm.traffic is not None:
            sm.traffic.stop_event.set()
    if not _finished.wait(60):
        raise RuntimeError("learning worker did not stop")
    if sm.traffic is not None:
        sm.traffic.close()
    jobs.stop_experiment(run["run_id"], 15)
    with _lock:
        from network.native.control import _command
        _command(configurator.kernel_config_loader.netlink_client, f"mab-run-close {run['run_id']}")
        verify_kernel_run(run["run_id"], "closed")
        run["state"] = "stopped"
        return status()


def export(data):
    """由控制端在全节点停止后调用；失败也标记已尝试，保留原错误和部分结果。"""
    with _lock:
        run = _require(data)
        if run["state"] != "stopped":
            raise ValueError("stop every node before exporting results")
        if "data_plane_diagnostics" not in run:
            from network.native.diagnostics import collect
            run["data_plane_diagnostics"] = collect(
                configurator.kernel_config_loader.netlink_client,
                run["run_id"], env.env_loader.container_name)
        if run.get("export_attempted"):
            if run.get("export_error"):
                raise RuntimeError(run["export_error"])
            return status()
        sm = context.simulator_instance
        pending = getattr(sm, "pending_export", None)
        try:
            if pending is not None:
                pending()
        except Exception as exc:
            run["export_error"] = str(exc)
            raise
        finally:
            run["export_attempted"] = True
            sm.pending_export = None
        return status()


def reset(data):
    """所有节点停止屏障之后，回收本组双向映射，再恢复故障和释放学习所有权。"""
    from traffic.preparation import release_task_mappings
    from network.native.control import _command
    from network.edge_fault import release_learning, release_automatic
    from learning.controllers.manual import reset_automatic_cache
    with _lock:
        run = _require(data)
        if run["state"] == "reset":
            return status()
        if run["state"] != "stopped":
            raise ValueError("stop every node before resetting mappings")
        if getattr(context.simulator_instance, "pending_export", None) is not None:
            raise ValueError("export memory results before resetting this run")
        request = run["request"]
        release_task_mappings({"experiment_name": run["run_id"], "source": request["source"], "target": request["target"]})
        from learning.faults import timeline
        timeline.clear(context.simulator_instance)
        _command(configurator.kernel_config_loader.netlink_client, f"mab-run-reset {run['run_id']}")
        verify_kernel_run(run["run_id"], "reset", empty=True)
        _restore_faults()
        reset_automatic_cache()
        from learning.results.summary import release_memory
        output = getattr(context.simulator_instance, "output_directory", None)
        if output is not None:
            release_memory(output)
        context.simulator_instance = context.Simulator(context.SimulatorParams(), None)
        release_automatic()
        release_learning(run["owner"])
        run["state"] = "reset"
        return status()
