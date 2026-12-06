"""为普通 IPv4、固定拓扑路径协议和星座动态 LiR 单播提供测量适配。

调用关系：
    traffic.service → request_info/run → traffic.preparation 和 network.native → measurement.streams。
"""
from config.traffic import unicast_capabilities as capabilities
import ipaddress
import math
import socket
from types import SimpleNamespace

from traffic.measurement import streams as measured
from traffic import readiness as runtime
from config.validation import validate_limits as runtime_validate_limits, validate_name as runtime_validate_name
from config.node import load_node_config
from config.capabilities import MEASURED_NATIVE_PROTOCOLS, MEASURED_MULTIPATH_PROTOCOLS, lir_enabled, ospf_enabled, tcp_uses_ipv4_return
from network.native.routing import check_plain_route, require_ipv4_return


def request_info(data, task):
    """校验协议能力、角色、载荷和目的节点，生成测量选项及 native 准备参数。

    内部协作：
        `config.node.load_node_config`
        `config.traffic.unicast_capabilities`
        `config.capabilities.tcp_uses_ipv4_return`
    """
    cfg = load_node_config()
    available = capabilities(cfg)
    layer, role = data.get("selected_network_layer"), data.get("role")
    if layer not in available["networks"] or role not in ("client", "server"):
        raise ValueError("node does not support the requested unicast protocol")
    if data.get("measured_unicast") is not True or data.get("native_transport", True) is not True:
        raise ValueError("measured unicast requires native_transport=true")
    if type(data.get("persist_result", True)) is not bool:
        raise ValueError("persist_result must be boolean")
    transport = data.get("transport_protocol", "UDP")
    if transport not in ("TCP", "UDP"):
        raise ValueError("transport must be TCP or UDP")
    if layer in MEASURED_MULTIPATH_PROTOCOLS and transport != "UDP":
        raise ValueError("page multipath measurements support UDP only")
    if tcp_uses_ipv4_return(layer, transport):
        require_ipv4_return(cfg)
    count = data.get("processes", 1)
    port = data.get("destination_port") if role == "client" else data.get("listen_port")
    timeout = data.get("timeout_seconds", 30)
    runtime_validate_limits(count, port, timeout)
    runtime_validate_name(data["experiment_name"])
    duration, size, interval = data.get("duration_seconds", 30), data.get("buffer_size", 512), data.get("interval", 0)
    if (not isinstance(duration, (int, float)) or not math.isfinite(duration) or not 0 < duration <= 120
            or type(size) is not int or not 24 <= size <= (548 if transport == "UDP" else 65536)
            or not isinstance(interval, (int, float)) or not math.isfinite(interval) or interval < 0):
        raise ValueError("invalid duration, write size or interval; IPv4/native UDP limit is 548 bytes")
    if data.get("native_mtu", 576) != 576:
        raise ValueError("measured IPv4/native uses inner MTU 576")
    target = data.get("destinations")
    if role == "client" and (not isinstance(target, list) or len(target) != 1 or not isinstance(target[0], str)
                             or target[0] not in available["destinations"]):
        raise ValueError("one remote node in the current topology is required")
    if role == "client" and layer in MEASURED_MULTIPATH_PROTOCOLS and target[0] not in available["multipath_destinations"].get(layer, []):
        raise ValueError("the selected source/target has no configured multipath route")
    peer = data.get("source_node")
    if role == "server" and (not isinstance(peer, str) or peer not in available["destinations"]):
        raise ValueError("source_node must name a remote node in the current topology")
    return SimpleNamespace(selected_network_layer=layer, role=role, traffic_task=task, config=cfg,
                           capabilities=available, destinations=target, source_node=peer, transport_protocol=transport,
                           native_mtu=576, timeout_seconds=timeout, persist_result=data.get("persist_result", True),
                           opt={"network_layer": layer, "transport": transport, "family": socket.AF_INET,
                                "processes": count, "port": port, "experiment_name": data["experiment_name"],
                                "duration_seconds": duration, "payload_size": size, "interval": interval,
                                "tcp_mss": 536, "timeout": timeout})


def run(data, task):
    """按协议准备普通 IPv4 路由或 native 映射，再调用公共测量发送器或接收器。

    内部协作：
        `traffic.transports.unicast.request_info`
        `config.capabilities.tcp_uses_ipv4_return`
        `traffic.measurement.streams.send`
    """
    info = request_info(data, task)
    if task.stop_event.is_set():
        raise RuntimeError("traffic cancelled")
    source = str(ipaddress.IPv4Address(info.capabilities["service_address"]))
    ipv4_return = tcp_uses_ipv4_return(info.selected_network_layer, info.transport_protocol)
    if info.selected_network_layer in MEASURED_NATIVE_PROTOCOLS:
        from network.native.control import prepare_local
        from traffic.preparation import configure_client
        from network.native.routing import MARK, uses_marked_routes
        if uses_marked_routes(info.config) and not (info.role == "server" and ipv4_return):
            info.opt["socket_mark"] = MARK
        if info.role == "server":
            prepare_local(576, require_leases=True)
        else:
            # 配置层使用内核协议编号；公共测量层保留可读的协议名称。
            native = SimpleNamespace(**vars(info))
            native.selected_network_layer = MEASURED_NATIVE_PROTOCOLS[info.selected_network_layer]
            native.mapping_lease_name = info.opt["experiment_name"]
            address = configure_client(native, info.transport_protocol)
    if task.stop_event.is_set():
        raise RuntimeError("traffic cancelled")
    if info.role == "server":
        if info.transport_protocol == "TCP" and (info.selected_network_layer == "IP" or ipv4_return):
            check_plain_route(info.config, source, info.capabilities["destinations"][info.source_node]["ipv4"])
        return measured.receive(info, task, info.opt, source)
    if info.selected_network_layer == "IP":
        address = str(ipaddress.IPv4Address(info.capabilities["destinations"][info.destinations[0]]["ipv4"]))
        check_plain_route(info.config, source, address)
    info.native_measurement = info.selected_network_layer != "IP"
    return measured.send(info, task, info.opt, address, source)
