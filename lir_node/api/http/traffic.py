"""完整节点和轻量节点共用的流量 HTTP 请求分派器。

调用关系：
    standalone.Handler 或 traffic_routes.traffic_api → handle → traffic.service、jobs、preparation 或 IPv6 路由查询。
"""
from traffic.service import request_info, run
from traffic.transports import ipv6
from traffic import jobs
from traffic.info import traffic_info as ipv6_traffic_info


def handle(path, data):
    """按 URL 分派能力查询、任务启动、状态、完成、取消及映射释放请求，返回响应字典和状态码。

    内部协作：
        `traffic.info.traffic_info`
        `traffic.service.request_info`
        `traffic.jobs.start`
    """
    try:
        if not isinstance(data, dict):
            raise ValueError("traffic request must be a JSON object")
        if path == "/multipathTask":
            from network.multipath_task import handle as multipath_handle
            result = multipath_handle(data)
        elif path == "/trafficInfo":
            result = ipv6_traffic_info()
        elif path == "/startTraffic":
            # 先同步拒绝非法请求，避免尚未通过校验就向调用方报告任务运行中。
            info = request_info(data, jobs.Task())
            if data.get("measured_unicast") is not True and data.get("selected_network_layer") not in ("LIR", "SEC_PATH_MAB"):
                ipv6.options(info, server=data["role"] == "server")
            result = jobs.start(data, run)
        elif path == "/trafficJobStatus":
            result = jobs.get(data).snapshot()
        elif path == "/finishTraffic":
            result = jobs.finish(data)
        elif path == "/stopTraffic":
            task = jobs.get(data)
            task.cancel()
            result = task.snapshot()
        elif path == "/releaseNativeTransport":
            from traffic.preparation import release_task_mappings
            result = release_task_mappings(data)
        elif path == "/ipv6RouteStatus":
            if not isinstance(data.get("destination"), str):
                raise ValueError("destination node name required")
            result = ipv6.route_status(data["destination"], data.get("network_layer", "IPV6"))
        else:
            return {"status": "error", "message": "unknown traffic endpoint"}, 404
        return {"status": "success", "result": result}, 200
    except (ValueError, KeyError, TypeError) as exc:
        return {"status": "error", "message": str(exc)}, 400
