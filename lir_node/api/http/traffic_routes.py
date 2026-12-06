"""为 Flask 注册同步收发和异步流量任务接口。

调用关系：
    同步收发委托 traffic.requests；异步接口委托 api.http.traffic；就绪查询读取 traffic.readiness。
"""
from config.validation import validate_limits as traffic_runtime_validate_limits
from traffic.requests import start_client_core, start_server_core
import json
from flask import request
from api.http import responses as jrm
from datetime import datetime
from traffic import dispatch, readiness as traffic_runtime
from gevent import get_hub
from api.http.application import flask_instance

@flask_instance.route("/startClient", methods=["POST"])
def flask_start_client():
    """解析同步客户端请求，按协议选择在线程池或当前 HTTP 执行上下文中发送。"""
    data = json.loads(request.data)

    current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print("启动客户端-格式化时间:", current_time, flush=True)

    if dispatch.protocol(data.get("transport_protocol", "UDP")) == "TCP" or data["selected_network_layer"] not in ("IP", "SRV6"):
        # 原生 socket 工作在 OS 线程中，HTTP hub 可继续响应准备映射和就绪查询。
        result = get_hub().threadpool.apply(start_client_core, (data,))
    else:
        result = start_client_core(data)

    response_data = {
        "status": "success", "result": result
    }
    return jrm.get_json_response_from_map(response_data, 200)


@flask_instance.route("/startServer", methods=["POST"])
def flask_start_server():
    """在线程池运行同步接收任务，使 HTTP 服务仍可响应就绪和控制请求。"""
    data = json.loads(request.data)

    current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print("启动服务器端-格式化时间:", current_time, flush=True)

    # 所有接收器均需让出 HTTP 执行线程，以便控制端继续查询绑定和监听状态。
    # 普通 IP/SRv6 UDP 接收器等待子进程时也遵守此约束。
    result = get_hub().threadpool.apply(start_server_core, (data,))

    response_data = {
        "status": "success", "result": result
    }
    return jrm.get_json_response_from_map(response_data, 200)


@flask_instance.route("/multipathTask", methods=["POST"])
@flask_instance.route("/trafficInfo", methods=["POST"])
@flask_instance.route("/startTraffic", methods=["POST"])
@flask_instance.route("/trafficJobStatus", methods=["POST"])
@flask_instance.route("/finishTraffic", methods=["POST"])
@flask_instance.route("/stopTraffic", methods=["POST"])
@flask_instance.route("/releaseNativeTransport", methods=["POST"])
@flask_instance.route("/ipv6RouteStatus", methods=["POST"])
def traffic_api():
    """在线程池调用共用流量接口，并保留其响应内容和 HTTP 状态码。"""
    from api.http.traffic import handle
    response, status = get_hub().threadpool.apply(handle, (request.path, request.get_json(silent=True)))
    return jrm.get_json_response_from_map(response, status)


@flask_instance.route("/trafficStatus", methods=["POST"])
def traffic_status():
    """校验端口范围，查询指定协议的连续监听端口是否全部就绪。"""
    data = request.get_json()
    transport = dispatch.protocol(data.get("transport_protocol", "UDP"))
    port, count = data["listen_port"], data.get("processes", 1)
    traffic_runtime_validate_limits(count, port, 60)
    return jrm.get_json_response_from_map({"status": "success", "ready": traffic_runtime.ready(transport, port, count)}, 200)
