"""为普通 IPv6 与 SRv6 准备测量收发参数。

调用关系：
    traffic.service 或 ipv6_adapter → options/start_client/start_server → measurement.streams；route_status 查询实际路由就绪。
"""
from traffic.info import traffic_info
import ipaddress
import math
import socket

from traffic.measurement import streams as measured
from config.validation import validate_limits as runtime_validate_limits, validate_name as runtime_validate_name
from traffic.jobs import Task
from traffic.measurement.streams import HEADER
from config.node import load_node_config


def route_status(destination, network_layer="IPV6"):
    """查询配置中服务地址的 IPv6 路由、出口接口及 SRv6 封装是否符合目标网络模式。

    内部协作：
        `config.node.load_node_config`
        `traffic.info.traffic_info`
    """
    # 通过只读 Netlink 查询判断 IPv6 路由是否已经就绪。
    # 查询范围限制为节点配置中独立定义的业务服务地址。
    from pyroute2 import IPRoute
    cfg = load_node_config()
    if network_layer not in ("IPV6", "SRV6"):
        raise ValueError("network_layer must be IPV6 or SRV6")
    srv6 = network_layer == "SRV6"
    info = cfg["srv6"] if srv6 else traffic_info()["ipv6"]
    enabled = cfg["node"].get("enable_srv6") == "true" if srv6 else info["enabled"]
    if not enabled or destination not in info["destinations"]:
        raise ValueError("selected network mode requires an enabled service and configured destination")
    address = info["destinations"][destination]["ipv6"]
    source = info["service_address"]
    try:
        with IPRoute() as ipr:
            local = ipr.get_addr(family=socket.AF_INET6)
            if not any(a.get_attr("IFA_ADDRESS") == source for a in local):
                return {"ready": False, "reason": "local IPv6 service address not installed"}
            routes = ipr.route("get", family=socket.AF_INET6, dst=address, src=source)
            route = routes[0] if routes else None
            if route is None or route.get("type") != 1:
                return {"ready": False, "reason": "no unicast IPv6 route"}
            if srv6 and (route.get_attr("RTA_ENCAP_TYPE") != 5 or route.get_attr("RTA_ENCAP") is None):
                return {"ready": False, "reason": "SRv6 encapsulation policy is not installed for this destination"}
            if not srv6 and (route.get_attr("RTA_ENCAP") is not None or route.get_attr("RTA_ENCAP_TYPE") is not None):
                return {"ready": False, "reason": "ordinary IPv6 destination matches an encapsulation route"}
            links = ipr.get_links(route.get_attr("RTA_OIF"))
            name = links[0].get_attr("IFLA_IFNAME") if links else ""
            prefixes = {i["name"].rsplit("_idx", 1)[0] + "_idx" for i in cfg["interfaces"] if "_idx" in i["name"]}
            # 地面站链路动态接入，不一定出现在静态 LiR 接口表中。
            # 因此按后端提供的稳定业务接口前缀识别动态接口。
            prefix = cfg["node"].get("business_interface_prefix")
            if prefix:
                prefixes.add(prefix)
            if not any(name.startswith(prefix) for prefix in prefixes):
                return {"ready": False, "reason": "route does not use a business interface"}
            return {"ready": True, "source": source, "destination": address, "interface": name}
    except OSError as exc:
        return {"ready": False, "reason": str(exc)}
    except Exception as exc:
        from pyroute2.netlink.exceptions import NetlinkError
        if isinstance(exc, NetlinkError):
            return {"ready": False, "reason": str(exc)}
        raise


def options(info, server=False):
    """校验角色、端口、时长、载荷与 MTU，生成测量引擎选项并关联可取消任务。

    内部协作：
        `config.node.load_node_config`
        `config.validation.validate_limits`
        `config.validation.validate_name`
    """
    cfg = load_node_config()
    ordinary = info.selected_network_layer == "IPV6"
    if not ordinary and cfg["node"].get("enable_srv6") != "true":
        raise ValueError("SRv6 is not enabled in this node configuration")
    if ordinary and not traffic_info()["ipv6"]["enabled"]:
        raise ValueError("ordinary IPv6 requires enable_frr=true and ospf_version=ospfv3")
    count = info.selected_number_of_processes if server else info.processes
    port = info.selected_listen_port if server else info.destination_port
    name = info.selected_experiment_name if server else info.experiment_name
    runtime_validate_limits(count, port, info.timeout_seconds)
    runtime_validate_name(name)
    transport = info.transport_protocol.upper()
    if transport not in ("TCP", "UDP"):
        raise ValueError("transport must be TCP or UDP")
    if transport == "UDP" and getattr(info, "traffic_task", None) is None:
        raise ValueError("measured IPv6 UDP requires /startTraffic and /finishTraffic; use chain_simulation run-ipv6")
    mtu = getattr(info, "srv6_link_mtu", 1500)
    segments = getattr(info, "srv6_max_segments", 0)
    if not ordinary and segments == 0:
        segments = max(1, len(cfg["endpoints"]) - 1) if cfg["srv6"].get("mode") == "controller" else max(
            [len(r["segments"]) for r in cfg["srv6"]["routes"]] or [1])
    if ordinary:
        segments = 0
    if type(mtu) is not int or not 1280 <= mtu <= 65535 or type(segments) is not int or not (0 if ordinary else 1) <= segments <= 127:
        raise ValueError("link MTU must be 1280..65535; SRv6 requires a SID budget of 1..127")
    # 扣除外层 IPv6、SRH 固定头和所有 SID 槽位的开销。
    # 额外保留一个槽位，以适配在 SRH 中保留原目的地址的内核或策略。
    inner_mtu = mtu if ordinary else mtu - 40 - 8 - 16 * (segments + 1)
    mss = inner_mtu - 40 - 20
    if mss < 64:
        raise ValueError("MTU is too small for the configured SID budget")
    duration = getattr(info, "duration_seconds", 10)
    if not isinstance(duration, (int, float)) or not math.isfinite(duration) or not 0 < duration <= 120:
        raise ValueError("duration_seconds must be in (0, 120]")
    size = getattr(info, "buffer_size", 1024)
    if type(size) is not int or not 1 <= size <= 1048576:
        raise ValueError("application write size must be 1..1048576")
    if transport == "UDP" and not HEADER.size <= size <= inner_mtu - 48:
        raise ValueError(f"UDP payload including {HEADER.size}-byte sequence header must be {HEADER.size}..{inner_mtu - 48} bytes")
    interval = getattr(info, "interval", 0)
    if not isinstance(interval, (int, float)) or not math.isfinite(interval) or interval < 0:
        raise ValueError("interval must be finite and nonnegative")
    if not server and info.transmission_pattern != "duration":
        raise ValueError("IPv6 measured traffic currently requires DURATION")
    task = getattr(info, "traffic_task", None) or Task()
    return cfg, task, {"transport": transport, "network_layer": "IPV6" if ordinary else "SRV6", "processes": count, "port": port,
                       "experiment_name": name, "duration_seconds": duration, "payload_size": size,
                       "link_mtu": mtu, "max_segments": segments, "tcp_mss": mss, "interval": interval,
                       "timeout": info.timeout_seconds}


def start_client(info):
    """解析目的服务地址，检查 IPv6 路由和载荷预算后调用公共测量发送器。"""
    cfg, task, opt = options(info)
    if not info.destinations or len(info.destinations) != 1:
        raise ValueError("IPv6 traffic requires one destination node")
    mapping = traffic_info()["ipv6"] if opt["network_layer"] == "IPV6" else cfg["srv6"]
    address = str(ipaddress.IPv6Address(mapping["destinations"][info.destinations[0]]["ipv6"]))
    source = getattr(info, "source_ipv6", "") or mapping.get("service_address", "")
    if opt["network_layer"] == "IPV6":
        if source != mapping["service_address"]:
            raise ValueError("ordinary IPv6 must bind its OSPFv3 service address")
        status = route_status(info.destinations[0])
        if not status["ready"]:
            raise ValueError(status["reason"])
    if source:
        source = str(ipaddress.IPv6Address(source))
    return measured.send(info, task, opt, address, source)


def start_server(info):
    """校验本地 IPv6 服务地址和接收参数，调用公共测量接收器。"""
    _, task, opt = options(info, server=True)
    if info.selected_ip_version != "Ipv6":
        raise ValueError("IPv6 receiver requires ip_version=Ipv6")
    return measured.receive(info, task, opt, "::")
