"""注册内核参数、路由、native 准备和故障控制接口。

调用关系：
    本模块解析请求和封装响应；实际修改交给 network.operations、kernel、native 和 lir_dynamic。
"""
from network.operations import modify_bloom_filter_parameters_core, insert_session_table_entries_core, load_routes_core
from network.operations import load_multipath_table_core, clean_multipath_state_core
import json
from flask import request
from api.http import responses as jrm
from gevent import get_hub
from config import runtime as elm
from network.kernel import configurator as kcm
from api.http.application import flask_instance

@flask_instance.route("/modifyBloomFilter", methods=["POST"])
def flask_modify_bloom_filter_paramters():
    """解析有效位数并委托网络操作层修改 Bloom filter 参数。"""
    data = json.loads(request.data)

    modify_bloom_filter_parameters_core(data)

    response_data = {
        "status": "success"
    }
    return jrm.get_json_response_from_map(response_data, 200)


@flask_instance.route("/resetProcessingTimeStatistics", methods=["POST"])
def reset_processing_time_statistics():
    """清空内核包处理时间统计并返回内核响应。"""
    response = kcm.kernel_config_loader.reset_processing_time_statistics()
    return jrm.get_json_response_from_map({
        "status": "success",
        "result": response,
    }, 200)


@flask_instance.route("/retrieveProcessingTimeStatistics", methods=["GET", "POST"])
def retrieve_processing_time_statistics():
    """读取内核包处理时间统计并封装为 JSON 响应。"""
    response = kcm.kernel_config_loader.retrieve_processing_time_statistics()
    return jrm.get_json_response_from_map({
        "status": "success",
        "result": response,
    }, 200)


@flask_instance.route("/prepareNativeTransport", methods=["POST"])
def prepare_native_transport():
    """在线程池准备本地 native 设备、映射及可选回程，失败时返回冲突响应。"""
    from network.native.control import prepare_local
    try:
        data = request.get_json()
        if not isinstance(data, dict):
            raise ValueError("native transport request must be an object")
        result = get_hub().threadpool.apply(prepare_local, (
            data.get("mtu", 576), data.get("mapping"), data.get("require_leases", False),
            data.get("ipv4_return_to"), data.get("require_multipath_tcp", False)))
        return jrm.get_json_response_from_map({"status": "success", "result": result}, 200)
    except Exception as exc:
        return jrm.get_json_response_from_map({"status": "error", "message": str(exc)}, 409)


@flask_instance.route("/edgeFaultStatus", methods=["POST"])
@flask_instance.route("/syncMabEdgeFault", methods=["POST"])
@flask_instance.route("/claimManualEdgeFault", methods=["POST"])
@flask_instance.route("/getEdgeFault", methods=["POST"])
@flask_instance.route("/setEdgeFault", methods=["POST"])
def edge_fault_api():
    """分派边故障操作；模型同步请求交给学习控制器，其余请求交给网络故障控制层。"""
    from network.edge_fault import handle
    try:
        if request.path == "/syncMabEdgeFault":
            from learning.controllers.manual import sync_fault
            result = get_hub().threadpool.apply(sync_fault, (request.get_json(silent=True),))
        else:
            result = get_hub().threadpool.apply(handle, (request.path, request.get_json(silent=True)))
        return jrm.get_json_response_from_map({"status": "success", "result": result}, 200)
    except Exception as exc:
        return jrm.get_json_response_from_map({"status": "error", "message": str(exc)}, 409)


@flask_instance.route("/insertSessionTableEntries", methods=["POST"])
def insert_session_table_entries():
    """按请求数量插入用于实验的会话表项。"""
    print(f"node_id: {elm.env_loader.node_id} insert session table entries", flush=True)
    data = json.loads(request.data)
    insert_session_table_entries_core(data)
    response_data = {
        "status": "success"
    }
    return jrm.get_json_response_from_map(response_data, 200)


@flask_instance.route("/clearSessionTableEntries", methods=["POST"])
def clear_session_table_entries():
    """清空内核会话表，并返回操作成功响应。"""
    print(f"node_id: {elm.env_loader.node_id} clear session table entries", flush=True)
    kcm.kernel_config_loader.clear_session_table_entries()
    response_data = {
        "status": "success"
    }
    return jrm.get_json_response_from_map(response_data, 200)


@flask_instance.route("/loadRoutes", methods=["POST"])
def load_routes():
    """按传输类型重新加载配置中的静态路由并写入内核。"""
    print(f"load routes", flush=True)
    data = json.loads(request.data)
    load_routes_core(data)
    response_data = {
        "status": "success"
    }
    return jrm.get_json_response_from_map(response_data, 200)


@flask_instance.route("/loadMultipathTable", methods=["POST"])
def load_multipath_table():
    """按请求的多路径路由类型初始化并填充内核多路径表。"""
    print(f"load multipath table")
    data = json.loads(request.data)
    load_multipath_table_core(data)
    response_data = {
        "status": "success"
    }
    return jrm.get_json_response_from_map(response_data, 200)


@flask_instance.route("/clearMultipathState", methods=["POST"])
def clean_multipath_state():
    """委托网络操作层清理多路径分段和输出链路状态。"""
    print(f"clean multipath table")
    clean_multipath_state_core()
    response_data = {
        "status": "success"
    }
    return jrm.get_json_response_from_map(response_data, 200)


@flask_instance.route("/lirControl", methods=["POST"])
def lir_control():
    """在线程池执行动态 LiR 控制请求，并返回快照或状态信息。"""
    from network.lir_dynamic import control
    try:
        result = get_hub().threadpool.apply(control, (request.get_json(),))
        return jrm.get_json_response_from_map({"status": "success", "result": result}, 200)
    except Exception as exc:
        return jrm.get_json_response_from_map({"status": "error", "message": str(exc)}, 409)


@flask_instance.route("/optDiagnostics", methods=["POST"])
def opt_diagnostics():
    """只读快照；独立 netlink 连接，不开启反馈或重置计数。"""
    from network.native.opt_diagnostics import collect
    result = get_hub().threadpool.apply(collect)
    return jrm.get_json_response_from_map({"status": "success", "result": result}, 200)
