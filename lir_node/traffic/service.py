"""为异步流量任务解析参数并选择具体业务实现。

调用关系：
    api.http.traffic.handle → request_info 做同步校验 → jobs.start(run) → run 在后台分派收发。
"""
from types import SimpleNamespace
from traffic.transports import ipv6
from traffic.info import traffic_info as ipv6_traffic_info

def request_info(data, task):
    """按页面 MAB、测量单播、MAB 接收、LiR 或 IPv6/SRv6 分支构造参数对象。

    内部协作：
        `learning.controllers.manual.request_info`
        `traffic.transports.unicast.request_info`
        `traffic.protocols.lir.info`
    """
    if data.get("web_mab") is True:
        from learning.controllers.manual import request_info as mab_info
        return mab_info(data, task)
    if data.get("measured_unicast") is True:
        from traffic.transports.unicast import request_info as unicast_info
        return unicast_info(data, task)
    if data.get("selected_network_layer") == "SEC_PATH_MAB":
        from traffic.protocols.mab_receiver import info
        return info(data, task)
    if data.get("selected_network_layer") == "LIR":
        from traffic.protocols.lir import info
        return info(data, task)
    role = data.get("role")
    layer = data.get("selected_network_layer")
    if role not in ("client", "server") or layer not in ("SRV6", "IPV6"):
        raise ValueError("client/server role and SRV6/IPV6 network layer required")
    if data.get("native_transport", True) is not True:
        raise ValueError("IPv6 traffic requires native_transport=true")
    protocol = data.get("transport_protocol", "TCP")
    if not isinstance(protocol, str) or protocol.upper() not in ("TCP", "UDP"):
        raise ValueError("transport_protocol must be TCP or UDP")
    if type(data.get("persist_result", True)) is not bool:
        raise ValueError("persist_result must be a boolean")
    info = SimpleNamespace(
        selected_network_layer=layer, transport_protocol=protocol.upper(),
        timeout_seconds=data.get("timeout_seconds", 30),
        duration_seconds=data.get("duration_seconds", 30),
        buffer_size=data.get("buffer_size", 512), interval=data.get("interval", 0),
        srv6_link_mtu=data.get("srv6_link_mtu", 1500),
        srv6_max_segments=data.get("srv6_max_segments", 0), traffic_task=task,
        persist_result=data.get("persist_result", True),
    )
    if role == "server":
        info.selected_number_of_processes = data.get("processes", 1)
        info.selected_listen_port = data["listen_port"]
        info.selected_experiment_name = data["experiment_name"]
        info.selected_ip_version = data.get("ip_version", "Ipv6")
        if info.selected_ip_version != "Ipv6":
            raise ValueError("IPv6 receiver requires ip_version=Ipv6")
    else:
        info.processes = data.get("processes", 1)
        info.destination_port = data["destination_port"]
        info.experiment_name = data["experiment_name"]
        info.transmission_pattern = data.get("transmission_pattern", "duration")
        info.destinations = data.get("destinations")
        info.source_ipv6 = data.get("source_ipv6", "")
        if not isinstance(info.destinations, list) or len(info.destinations) != 1 or not isinstance(info.destinations[0], str):
            raise ValueError("one destination node name required")
        mapping = ipv6_traffic_info()["ipv6"] if layer == "IPV6" else ipv6_traffic_info()["srv6"]
        if info.destinations[0] not in mapping["destinations"]:
            raise ValueError("destination is not present in the node configuration")
    return info


def run(data, task):
    """执行已登记的流量任务，将请求转交相应协议或学习实现并返回结果。"""
    if data.get("web_mab") is True:
        from learning.controllers.manual import run as run_mab
        return run_mab(data, task)
    if data.get("measured_unicast") is True:
        from traffic.transports.unicast import run as run_unicast
        return run_unicast(data, task)
    if data.get("selected_network_layer") == "SEC_PATH_MAB":
        from traffic.protocols.mab_receiver import run as run_mab
        return run_mab(data, task)
    if data.get("selected_network_layer") == "LIR":
        from traffic.protocols.lir import run as run_lir
        return run_lir(data, task)
    info = request_info(data, task)
    return ipv6.start_client(info) if data["role"] == "client" else ipv6.start_server(info)
